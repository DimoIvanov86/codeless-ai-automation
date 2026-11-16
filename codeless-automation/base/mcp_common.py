"""What the two MCP device backends share: the server class, screenshots attached to tool results, captions."""
import io
import json
import os

try:
    from mcp.server.fastmcp import FastMCP, Image
except ImportError:   # mcp 2.x renamed FastMCP to MCPServer; the API used here is the same
    from mcp.server.mcpserver import MCPServer as FastMCP, Image  # noqa: F401 — FastMCP is used by the backends
from PIL import Image as PILImage

import catalog
from ai_config import DEVICE_ERRORS

SHOT_PX = int(os.environ.get("CL_SHOT_PX", "800"))
# Size of the last screenshot sent; the tools that take screenshot pixels convert them with it. None until then.
shot_size = {"w": None, "h": None}

NO_SCREENSHOT_YET = ("Refused: coordinates are screenshot pixels and no screenshot has been taken yet. Call "
                     "get_screen first, then use points from that screenshot.")


def screen_size_known():
    return bool(shot_size["w"] and shot_size["h"])


def scaled_png(png):
    """The screenshot shrunk to SHOT_PX on its long side, as PNG bytes; remembers its size."""
    img = PILImage.open(io.BytesIO(png))
    img.thumbnail((SHOT_PX, SHOT_PX), PILImage.LANCZOS)
    shot_size["w"], shot_size["h"] = img.size
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def caption_all(els):
    """Give every element a readable `caption`, so unlabeled icons can be picked."""
    for e in els:
        e["caption"] = catalog.caption(e.get("label"), e.get("id"), e.get("type", ""))
    return els


def crash_result(r):
    return [json.dumps({"result": "Fatal: the app under test crashed. Stop now: report this step as failed and end "
                                  "the run. Do not relaunch or retry.",
                        "crashed": True, "stop": True, "exception": r.get("exception", "")})]


def result_with_screenshot(msg, take_screenshot):
    """A tool's JSON result plus the current screenshot (`take_screenshot()` returns raw PNG bytes), or the stop
    signal when the app crashed."""
    if msg.get("crashed"):
        return crash_result(msg)
    try:
        return [json.dumps(msg), Image(data=scaled_png(take_screenshot()), format="png")]
    except DEVICE_ERRORS as e:
        return [json.dumps({**msg, "screenshot_error": str(e)})]


def refused(msg, take_screenshot):
    return result_with_screenshot({"result": msg, "ok": False, "refused": True}, take_screenshot)
