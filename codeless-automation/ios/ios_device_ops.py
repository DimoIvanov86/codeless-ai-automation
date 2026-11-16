"""What device_ops.py and run_suite.py do to an iPhone, through the resident server and over USB (devicectl,
ideviceinfo): screenshot, terminate, the per-test clean install, storage, the session-end uninstall.
android_device_ops.py has the same functions for Android."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from ai_config import REPO, BUNDLE_ID, resolve_udid, native_url, DEVICE_ERRORS
from heartbeat import Heartbeat
from ios_timeouts import client_timeout

# The resident server's test runner app (its UI-test bundle id + ".xctrunner"), uninstalled at session end.
RUNNER_BUNDLE = os.environ.get("CL_XCUI_RUNNER_BUNDLE", "com.example.XCUIServerUITests.xctrunner")


def screenshot(dest):
    """Save the server's screenshot to `dest`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(native_url() + "/screenshot", timeout=client_timeout("/screenshot")) as r:
        dest.write_bytes(r.read())


def terminate():
    """POST /terminate on the resident server (terminates the app under test; the server keeps running)."""
    req = urllib.request.Request(native_url() + "/terminate", data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=client_timeout("/terminate")) as r:
        body = json.loads(r.read().decode() or "{}")
    # HTTP 200 is not a kill: a busy server answers ok:false while the app keeps running.
    if body.get("ok") is not True:
        raise RuntimeError(f"/terminate did not confirm the kill: {body}")
    return body


def terminate_over_usb(udid, bundle):
    """Kill the app over USB with devicectl, without the resident server (which may be wedged), and verify it
    is gone. Returns how many processes had to be killed, or None when devicectl failed.

    Processes are matched by the app's .app path, never by name: a loose name match could kill the server."""
    def _q(*args):
        with tempfile.NamedTemporaryFile(suffix=".json") as tf:
            subprocess.run(["xcrun", "devicectl", "device", "info", *args,
                            "--device", udid, "--json-output", tf.name],
                           capture_output=True, timeout=120, check=True)
            return json.load(open(tf.name)).get("result") or {}
    try:
        # --include-all-apps: without it an App Store app reads as not installed.
        app = next((a for a in (_q("apps", "--include-all-apps").get("apps") or [])
                    if a.get("bundleIdentifier") == bundle), None)
        if not app:
            print(f"   {bundle} is not installed on {udid[-6:]} (nothing to terminate)")
            return 0
        prefix = app["url"]
        pids = [p["processIdentifier"] for p in (_q("processes").get("runningProcesses") or [])
                if str(p.get("executable", "")).startswith(prefix)]
        for pid in pids:
            subprocess.run(["xcrun", "devicectl", "device", "process", "terminate",
                            "--device", udid, "--pid", str(pid), "--kill"],
                           capture_output=True, timeout=60)
        print(f"   !! app was STILL RUNNING on {udid[-6:]} — killed {len(pids)} process(es) over USB" if pids
              else f"   verified over USB: app not running on {udid[-6:]}")
        return len(pids)
    except Exception as e:  # noqa: BLE001 — last-resort teardown; report and go on
        print(f"   !! USB terminate on {udid[-6:]} FAILED too ({type(e).__name__}) — the app may still be "
              f"running and filling storage; check with devicectl before the next run")
        return None


def terminate_and_verify(udid, port, bundle):
    """Session end: terminate through the server on `port`, then verify over USB and kill what is left."""
    try:
        req = urllib.request.Request(f"http://localhost:{port}/terminate",
                                     data=json.dumps({"bundleId": bundle}).encode(),
                                     headers={"Content-Type": "application/json"})
        body = json.loads(urllib.request.urlopen(req, timeout=client_timeout("/terminate")).read().decode() or "{}")
        # HTTP 200 is not a kill
        if body.get("ok") is not True:
            raise RuntimeError(f"server answered {body}")
        print(f"   app terminated on {udid[-6:]} (:{port}) via the server")
    except Exception as e:  # noqa: BLE001 — teardown: the USB kill below must always run
        print(f"   (app terminate on {udid[-6:]} via the server failed: {type(e).__name__}: "
              f"{str(e)[:120]})")
    # the phone's process list, not the server's answer, says whether it is gone
    terminate_over_usb(udid, bundle)


def free_mb(udid):
    """Free storage on the phone in MB (lockdown com.apple.disk_usage), or None when unreadable."""
    try:
        out = subprocess.run(["ideviceinfo", "-u", udid, "-q", "com.apple.disk_usage"],
                             capture_output=True, text=True, timeout=20).stdout
        for line in out.splitlines():
            if line.startswith("AmountDataAvailable:"):
                return int(line.split(":")[1]) // 1_000_000
    except (OSError, subprocess.SubprocessError, ValueError):
        pass   # unreadable: the storage log records a blank
    return None


def uninstall(udid, bundle):
    """devicectl uninstall; True on success. Used at session end so nothing of ours stays on the phone."""
    r = subprocess.run(["xcrun", "devicectl", "device", "uninstall", "app", "--device", udid, bundle],
                       capture_output=True, text=True, timeout=120)
    return r.returncode == 0


