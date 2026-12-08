import asyncio
import base64
import struct
import tempfile
from pathlib import Path
from mcp.server import Server
from mcp.types import ImageContent, TextContent, Tool
import time

SCREENCAP_TOOL_NAME = "screencap"

# Retina screens are captured at 2x (e.g. 3840x2160). Downscale to 1080p
# (1920x1080) by targeting a height of 1080 while preserving aspect ratio.
TARGET_HEIGHT = 1080

# Name of the inputSchema boolean that opts in to receiving the image bytes.
INCLUDE_IMAGE_ARG = "include_image"

SCREENCAP_TOOL = Tool(
    name=SCREENCAP_TOOL_NAME,
    description=(
        "Take a screenshot of the primary screen using macOS screencapture command. "
        "Always returns the saved screenshot path (plus its size) as text. "
        "By default the image itself is NOT returned, so you can capture the screen "
        "without spending context on it (e.g. to hand the path to another tool). "
        "Pass include_image=true when you actually need to look at the screenshot "
        "and the image is returned as an image content block."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Optional description of the screenshot purpose"
            },
            INCLUDE_IMAGE_ARG: {
                "type": "boolean",
                "description": (
                    "Set to true to also return the screenshot as an image content "
                    "block so you can see it. Default false returns only the file "
                    "path as text, which keeps the image out of your context."
                ),
                "default": False,
            },
        },
        "required": [],
    },
)

class Size:
    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height

    def __repr__(self) -> str:
        return f"Size(width={self.width}, height={self.height})"

def _png_size(path: Path):
    """Return (width, height) of a PNG by parsing its IHDR chunk."""
    with open(path, "rb") as f:
        header = f.read(33)
    if header[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a valid PNG file")
    # Bytes 16-23 of a PNG hold the width and height (big-endian uint32 each).
    width, height = struct.unpack(">II", header[16:24])
    return Size(width, height)


async def screencap(server: Server, arguments: dict) -> list[TextContent | ImageContent]:
    """Take a screenshot of the primary screen and return the path to the file.

    The image bytes are only included when ``include_image`` is true, so callers
    (e.g. a model) can capture the screen without paying the context cost of an
    image it does not need to see.
    """
    # pydantic-free plain dict from MCP; treat any truthy value as an opt-in
    include_image = bool(arguments.get(INCLUDE_IMAGE_ARG, False))
    # Create a temporary directory for the screenshots
    temp_dir = Path(tempfile.gettempdir()) / "mcp_screencaps"
    temp_dir.mkdir(parents=True, exist_ok=True)
    
    # Generate a unique filename
    timestamp = int(time.time() * 1000)
    screenshot_path = temp_dir / f"screenshot_{timestamp}.png"
    
    # Use macOS screencapture command
    # -x: do not play sound
    # -m: capture the main display (primary screen)
    command = ["screencapture", "-x", "-m", str(screenshot_path)]
    
    try:
        result = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        try:
            stdout, stderr = await result.communicate()
        except asyncio.CancelledError:
            # Don't leave a hung screencapture process behind when cancelled.
            result.kill()
            raise

        if result.returncode != 0:
            raise Exception(f"screencapture failed with return code {result.returncode}: {stderr.decode('utf-8')}")

        # Downscale Retina (2x) captures to 1080p to keep image sizes reasonable.
        # macOS `sips` is built-in; --resampleHeight targets a 1080px height while
        # preserving aspect ratio (e.g. 3840x2160 -> 1920x1080).
        resize = await asyncio.create_subprocess_exec(
            "sips", "--resampleHeight", str(TARGET_HEIGHT), str(screenshot_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, resize_err = await resize.communicate()
        if resize.returncode != 0:
            raise Exception(f"sips resize failed with return code {resize.returncode}: {resize_err.decode('utf-8')}")

        # Always report the path + dimensions so the caller can reference the
        # file (or hand it to another tool) without the image entering context.
        png_size = _png_size(screenshot_path)
        contents: list[TextContent | ImageContent] = [
            TextContent(
                type="text",
                text=f"Screenshot saved to: {screenshot_path} ({png_size.width}x{png_size.height} px)",
            ),
        ]

        if not include_image:
            contents.append(
                TextContent(
                    type="text",
                    text="Image not included (include_image=false). Call again with include_image=true to see it.",
                )
            )
            return contents

        # Opt-in: also return the actual image bytes so a multimodal model in the
        # loop can "see" the screenshot, not just read the path. Base64-encode
        # the PNG and tag it with the mime type.
        png_bytes = screenshot_path.read_bytes()
        contents.append(
            ImageContent(
                type="image",
                data=base64.b64encode(png_bytes).decode("ascii"),
                mimeType="image/png",
            )
        )
        return contents
    except Exception as e:
        # Clean up the temp file if it was created but capture failed
        if screenshot_path.exists():
            screenshot_path.unlink()
        raise ValueError(f"Failed to take screenshot: {str(e)}")
