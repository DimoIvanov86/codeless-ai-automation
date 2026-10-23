"""How long the iOS client waits for each server route. The server answers "timeout" once a request has held the
app's main thread for its bound (CL_MAIN_TIMEOUT, clamped to 5-60 s, passed to it by ios_up.sh); the client waits
longer than that, so a slow answer is never mistaken for a lost one. Standard library only: ios_device_ops imports it
while device_ops is still loading."""
import os
import sys

_WARNED = set()


def main_timeout():
    """The iOS server's main-thread bound, CL_MAIN_TIMEOUT clamped to 5-60 s as ios/ios_up.sh does."""
    raw = os.environ.get("CL_MAIN_TIMEOUT", "25")
    value = int(raw) if raw.isdigit() else 25      # whole seconds, as the shell script accepts
    return min(60, max(5, value))


def client_timeout(path):
    """How long the client waits for an iOS route: always longer than the server's own bound for it."""
    if path == "/status":
        return 5                         # answered off the main thread, so it has no bound
    if path in ("/launch", "/type"):
        return 180                       # an app launch, and typing, whose bound grows with the text to 150 s
    return main_timeout() * 2 + 30


def note_status(body):
    """Warn once when the server runs with another main-thread bound than CL_MAIN_TIMEOUT (it reports `mainTimeout`
    in /status); the client's waits assume CL_MAIN_TIMEOUT. Printed to stderr: in the MCP backend stdout carries the protocol."""
    server = body.get("mainTimeout")
    if server is None or "mainTimeout" in _WARNED:
        return
    if abs(float(server) - main_timeout()) > 0.5:
        _WARNED.add("mainTimeout")
        print(f"    !! the iOS server's main-thread bound is {server} s but CL_MAIN_TIMEOUT gives {main_timeout()} s; "
              f"restart it with python3 qa.py up so both agree", file=sys.stderr)   # stdout is the MCP channel
