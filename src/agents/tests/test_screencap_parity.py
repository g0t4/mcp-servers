"""Both `screencap` tool implementations must stay in lockstep.

There are deliberately two of them while the cutover to a single server is
pending (`subagents.screencap` is the low-level one wired into the subagents
server; `perception_server.screencap` is the FastMCP one subagents connect to
for perception tools). They have drifted before on three axes at once: the
`include_image` flag, the Retina downscale, and the returned wording. These
tests fail if they diverge again.

Nothing here takes a real screenshot: `screencapture` and `sips` are faked and
the temp dir is redirected to pytest's tmp_path, so it runs headless.
"""

import re
import struct
from pathlib import Path
from unittest.mock import patch

import pytest

from subagents.perception_server import mcp as perception_mcp
from subagents.screencap import SCREENCAP_TOOL, TARGET_HEIGHT
from subagents.screencap import screencap as lowlevel_screencap

# Deliberately not 1920x1080, so a test can't pass by hardcoding the real
# downscale target instead of reading the size out of the PNG it was given.
FAKE_WIDTH = 1234
FAKE_HEIGHT = 567

# The two implementations under test.
IMPLS = ["lowlevel", "perception"]


def _fake_png() -> bytes:
    """PNG bytes with a valid signature and IHDR chunk (crc is not checked)."""
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", FAKE_WIDTH, FAKE_HEIGHT, 8, 2, 0, 0, 0)
    return signature + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr


class _FakeProcess:
    returncode = 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return (b"", b"")


class _Recorder:
    """Captures the subprocess commands so tests can assert on how a capture ran."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    async def create_subprocess_exec(self, *cmd, **kwargs):
        self.commands.append([str(arg) for arg in cmd])
        target = Path(next(arg for arg in cmd if arg.endswith(".png")))
        is_capture = cmd[0] == "screencapture"
        if is_capture:
            # `sips` is a no-op here: the PNG is already the size we want it to
            # end up, so a test asserting on the size proves nothing about the
            # resize step. That is what `commands` is for.
            target.write_bytes(_fake_png())
        return _FakeProcess()


@pytest.fixture
def hermetic(tmp_path):
    """Redirect both servers' temp dir and fake out the macOS capture tools."""
    recorder = _Recorder()
    with (
        patch("tempfile.gettempdir", lambda: str(tmp_path)),
        patch("asyncio.create_subprocess_exec", recorder.create_subprocess_exec),
    ):
        yield tmp_path, recorder


async def _call(which: str, arguments: dict):
    if which == "lowlevel":
        return await lowlevel_screencap(None, arguments)
    return await perception_mcp.call_tool("screencap", arguments)


@pytest.mark.anyio
@pytest.mark.parametrize("which", IMPLS)
async def test_each_implementation_downscales(which, hermetic):
    """Both must run the resize, or a Retina capture lands in the model's context.

    The fake `sips` does not actually resample, so this checks the invocation
    rather than the resulting pixels.
    """
    _, recorder = hermetic
    await _call(which, {"include_image": True})

    sips_calls = [cmd for cmd in recorder.commands if cmd[0] == "sips"]
    assert len(sips_calls) == 1, f"expected one resize, ran {recorder.commands}"
    resize_cmd = sips_calls[0]

    is_shared_target = resize_cmd[resize_cmd.index("--resampleHeight") + 1] == str(TARGET_HEIGHT)
    assert is_shared_target, f"did not downscale to TARGET_HEIGHT: {resize_cmd}"


def _summarize(contents) -> list[tuple[str, str]]:
    """Project content blocks into (kind, text-or-mime), hiding the timestamp.

    Each capture lands in its own millisecond-stamped file, so two calls can
    never produce identical paths; normalizing is what makes the comparison
    between the two implementations meaningful.
    """
    summarized = []
    for block in contents:
        if block.type == "text":
            text = re.sub(r"screenshot_\d+", "screenshot_<ts>", block.text)
            summarized.append(("text", text))
        else:
            summarized.append((block.type, block.mimeType))
    return summarized


@pytest.mark.anyio
@pytest.mark.parametrize("which", IMPLS)
async def test_default_returns_only_the_path(which, hermetic):
    """No include_image means path + size, and nothing else."""
    tmp_path, _recorder = hermetic
    contents = await _call(which, {})

    assert len(contents) == 1, f"expected one text block, got {_summarize(contents)}"
    text = contents[0].text
    is_path_only = re.fullmatch(
        re.escape(f"Screenshot saved to: {tmp_path}/mcp_screencaps/")
        + r"screenshot_\d+\.png "
        + re.escape(f"({FAKE_WIDTH}x{FAKE_HEIGHT} px)"),
        text,
    )
    assert is_path_only, f"unexpected text: {text!r}"


@pytest.mark.anyio
@pytest.mark.parametrize("which", IMPLS)
async def test_include_image_adds_the_image_block(which, hermetic):
    contents = await _call(which, {"include_image": True})

    kinds = [block.type for block in contents]
    assert kinds == ["text", "image"], f"got {kinds}"
    assert contents[1].mimeType == "image/png"
    assert contents[1].data, "image block carries no payload"


@pytest.mark.anyio
@pytest.mark.parametrize("arguments", [{}, {"include_image": True}, {"include_image": False}])
async def test_both_implementations_return_identical_output(hermetic, arguments):
    """The whole point: same answer from either server, same argument."""
    lowlevel = _summarize(await _call("lowlevel", arguments))
    perception = _summarize(await _call("perception", arguments))

    assert lowlevel == perception


@pytest.mark.anyio
async def test_input_schemas_expose_the_same_flag():
    # Compare what actually goes over the wire, not the internal Tool objects
    # (FastMCP's uses `parameters`, the low-level one uses `inputSchema`).
    tools = {tool.name: tool for tool in await perception_mcp.list_tools()}
    lowlevel_props = SCREENCAP_TOOL.inputSchema["properties"]
    perception_props = tools["screencap"].inputSchema["properties"]

    assert set(lowlevel_props) == {"description", "include_image"}
    assert set(perception_props) == {"description", "include_image"}

    for props in (lowlevel_props, perception_props):
        flag = props["include_image"]
        assert flag["type"] == "boolean"
        assert flag["default"] is False, "the image must stay opt-in"
