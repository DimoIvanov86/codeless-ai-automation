"""Replay primitives for iOS over the resident XCUITest server (xcui-server). The replay drives a journal through
these methods only; android/android_replay.py has the same ones for Android."""
import http.client
import io
import json
import os
import time
import urllib.request
from pathlib import Path

from ai_config import device_cfg, native_url, DEVICE_ERRORS
from device_ops import native_clean_install
from ios_timeouts import client_timeout, note_status
from journal import is_touch, lost_touch, touch_outcome

SHOT_PX = int(os.environ.get("CL_SHOT_PX", "800"))  # the screenshot size recorded pixel coordinates refer to
FIND_TRIES = 6
FIND_PAUSE_S = 5


def touch_or_raise(path, obj, r):
    """touch_outcome for replay: a touch that may have landed raises CLICK_FAILED, a transient divergence that is
    never retried (a fallback would touch twice)."""
    r = touch_outcome(path, obj, r)
    if r.get("error") == "CLICK_FAILED":
        raise RuntimeError(f"CLICK_FAILED on {path} — not retried ({r.get('note', '')})")
    return r


def unreadable(r):
    """True when the server could not read the screen (timeout or busy) — no answer about the element."""
    return r.get("error") in ("timeout", "busy") or r.get("determinate") is False


