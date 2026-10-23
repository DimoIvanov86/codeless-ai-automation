"""Device operations on an Android phone (screenshot, terminate, per-test reset, storage) — the twin of
ios_device_ops.py."""
import os
import subprocess
import sys
from pathlib import Path

from ai_config import resolve_udid, native_url, connected_devices, BUNDLE_ID, DEVICE_ERRORS
from android_device import AndroidDevice


def _device():
    """The Android driver for this run's phone and port."""
    return AndroidDevice(native_url(), resolve_udid())


def screenshot(dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(_device().screenshot_png())


def terminate():
    body = _device().terminate()
    if body.get("ok") is not True:
        raise RuntimeError(f"force-stop did not confirm the kill: {body}")
    return body


def terminate_over_usb(udid, bundle):
    """adb force-stop of `bundle` on phone `udid`, verified with pidof. Returns 0, or None when it did not confirm."""
    return 0 if AndroidDevice(native_url(), udid).terminate(bundle).get("ok") else None


def terminate_and_verify(udid, port, bundle):
    """Session end. There is no /terminate route on the UiAutomator2 server: adb force-stop + pidof is the kill."""
    return 0 if AndroidDevice(f"http://localhost:{port}", udid).terminate(bundle).get("ok") else None


def free_mb(udid):
    """Free storage on the phone in MB (`df /data`), or None when unreadable."""
    try:
        out = subprocess.run(["adb", "-s", udid, "shell", "df", "-k", "/data"],
                             capture_output=True, text=True, timeout=20).stdout.splitlines()
        return int(out[-1].split()[3]) // 1024
    except (OSError, subprocess.SubprocessError, IndexError, ValueError):
        return None


def uninstall_ours(udid, bundle):
    """Nothing to uninstall at session end: a force-stopped app stays stopped, and a reinstall costs time."""


def server_bound_udid():
    """The serial the server on this port was started for, recorded by android_up.sh; '' if unknown."""
    try:
        port = native_url().rsplit(":", 1)[1]
        return (Path(os.environ.get("TMPDIR", "/tmp")) / f"cl_android_server_{port}.udid").read_text().strip()
    except (OSError, IndexError):
        return ""


def clear_orphanable_alerts(rounds=3):
    """Dismiss any permission dialog that is up now, while its owner is still alive (as on iOS)."""
    try:
        device = _device()
        for _ in range(rounds):
            if not device.permission(wait=0).get("ok"):
                return
    except DEVICE_ERRORS:
        pass                     # no server yet — the reset still does the real work


def clean_install():
    """The per-test reset: dismiss a dialog while its owner is alive, then force-stop and `pm clear` (logs out and
    revokes permissions). A new build is installed once per session by android_up.sh."""
    from device_ops import log_storage   # device_ops imports this module, so a top-level import would be circular
    udid = resolve_udid()
    bound = server_bound_udid()
    if bound and bound != udid:
        print(f"!! device mismatch: aborting before reset.\n"
              f"   the server on this port drives : {bound}\n"
              f"   the reset would target         : {udid}\n"
              f"   fix: python3 qa.py down && python3 qa.py up --udid {udid}")
        sys.exit(2)
    clear_orphanable_alerts()
    # A notification shade left pulled down covers the app, so every test would fail at its first check.
    subprocess.run(["adb", "-s", udid, "shell", "cmd", "statusbar", "collapse"], capture_output=True, timeout=15)
    print(f"android reset: clearing {BUNDLE_ID} data (fresh logged-out state) ...")
    free_before = free_mb(udid)
    r = _device().reset_app()
    log_storage(udid, "clean_install", free_before, free_mb(udid))
    if r.get("ok") is not True:
        print("!! android reset failed:", r.get("error"))
        return {"clean_install": "failed"}
    return {"clean_install": "ok", "mode": "pm clear"}


def device_labels():
    """serial -> human label (the phone's model) via adb."""
    out = {}
    for serial in connected_devices():
        model = subprocess.run(["adb", "-s", serial, "shell", "getprop", "ro.product.model"],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        out[serial] = model or serial[-8:]
    return out
