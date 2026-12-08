"""A lightweight MCP server exposing perception tools to subagents.

Subagents connect to this server (via langchain-mcp-adapters) to gain the
`screencap` and `locate_anything` tools directly, so a vision-capable model can
see the actual screenshot pixels rather than only a file path.
"""

import tempfile
import time
import asyncio
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from subagents.locate.worker import locate_anything_infer
from subagents.mcp_logging import LogContext

# Shared with subagents.screencap so the two screencap tools can't drift apart
# on how big a capture is allowed to get, and so both report the same text.
from subagents.screencap import TARGET_HEIGHT, png_size

_log = LogContext("subagents")
console = _log.console

DEBUGGING = False

mcp = FastMCP("perception")

@mcp.tool(structured_output=False)
async def screencap(description: str = "", include_image: bool = False) -> list[Image | str]:
    """Take a screenshot of the primary screen (macOS `screencapture`).

    Always returns the saved screenshot path as text. The image itself is only
    returned when `include_image` is true, so a caller can capture the screen
    without spending context on pixels it does not need to see.
    `description` is an optional note about the screenshot's purpose.
    """
    # structured_output=False above: this returns MCP content blocks (text
    # and/or an image), not a pydantic-serializable object. Without it FastMCP
    # tries to build an output schema from the annotation and chokes on `Image`.
    temp_dir = Path(tempfile.gettempdir()) / "mcp_screencaps"
    temp_dir.mkdir(parents=True, exist_ok=True)
    timestamp = int(time.time() * 1000)
    screenshot_path = temp_dir / f"screenshot_{timestamp}.png"

    process = await asyncio.create_subprocess_exec(
        "screencapture",
        "-x",
        "-m",
        str(screenshot_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(
            f"screencapture failed ({process.returncode}): {stderr.decode('utf-8')}"
        )

    # Downscale Retina (2x) captures to keep image sizes reasonable, same as
    # subagents.screencap. macOS `sips` is built-in; --resampleHeight targets a
    # height while preserving aspect ratio (e.g. 3840x2160 -> 1920x1080).
    resize = await asyncio.create_subprocess_exec(
        "sips", "--resampleHeight", str(TARGET_HEIGHT), str(screenshot_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, resize_err = await resize.communicate()
    if resize.returncode != 0:
        raise RuntimeError(
            f"sips resize failed ({resize.returncode}): {resize_err.decode('utf-8')}"
        )

    # Same wording as subagents.screencap so both tools answer identically.
    size = png_size(screenshot_path)
    path_text = f"Screenshot saved to: {screenshot_path} ({size.width}x{size.height} px)"
    if not include_image:
        return [
            path_text,
            "Image not included (include_image=false). Call again with include_image=true to see it.",
        ]

    return [path_text, Image(path=screenshot_path)]


@mcp.tool()
def locate_anything(question: str, image_path: str) -> str:
    """Answer a visual question about an image and return bounding boxes.

    Uses the LocateAnything-3B grounding model (served remotely on build21.lan).
    Returns the model's raw output, including <ref> and <box> control tokens.
    """
    return locate_anything_infer(image_path, question)


def main() -> None:
    _log.configure_python_logging()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