def uninstall_ours(udid, bundle):
    """Session end: uninstall the app AND the test runner. iOS prewarms recently used apps in the background, so
    a killed app comes back on its own; the runner's container is where XCTest parks attachments."""
    before = free_mb(udid)
    gone = [b for b in (bundle, RUNNER_BUNDLE) if uninstall(udid, b)]
    after = free_mb(udid)
    delta = f", {after - before:+d} MB freed" if (before is not None and after is not None) else ""
    print(f"   uninstalled on {udid[-6:]}: {', '.join(gone) or 'nothing'}"
          f"{delta}; free {after} MB" if after is not None else
          f"   uninstalled on {udid[-6:]}: {', '.join(gone) or 'nothing'}")


def server_bound_udid():
    """The UDID the server on this port was launched for (recorded by ios_up.sh), or ''."""
    try:
        port = native_url().rsplit(":", 1)[1]
        return (Path(os.environ.get("TMPDIR", "/tmp")) / f"cl_resident_server_{port}.udid").read_text().strip()
    except (OSError, IndexError):
        return ""


def clear_orphanable_alerts(rounds=3):
    """Accept any system alert that is up before the app is killed: an alert outlives its app and would cover
    the next launch. Best effort — the server may not be up yet."""
    for _ in range(rounds):
        if not _accepted_one_alert():
            return


def _accepted_one_alert():
    try:
        req = urllib.request.Request(native_url() + "/permission", data=b'{"wait": 0}',
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=client_timeout("/permission")) as r:
            return bool(json.loads(r.read().decode() or "{}").get("button"))
    except DEVICE_ERRORS:
        return False


def clean_install():
    """Reinstall the app over USB so the test starts logged out. Without an .ipa the test starts from the
    current app state, with a warning."""
    from device_ops import log_storage   # device_ops imports this module, so a top-level import would be circular
    # Order: alerts while the app is alive, then terminate, then uninstall.
    clear_orphanable_alerts()
    try:
        terminate()
    except DEVICE_ERRORS:
        pass   # the server may not be up yet; devicectl does the real work
    # Uninstalling a live app is suspected of leaking storage: make sure it is dead first.
    udid = resolve_udid()
    bundle = BUNDLE_ID
    terminate_over_usb(udid, bundle)
    ipa = os.environ.get("CL_APP_IPA", "")
    if not (ipa and Path(ipa).exists()):
        hits = sorted((REPO / "app").glob("*.ipa"))
        # Two .ipa files means nobody chose the build under test.
        if len(hits) > 1:
            print("!! AMBIGUOUS BUILD — aborting before install.\n"
                  "   app/ holds %d .ipa files: %s\n"
                  "   fix: keep exactly one, or set CL_APP_IPA=<path>"
                  % (len(hits), ", ".join(h.name for h in hits)))
            sys.exit(2)
        ipa = str(hits[0]) if hits else ""
    if not ipa:
        print("!! native clean-install: no .ipa (set CL_APP_IPA, or put one .ipa in app/) "
              "— starting from CURRENT app state")
        return {"clean_install": "no-ipa"}
    # Reinstalling a phone other than the one the server drives would leave the driven app signed in.
    bound = server_bound_udid()
    if bound and bound != udid:
        print(f"!! DEVICE MISMATCH — aborting before install.\n"
              f"   the server on this port drives : {bound}\n"
              f"   clean-install would target     : {udid}\n"
              f"   fix: python3 qa.py down && python3 qa.py up --udid {udid}\n"
              f"        (or run with CL_UDID={bound} to use the phone already bound)")
        sys.exit(2)
    print(f"native clean-install: reinstalling {bundle} over USB (fresh logged-out state) ...")
    free_before = free_mb(udid)
    with Heartbeat():
        subprocess.run(["xcrun", "devicectl", "device", "uninstall", "app", "--device", udid, bundle],
                       capture_output=True, text=True, timeout=120)
        # one retry: a dropped USB link would leave the app uninstalled
        for attempt in (1, 2):
            r = subprocess.run(["xcrun", "devicectl", "device", "install", "app", "--device", udid, ipa],
                               capture_output=True, text=True, timeout=300)
            if r.returncode == 0 or attempt == 2:
                break
            print("   install attempt 1 failed — retrying once in 5 s:", (r.stderr or r.stdout)[-160:])
            time.sleep(5)
    free_after = free_mb(udid)
    log_storage(udid, "clean_install", free_before, free_after)
    if free_before is not None and free_after is not None:
        print(f"   device storage: {free_before} MB free before -> {free_after} MB after "
              f"({free_after - free_before:+d} MB)")
    if r.returncode != 0:
        print("!! native clean-install FAILED:", (r.stderr or r.stdout)[-300:])
        return {"clean_install": "failed", "free_mb": free_after}
    return {"clean_install": "ok", "ipa": Path(ipa).name, "free_mb": free_after}


def device_labels():
    """udid -> human label (the device's marketing name) via devicectl. {} if unavailable."""
    try:
        p = "/tmp/_cl_devicectl.json"
        subprocess.run(["xcrun", "devicectl", "list", "devices", "--json-output", p],
                       capture_output=True, timeout=20)
        data = json.loads(Path(p).read_text())
        out = {}
        for dev in data.get("result", {}).get("devices", []):
            hw = dev.get("hardwareProperties", {})
            udid = hw.get("udid")
            if udid:
                out[udid] = hw.get("marketingName") or hw.get("productType") or udid[-8:]
        return out
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return {}
