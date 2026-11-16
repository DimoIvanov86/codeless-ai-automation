"""Keep a device server from idling out while the host works without talking to it."""
import threading
import urllib.request

from ai_config import native_url


class Heartbeat:
    """Ping /status every `every` seconds so the server's idle watchdog does not close the app. `url` pins it to one
    phone's server (default: this run's)."""

    def __init__(self, every=20.0, url=None):
        self._stop = threading.Event()
        self._every = every
        self._url = url or native_url()
        self._t = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.wait(self._every):
            try:
                urllib.request.urlopen(f"{self._url}/status", timeout=5).read()
            except Exception:  # noqa: BLE001 — a heartbeat must never die; one missed ping does not matter
                pass

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        return False
