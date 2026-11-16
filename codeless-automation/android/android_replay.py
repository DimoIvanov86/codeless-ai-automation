"""Replay primitives for Android over android_device.py — the same methods IOSBackend (ios/ios_replay.py) has."""
import io
import os
import time
from pathlib import Path

from ai_config import device_cfg, native_url, resolve_udid, DEVICE_ERRORS
from android_device import AndroidDevice
from device_ops import native_clean_install

NEVER_RETRIED = ("CLICK_FAILED", "UNEXPECTED_ALERT")   # android_device answers a replay must not try again
SHOT_PX = int(os.environ.get("CL_SHOT_PX", "800"))  # downscale used at record time (pixel->normalized parity)


class AndroidBackend:
    """Replay primitives for Android. Recorded tap_coords are device pixels; drags are screenshot pixels, as on iOS.

    Some parameters are unused here (timeout, _retry, max_wait, scope, ...): the signatures mirror IOSBackend, so
    the replay calls both backends the same way."""

    def __init__(self):
        self.base = native_url()
        self.d = AndroidDevice(self.base, resolve_udid())
        self._wh = None
        self.last_error = ""
        self.last_result = {}
        self._warned_alert = ""
        self._routes = {"/describe": self.d.describe, "/find": self.d.find, "/probe": self.d.probe}

    def _post(self, path, obj=None, timeout=90, _retry=True):
        """The two `/describe` reads the replay makes directly (_read_count, _do_expect_delta) go through here."""
        return self._routes[path](obj or {})

    def main_busy(self):
        return False            # one read at a time on the host: there is no main thread to overrun

    def wait_main_idle(self, max_wait=60, every=2.0):
        return True

    def _dims(self):
        if self._wh:
            return self._wh
        from PIL import Image as PILImage
        img = PILImage.open(io.BytesIO(self.d.screenshot_png()))
        img.thumbnail((SHOT_PX, SHOT_PX), PILImage.LANCZOS)
        self._wh = img.size
        return self._wh

    def _norm(self, x, y):
        w, h = self._dims()
        return min(1.0, max(0.0, x / max(w, 1))), min(1.0, max(0.0, y / max(h, 1)))

    def launch(self):
        """Clear the app's data (pm clear) and start it. Returns (ok, note)."""
        native_clean_install()
        r = self.d.launch({"bundleId": device_cfg()["bundle_id"], "locale": os.environ.get("CL_APP_LOCALE", "en_US")})
        if r.get("ok") is not True:
            return False, f"launch failed: {r.get('error') or r}"
        if not self.await_rendered():
            print("    !! app rendered no element after launch — continuing, expect the first step to wait")
        return True, "launched"

    def await_rendered(self, timeout=6):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if (self.d.describe({"max": 1}).get("count") or 0) >= 1:
                return True
            time.sleep(0.2)
        return False

    def find_state(self, query, target="", scope=None):
        return self.d.find({"query": query, **({"target": target} if target else {}), **(scope or {})})

    def present(self, query, visible_only=False, target="", scope=None):
        r = self.find_state(query, target, scope)
        if r.get("found") is not True:
            return False
        return (r.get("hittable", True) is True) if visible_only else True

    def present_field(self, query, extra=None):
        return self.d.find({"query": query, "field": True, "timeout": 1.0, **(extra or {})}).get("found") is True

    @staticmethod
    def _never_retried(r, what):
        """Raise on a touch that may have landed (CLICK_FAILED) or that an unknown dialog blocked (UNEXPECTED_ALERT):
        replay records a transient divergence instead of a fallback that would touch twice."""
        if r.get("error") in NEVER_RETRIED:
            detail = r.get("note") or r.get("unexpectedAlert") or ""
            raise RuntimeError(f"{r['error']} on {what} — not retried ({detail})")

    def tap_query(self, query, extra=None):
        r = self.d.tap({"query": query, **(extra or {})})
        self.last_error = r.get("error") or ""
        self.last_result = r
        self._never_retried(r, f"tap '{query}'")
        return r.get("ok") is True

    def _touched(self, r, what):
        """Raise on a touch that may have landed; otherwise keep the error code for the replay note."""
        self._never_retried(r, what)
        self.last_error = r.get("error") or ""
        return r.get("ok") is True

    def tap_anchored(self, anchor, target_type="button"):
        return self._touched(self.d.tap_anchored({"anchor": anchor, "targetType": target_type}),
                             f"tap anchored on '{anchor}'")

    def reveal_and_tap(self, query, reveal_x=0.0, reveal_y=0.0, target_x=0.0, target_y=0.0):
        body = {"query": query}
        if reveal_x or reveal_y:
            body["revealNx"], body["revealNy"] = self._norm(reveal_x, reveal_y)
        if target_x or target_y:
            body["targetX"], body["targetY"] = target_x, target_y
        return self._touched(self.d.reveal_and_tap(body), f"reveal-and-tap '{query}'")

    def tap_recorded(self, x, y, space=""):
        if space == "normalized":
            r = self.d.tap({"nx": x, "ny": y})
        elif space == "points":
            r = self.d.tap({"ptX": x, "ptY": y})
        else:
            nx, ny = self._norm(x, y)
            r = self.d.tap({"nx": nx, "ny": ny})
        self._never_retried(r, f"tap at ({x}, {y})")

    def type(self, query, text, extra=None):
        r = self.d.type({"query": query, "text": text, **(extra or {})})
        if r.get("ok") is True:
            return True, f"typed '{query}'"
        return False, f"type_text field '{query}' not found ({r.get('error', '')})"

    def open_app(self, bundle_id):
        return self.d.launch({"bundleId": bundle_id}).get("ok") is True

    def scroll(self, direction):
        return self._touched(self.d.scroll({"direction": direction}), f"scroll {direction}")

    def scroll_to(self, query, center=False):
        # `center` (bring the target to the middle) is the iOS server's; the Android driver has no such mode yet.
        return self.d.scroll_to({"query": query}).get("ok") is True

    def set_picker(self, vals):
        r = self.d.set_picker({"values": [str(v) for v in vals]})
        self._never_retried(r, "set_picker")
        return r.get("ok") is True, f"set_picker {vals}" + ("" if r.get("ok") else f" ({r.get('error')})")

    def drag(self, x1, y1, x2, y2, dur):
        nx1, ny1 = self._norm(x1, y1)
        nx2, ny2 = self._norm(x2, y2)
        return self._touched(self.d.drag({"nx1": nx1, "ny1": ny1, "nx2": nx2, "ny2": ny2, "duration": dur}),
                             f"drag ({x1}, {y1})->({x2}, {y2})")

    def accept_alert(self, wait=None):
        r = self.d.permission(wait=2.0 if wait is None else wait)
        stuck = r.get("unexpectedAlert")
        if stuck and stuck != self._warned_alert:
            self._warned_alert = stuck
            print(f"    !! an unexpected system dialog is up and was not accepted: {stuck!r}\n"
                  f"       it will block the app. Dismiss it on the device, and if it is expected, add its "
                  f"text to android_device.PERMISSION_MARKERS.")
        return r.get("button") or ""

    def probe(self, queries, scope="app"):
        return set(self.d.probe({"queries": list(queries), "scope": "system" if scope != "app" else "app"})
                   .get("present") or ())

    def back(self):
        """Press the system Back button, as the mint's `back` does. Returns (ok, note)."""
        r = self.d.back()
        self._never_retried(r, "back")
        if r.get("ok") is True:
            return True, "back (system Back)"
        return False, f"back failed: {r.get('error') or 'unknown'}"

    def terminate(self):
        try:
            self.d.terminate()
        except DEVICE_ERRORS as e:
            print(f"    (terminate failed: {e})")

    def server_log(self):
        """The UiAutomator2 server's log for this port (android_up.sh writes it)."""
        return Path(os.environ.get("TMPDIR", "/tmp")) / f"cl_android_server_{native_url().rsplit(':', 1)[1]}.log"

    def evidence(self):
        """(screenshot PNG bytes, element tree) of the screen right now — read-only."""
        return self.d.screenshot_png(), self.d.describe({"max": 400, "includeText": True})

    def close(self):
        pass   # the server stays up; the app is left mid-flow for a resume