class IOSBackend:
    """Replay primitives over the resident XCUITest server. Recorded pixel coordinates are converted with the
    same screenshot downscale the mint used."""

    def __init__(self):
        self.base = native_url()
        self._wh = None
        self.last_error = ""     # error code of the last tap_query
        self.last_result = {}    # response body of the last tap_query
        self._warned_alert = ""  # an unexpected alert is reported once

    def _post(self, path, obj=None, timeout=None, _retry=True):
        req = urllib.request.Request(self.base + path, data=json.dumps(obj or {}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout or client_timeout(path)) as r:
                body = json.loads(r.read().decode() or "{}")
        except (OSError, http.client.HTTPException) as e:
            if is_touch(path, obj):
                touch_or_raise(path, obj, lost_touch(path, e))
            raise
        # busy: nothing ran, because an earlier query still holds the main thread. Wait, then send once more.
        if body.get("error") == "busy" and _retry:
            self.wait_main_idle()
            return self._post(path, obj, timeout=timeout, _retry=False)
        return touch_or_raise(path, obj, body)

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=client_timeout(path)) as r:
            return r.read()

    def main_busy(self):
        """Whether an earlier query still holds the server's main thread (/status mainBusy)."""
        try:
            body = json.loads(self._get("/status").decode() or "{}")
        except DEVICE_ERRORS:
            return False
        note_status(body)
        return bool(body.get("mainBusy"))

    def wait_main_idle(self, max_wait=60, every=2.0):
        """Wait until the server's main thread is free, at most max_wait seconds."""
        end = time.monotonic() + max_wait
        printed = False
        while self.main_busy() and time.monotonic() < end:
            if not printed:
                print("    (server busy — a previous query is still running on the main thread; waiting)")
                printed = True
            time.sleep(every)
        return not self.main_busy()

    def _dims(self):
        if self._wh:
            return self._wh
        from PIL import Image as PILImage
        img = PILImage.open(io.BytesIO(self._get("/screenshot")))
        img.thumbnail((SHOT_PX, SHOT_PX), PILImage.LANCZOS)
        self._wh = img.size
        return self._wh

    def _norm(self, x, y):
        w, h = self._dims()
        return min(1.0, max(0.0, x / max(w, 1))), min(1.0, max(0.0, y / max(h, 1)))

    def launch(self):
        """Reinstall and start the app. Returns (ok, note)."""
        native_clean_install()
        r = self._post("/launch", {"bundleId": device_cfg()["bundle_id"],
                                   "language": os.environ.get("CL_APP_LANGUAGE", "en"),
                                   "locale": os.environ.get("CL_APP_LOCALE", "en_US")})
        if r.get("ok") is not True:
            return False, f"launch failed: {r.get('error') or r}"
        if not self.await_rendered():
            print("    !! app rendered no element after launch — continuing, expect the first step to wait")
        return True, "launched"

    def await_rendered(self, timeout=6):
        """Wait for the app to render its first element; False if it never did."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if (self._post("/describe", {"max": 1}).get("count") or 0) >= 1:
                return True
            time.sleep(0.2)
        return False

    def _find(self, query, target="", scope=None, hittable=True):
        """/find, retried while the screen is unreadable (a heavy transition can hold the server's main thread
        for its whole bound). A clean `found: false` returns at once. Each retry first waits for the main thread
        to come free, so one stuck query resolves rather than failing the run."""
        for attempt in range(FIND_TRIES):
            r = self._post("/find", {"query": query, **({"target": target} if target else {}),
                                     **(scope or {}), **({} if hittable else {"hittable": False})})
            if not unreadable(r):
                return r
            if attempt == 0:
                print(f"    (screen unreadable while looking for '{query}' — waiting for the main thread)")
            # re-posting while the stuck query runs would only queue behind it
            self.wait_main_idle(max_wait=45)
            time.sleep(FIND_PAUSE_S)
        return r

    def find_state(self, query, target="", scope=None):
        """The full /find answer, including `selected`, `value`, `label` and `id`."""
        return self._find(query, target, scope=scope)

    def present(self, query, visible_only=False, target="", scope=None):
        # Only an absence check asks for the hit test: a tap-anywhere overlay takes it as a touch.
        r = self._find(query, target, scope=scope, hittable=visible_only)
        # Still unreadable: never let an absence check pass on it.
        if unreadable(r):
            return True if visible_only else False
        if not (r.get("found") is True):
            return False
        # for an absence check, an element in the tree but off screen counts as gone
        return (r.get("hittable", True) is True) if visible_only else True

    def present_field(self, query, extra=None):
        """Whether a field is on screen, resolved the way /type does (placeholders and types count)."""
        r = self._post("/find", {"query": query, "field": True, "timeout": 1.0, "hittable": False, **(extra or {})})
        return (not unreadable(r)) and r.get("found") is True

    def tap_query(self, query, extra=None):
        r = self._post("/tap", {"query": query, **(extra or {})})
        self.last_error = r.get("error") or ""
        self.last_result = r if isinstance(r, dict) else {}
        return r.get("ok") is True

    def _touched(self, r):
        """Keep the error code of a touch that did not happen, so the replay note can name it."""
        self.last_error = r.get("error") or ""
        return r.get("ok") is True

    def tap_anchored(self, anchor, target_type="button"):
        return self._touched(self._post("/tapAnchored", {"anchor": anchor, "targetType": target_type}))

    def reveal_and_tap(self, query, reveal_x=0.0, reveal_y=0.0, target_x=0.0, target_y=0.0):
        body = {"query": query}
        if reveal_x or reveal_y:
            body["revealNx"], body["revealNy"] = self._norm(reveal_x, reveal_y)
        if target_x or target_y:                  # points, not screenshot pixels
            body["targetX"], body["targetY"] = target_x, target_y
        return self._touched(self._post("/revealAndTap", body))

    def tap_recorded(self, x, y, space=""):
        """Replay a recorded coordinate tap in the space it was recorded in: "points" go straight through,
        "normalized" are fractions of the screen, no marker means screenshot pixels. A refused tap raises."""
        if space == "normalized":
            r = self._post("/tap", {"nx": x, "ny": y})
        elif space == "points":
            r = self._post("/tap", {"ptX": x, "ptY": y})
        else:
            nx, ny = self._norm(x, y)
            r = self._post("/tap", {"nx": nx, "ny": ny})
        if r.get("ok") is not True:
            raise RuntimeError(f"tap at ({x}, {y}) failed: {r.get('error') or 'unknown'} — not retried")

    def type(self, query, text, extra=None):
        r = self._post("/type", {"query": query, "text": text, **(extra or {})})
        if r.get("ok") is True:
            if (extra or {}).get("focused"):
                return True, f"typed {r.get('typed', len(text))} char(s) into the focused field"
            return True, f"typed '{query}'"
        return False, f"type_text field '{query}' not found ({r.get('error', '')})"

    def open_app(self, bundle_id):
        """Bring another app to the front without reinstalling anything."""
        r = self._post("/launch", {"bundleId": bundle_id})
        return r.get("ok") is True

    def scroll(self, direction):
        return self._touched(self._post("/scroll", {"direction": direction}))

    def scroll_to(self, query, center=False):
        # The server stops at its time bound (`deadline`); carry on only when it has seen the target, since an
        # unseen target usually means the list is still loading. `center` brings the target to mid-screen.
        r = self._post("/scrollTo", {"query": query, **({"center": True} if center else {})})
        for _ in range(2):
            if r.get("ok") is True or not r.get("deadline") or not r.get("seen"):
                break
            # keep the direction the server had reached
            r = self._post("/scrollTo", {"query": query, "noLoadWait": True,
                                         **{k: r[k] for k in ("goingDown", "reversed") if k in r}})
        return r.get("ok") is True

    def set_picker(self, vals):
        r = self._post("/setPicker", {"values": [str(v) for v in vals]})
        return r.get("ok") is True, f"set_picker {vals}" + ("" if r.get("ok") else f" ({r.get('error')})")

    # Lowest point a replayed drag may touch: below it lies the home-indicator strip, where an upward drag
    # leaves the app.
    DRAG_Y_MAX = 0.95

    def drag(self, x1, y1, x2, y2, dur):
        nx1, ny1 = self._norm(x1, y1); nx2, ny2 = self._norm(x2, y2)
        ny1, ny2 = min(ny1, self.DRAG_Y_MAX), min(ny2, self.DRAG_Y_MAX)
        return self._touched(self._post("/drag", {"nx1": nx1, "ny1": ny1, "nx2": nx2, "ny2": ny2, "duration": dur}))

    def accept_alert(self, wait=None):
        """wait=0 -> instant "is an alert up?"; None -> server default grace (2s) for one still rendering."""
        r = self._post("/permission", {} if wait is None else {"wait": wait})
        # An unrecognised system alert is never accepted and blocks the app: name it once.
        stuck = r.get("unexpectedAlert")
        if stuck and stuck != self._warned_alert:
            self._warned_alert = stuck
            print(f"    !! an unexpected system alert is up and was not accepted: {stuck!r}\n"
                  f"       it will block the app. Dismiss it on the device, and if it is expected, add its "
                  f"text to permissionAlertMarkers (accept) or handle it as a decline.")
        # the label of the button tapped, '' when none
        return r.get("button") or ""

    def probe(self, queries, scope="app"):
        """Which of `queries` are on screen now, from one snapshot. scope='springboard' looks at system UI: a sheet
        presented by the system runs in another process and is not in the app's tree."""
        body = {"queries": list(queries)}
        if scope != "app":
            body["scope"] = scope
        return set(self._post("/probe", body).get("present") or ())

    def back(self):
        """Tap the navigation bar's back button, as the mint's `back` does. Returns (ok, note)."""
        r = self._post("/back", {"buttonOnly": True})
        if r.get("ok") is True:
            return True, "back (nav-bar back button)"
        return False, f"back failed: {r.get('error') or 'unknown'}"

    def terminate(self):
        try:
            self._post("/terminate", {})
        except DEVICE_ERRORS as e:
            print(f"    (terminate: the server did not answer: {e})")

    def server_log(self):
        """The resident server's log for this port, as ios_up.sh writes it."""
        return Path(os.environ.get("TMPDIR", "/tmp")) / f"cl_resident_server_{self.base.rsplit(':', 1)[1]}.log"

    def evidence(self):
        """(screenshot bytes, element tree) of the screen now, read without touching it. Waits for the main
        thread first: a busy server answers the screenshot with a JSON fault."""
        self.wait_main_idle(max_wait=30)
        tree = self._post("/describe", {"max": 400, "includeText": True, "includeCells": True})
        png = b""
        for _ in range(2):
            png = self._get("/screenshot")
            if not png.startswith(b"{"):
                break
            self.wait_main_idle(max_wait=30)
        return png, tree

    def close(self):
        pass   # the server stays up and the app stays mid-flow for the model to resume
