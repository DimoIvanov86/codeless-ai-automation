#!/usr/bin/env python3
"""Run a session of codeless tests and write one report: output/results/emailable-report.html.

Usage:
  python3 base/run_suite.py steps/ios/examples/searchArticle.steps.json [more specs ...]
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from accounts import gen_reg_email
from ai_config import (BLIND, BUNDLE_ID, CHEAP, DEFAULT_PORT, DEVICE_ERRORS, PLATFORM, REPO, SESSION_DIR, STRONG,
                       connected_devices, is_blind, journal_path, model_prefs, native_url, pin_model, platform_profile,
                       resolve_udid, test_case_of, test_overall, tier_env)
from device_ops import platform_ops, STACK_SCRIPT, ensure_native_server, restart_native_server
from android_device import AndroidDevice


def _has_journal(steps_path):
    """True if a promoted replay journal exists for this spec's test_case."""
    return journal_path(_test_case(steps_path), steps_path).exists()


def _test_case(steps_path):
    p = steps_path if Path(steps_path).is_absolute() else REPO / steps_path
    return test_case_of(p)


def _load_spec(steps_path):
    p = Path(steps_path)
    if not p.is_absolute():
        p = REPO / p
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def _usage_limited(tc):
    """The Claude usage-limit message run_ai recorded for this test, else '' (see run_ai.USAGE_LIMIT_MARKER)."""
    try:
        return json.loads((SESSION_DIR / f"{tc}.json").read_text()).get("usage_limited") or ""
    except (OSError, ValueError):
        return ""


def _report_deferred(tests):
    """List the tests the usage limit left unrun and write them to a file a re-run can read."""
    deferred = [t for t in tests if _usage_limited(_test_case(t))]
    out = REPO / "output/results/deferred_specs.txt"
    if not deferred:
        out.unlink(missing_ok=True)
        return
    out.write_text("\n".join(deferred) + "\n")
    print(f"\n!! {len(deferred)} test(s) inconclusive because Claude's usage limit was hit: "
          f"{_usage_limited(_test_case(deferred[0]))}")
    for t in deferred:
        print(f"     {t}")
    print(f"   re-run them after the reset:  python3 base/run_suite.py $(cat {out.relative_to(REPO)})")


def _run(env):
    subprocess.run(["python3", "base/run_ai.py"], cwd=str(REPO), env=env)


# Multi-device pool: every connected phone (or CL_DEVICES) gets local port CL_SERVER_PORT_BASE + i.
# On iOS each phone must be provisioned for the XCUITest runner once (docs/SETUP.md).
class Device:
    """One phone in the pool; the single-device default injects no env, so it keeps the unsuffixed paths."""
    def __init__(self, udid, local_port, inject, label=""):
        self.udid = udid
        self.local_port = local_port
        self.url = f"http://localhost:{local_port}"
        self.label = label or (f"{udid[-8:]}" if udid else "(default)")
        self.env = {} if not inject else {
            "CL_UDID": udid,
            "CL_SERVER_URL": self.url,
            "CL_SERVER_PORT": str(local_port),
            "CL_RUN_SLOT": str(local_port),   # path-isolation slot (ai_config.run_slot)
            "CL_NATIVE_REBUILD": "0",
            "CL_SKIP_REPORT": "1",
            "CL_DEVICE_LABEL": f"{self.label} :{local_port}",
        }
        self.restart_count = 0


def _device_labels():
    return platform_ops.device_labels()


def _discover_udids():
    """CL_DEVICES (comma-separated) if set, else every connected phone of this platform."""
    env = os.environ.get("CL_DEVICES", "").strip()
    if env:
        return [u.strip() for u in env.split(",") if u.strip()]
    single = os.environ.get("CL_UDID", "").strip()
    if single:
        return [single]
    # sorted, so each phone keeps the same port from run to run
    return connected_devices()


def _build_pool():
    """Returns (devices, is_multi); one device or none gives a single non-injecting Device."""
    base_port = int(os.environ.get("CL_SERVER_PORT_BASE", DEFAULT_PORT))
    udids = _discover_udids()
    if len(udids) <= 1:
        return [Device(udids[0] if udids else "", base_port, inject=False)], False
    labels = _device_labels()
    return [Device(u, base_port + i, inject=True, label=f"{labels.get(u, u[-8:])} ({u[-6:]})")
            for i, u in enumerate(udids)], True


def _reachable(url):
    try:
        with urllib.request.urlopen(url + "/status", timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


def _connected_udids():
    """Connected device ids, or None when the lookup itself fails (not the same as "phone gone")."""
    try:
        return set(connected_devices())
    except (OSError, subprocess.SubprocessError) as e:
        print(f"    (device lookup failed: {e})")
        return None


def _recover_or_skip(dev, label):
    """Retry a failed bring-up once if the phone is still connected (usually stale state); skip it if it is gone."""
    connected = _connected_udids()
    if connected is not None and dev.udid not in connected:
        print(f"!! skipping {label} {dev.udid}: the phone is not connected.")
        return False
    print(f"    {label} {dev.udid} is connected but its server did not come up — "
          f"killing its stack and retrying once ...")
    _restart_device(dev)
    if _reachable(dev.url):
        print(f"    {label} {dev.udid} recovered.")
        return True
    print(f"!! skipping {label} {dev.udid}: still unreachable at {dev.url} after a clean retry.")
    return False


def _wait_reachable(url, timeout=60):
    """Wait for /status: a fresh server can be briefly busy, and launching a second one on the phone breaks both."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _reachable(url):
            return True
        time.sleep(2)
    return _reachable(url)


def _bringup_device(dev):
    """Start a device's server without rebuilding; True when it answers."""
    env = dict(os.environ, CL_UDID=dev.udid, CL_SERVER_PORT=str(dev.local_port))
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "up"],
                       cwd=str(REPO), env=env, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"    !! {STACK_SCRIPT.name} up failed for {dev.udid}: {e}")
    return _reachable(dev.url)


def _restart_device(dev):
    """Restart one device's server to clear long-session degradation."""
    env = dict(os.environ, CL_UDID=dev.udid, CL_SERVER_PORT=str(dev.local_port))
    print(f"    native: recycling resident server for {dev.udid} (:{dev.local_port}) ...")
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "stop"],
                       cwd=str(REPO), env=env, timeout=60)
        subprocess.run(["bash", str(STACK_SCRIPT), "up"],
                       cwd=str(REPO), env=env, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"    !! per-device restart failed for {dev.udid}: {e}")


def run_test(steps, dev, order, opts, extra_env=None):
    """Run one spec on one device: replay when a journal exists, else the model with escalation."""
    _recycle_server_if_due(dev, opts.restart_every)

    print(f"\n--- [{order + 1}] {steps}" + (f"  @{dev.udid or 'default'}:{dev.local_port}" if dev.env else "") + " ---")
    env = dict(os.environ, **dev.env, **(extra_env or {}), CL_STEPS_FILE=steps, SESSION_NEW="0", SESSION_ORDER=str(order))
    # One sign-up address per test: a resumed escalation must type the address the first attempt registered.
    env["CL_REGISTER_EMAIL"] = gen_reg_email()
    spec = _load_spec(steps)
    if opts.mode in ("auto", "replay") and _has_journal(steps):
        print("    (replay-first: journal found)")
        if opts.mode == "replay":   # replay only, as qa.py --replay replay promises: no model rescue
            env["CL_NO_RESCUE"] = "1"
        subprocess.run(["python3", "base/replay_ai.py"], cwd=str(REPO), env=env)
        return
    if opts.mode == "replay":
        print("    skipped: no journal, and CL_REPLAY_MODE=replay never mints")
        return
    # A spec with no steps mints with the discovery tier.
    tc = _test_case(steps)
    if is_blind(spec):
        print(f"    blind discovery: {BLIND[0]} @ {BLIND[1]} (timeout {BLIND[2]}s) — minting first journal ...")
        _run(dict(env, **tier_env(BLIND)))
        return
    if not opts.escalate:
        _run(env)
        return
    # Escalate by resuming on the live phone first: a fresh re-run would repeat every side effect of the failed
    # attempt (something sent twice), so its counts would no longer match.
    start_strong = opts.prefs.get(tc) == "max"
    # CL_NO_TEARDOWN keeps the app open after a failure so the escalation can continue from that screen.
    _run(dict(env, **tier_env(STRONG if start_strong else CHEAP), CL_NO_TEARDOWN="1"))
    if _usage_limited(tc):
        return   # Claude is unavailable, not the test failing: escalating would only repeat the same refusal
    if not start_strong and test_overall(tc) != "pass":
        _escalate(tc, spec, env)


def _recycle_server_if_due(dev, restart_every):
    if restart_every > 0 and dev.restart_count > 0 and dev.restart_count % restart_every == 0:
        if dev.env:
            _restart_device(dev)
        else:
            restart_native_server()
    dev.restart_count += 1


def _escalate(tc, spec, env):
    """CHEAP did not pass `tc`: run it on STRONG, resuming on the live phone when there is something to resume onto,
    then fresh, and pin the test to STRONG when that passes."""
    if spec.get("second_device"):
        # A two-phone test is never resumed: both phones would have to be picked up where they stopped.
        print(f"    escalate {tc}: {CHEAP[1]} failed -> two-phone test, no resume; fresh {STRONG[1]} run ...")
    elif _app_is_midflow(env):
        print(f"    escalate {tc}: {CHEAP[1]} failed -> {STRONG[1]} resuming mid-flow on the live "
              f"phone (no reinstall; continues the recording from the last passed step) ...")
        _run(dict(env, **tier_env(STRONG), CL_RESUME="1", CL_CLEAN_INSTALL="0"))
    else:
        # Resuming onto a dead or signed-out app would record a route without the login.
        print(f"    escalate {tc}: {CHEAP[1]} failed; the app is not mid-flow (dead or signed out) -> "
              f"skipping the resume, going straight to a fresh {STRONG[1]} run ...")
    if test_overall(tc) != "pass" and not _usage_limited(tc):
        print(f"    {tc} still not passing -> {STRONG[0]} @ {STRONG[1]} fresh (clean install) ...")
        _run(dict({k: v for k, v in env.items() if k != "CL_REGISTER_EMAIL"}, **tier_env(STRONG),
                  CL_CLEAN_INSTALL="1"))
    if _usage_limited(tc):
        return   # as after the first run: Claude is unavailable, not a real failure; the deferred list names it
    if test_overall(tc) == "pass":
        pin_model(tc, "max")
        print(f"    -> {STRONG[1]} passed; pinned {tc} -> start at {STRONG[1]} next run")
    else:
        print(f"    {tc} failed on both {CHEAP[1]} and {STRONG[1]} -> real failure (not pinned).")


def _app_is_midflow(env):
    """True when the app is running and signed in, i.e. there is something to resume onto.

    /find answers found=false for a terminated app too, so this needs positive evidence: app.json's
    `landmarks.signed_in` (in the platform block) must be found and `landmarks.signed_out` not. Without landmarks it
    answers False, which only costs the resume shortcut."""
    marks = platform_profile().get("landmarks") or {}
    signed_out, signed_in = marks.get("signed_out"), marks.get("signed_in")
    if not signed_in:
        return False
    url = env.get("CL_SERVER_URL") or native_url()

    def found(query):
        if PLATFORM == "android":   # the UiAutomator2 server has no /find; the host-side driver resolves it
            device = AndroidDevice(url, env.get("CL_UDID") or resolve_udid())
            return device.find({"query": query}).get("found") is True
        req = urllib.request.Request(url + "/find", data=json.dumps({"query": query}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return bool(json.loads(r.read().decode() or "{}").get("found"))

    try:
        if signed_out and found(signed_out):
            return False
        return found(signed_in)
    except DEVICE_ERRORS:
        return False


def _referee_report():
    """Write the referee report: what the session did to the replay cache."""
    try:
        subprocess.run(["python3", "base/report_referee.py"], cwd=str(REPO), timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("referee report failed:", e)


def _terminate_app_everywhere(devices):
    """Kill the app on every device before the servers stop (/terminate needs a live server)."""
    for dev in devices:
        platform_ops.terminate_and_verify(dev.udid, dev.local_port, BUNDLE_ID)


def _uninstall_everywhere(devices, force=False):
    """Uninstall the app and the test runner at session end, unless CL_KEEP_SERVERS=1.

    iOS relaunches a recently used app in the background, and the runner's container keeps XCTest attachments;
    the next session reinstalls both anyway."""
    if not force and os.environ.get("CL_KEEP_SERVERS") == "1":
        return
    for dev in devices:
        if dev.udid:
            platform_ops.uninstall_ours(dev.udid, BUNDLE_ID)


def _teardown_servers(udid, force=False):
    """Stop every device server and USB forward; `force` ignores CL_KEEP_SERVERS (abort path)."""
    if not force and os.environ.get("CL_KEEP_SERVERS") == "1":
        print("   (CL_KEEP_SERVERS=1 — leaving resident servers up)")
        return
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "stop-all"],
                       cwd=str(REPO), env=dict(os.environ, CL_UDID=udid), timeout=60)
        print("   resident servers + USB forwards torn down — clean state for next run.")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"   (teardown: stop-all failed: {e})")


def _spec_accounts(spec):
    """The app.json account names a spec signs in with — its own and, for a two-phone spec, phone 2's."""
    names = {(spec.get("account") or {}).get("name"),
             ((spec.get("second_device") or {}).get("account") or {}).get("name")}
    return {n for n in names if n}


class _Dispatcher:
    """Hands out the session's tests to the phone workers: one-phone tests first, then two-phone tests.

    A two-phone test needs two free phones and reserves its accounts while it runs (two sessions on one account sign
    each other out). Phone 1 is the one that comes first in the pool order; CL_PAIR_DEVICES=<udid>,<udid> limits
    which phones may pair. With fewer than two pairable phones, two-phone tests are skipped."""

    def __init__(self, singles, pairs, pair_order):
        self.cv = threading.Condition()
        self.singles = list(singles)
        self.pairs = list(pairs)
        self.rank = {u: i for i, u in enumerate(pair_order)}   # lower rank = phone 1
        self.reserved = set()                   # accounts held by running two-phone tests
        self.in_use = {}                        # account -> how many running one-phone tests sign in with it
        self.waiting = []                       # free phones, oldest first
        self.assigned = {}
        self.active = set(pair_order)
        self.stopped = False

    def add_worker(self, udid):
        with self.cv:
            self.active.add(udid)

    def stop(self):
        with self.cv:
            self.stopped = True
            for job in self.assigned.values():
                job[-1].set()
            self.cv.notify_all()

    def _pairable(self, udid):
        return udid in self.rank

    def _runnable_pair(self):
        busy = self.reserved | {a for a, n in self.in_use.items() if n}
        return next((p for p in self.pairs if not (p[2] & busy)), None)

    def _waiting_partner(self, udid):
        return next((u for u in self.waiting if u != udid and self._pairable(u)), None)

    def _drop_pairs_if_unpairable(self):
        if self.pairs and sum(1 for u in self.active if self._pairable(u)) < 2:
            for _, steps, _ in self.pairs:
                print(f"    skipped {steps}: a two-phone spec needs two phones that can pair (only "
                      f"{sum(1 for u in self.active if self._pairable(u))} available)")
            self.pairs = []

    def next_job(self, udid):
        """Block until there is work for phone `udid`; None when nothing is left for it."""
        with self.cv:
            while not self.stopped:
                if udid in self.assigned:
                    self._leave_waiting(udid)
                    return self.assigned.pop(udid)
                self._drop_pairs_if_unpairable()
                i = next((k for k, s in enumerate(self.singles) if not (s[2] & self.reserved)), None)
                if i is not None:
                    return self._take_single(self.singles, i)
                pair = self._runnable_pair() if self._pairable(udid) else None
                partner = self._waiting_partner(udid) if pair else None
                if partner:
                    return self._start_pair(udid, partner, pair)
                if not (self.singles or self.pairs or self.reserved and udid in self.rank):
                    self._leave_waiting(udid)
                    self.active.discard(udid)
                    self.cv.notify_all()
                    return None
                self._wait(udid, 5.0)
            return None

    def _wait(self, udid, timeout):
        if udid not in self.waiting:
            self.waiting.append(udid)
        self.cv.wait(timeout=max(0.1, timeout))

    def _leave_waiting(self, udid):
        if udid in self.waiting:
            self.waiting.remove(udid)

    def _take_single(self, items, i):
        order, steps, accounts = items.pop(i)
        for a in accounts:
            self.in_use[a] = self.in_use.get(a, 0) + 1
        return ("single", order, steps, accounts)

    def _start_pair(self, udid, partner, pair):
        self.pairs.remove(pair)
        order, steps, accounts = pair
        self.reserved |= accounts
        self._leave_waiting(udid)
        self._leave_waiting(partner)
        done = threading.Event()
        phone1, phone2 = sorted((udid, partner), key=self.rank.get)
        host_job = ("pair", order, steps, accounts, phone2, done)
        guest_job = ("guest", done)
        self.assigned[partner] = host_job if partner == phone1 else guest_job
        self.cv.notify_all()
        return host_job if udid == phone1 else guest_job

    def finish(self, job):
        with self.cv:
            if job[0] == "single":
                for a in job[3]:
                    self.in_use[a] -= 1
            elif job[0] == "pair":
                self.reserved -= job[3]
                job[-1].set()
            self.cv.notify_all()


class Options:
    """The session settings every test run reads."""

    def __init__(self):
        self.mode = os.environ.get("CL_REPLAY_MODE", "auto")  # auto | model | replay
        self.restart_every = int(os.environ.get("CL_RESTART_EVERY", "4"))   # tests between server restarts
        self.escalate = os.environ.get("CL_ESCALATE", "1") == "1"
        self.prefs = model_prefs()


def finish_session(tests):
    _referee_report()
    _report_deferred(tests)
    print("\n=== session done -> output/results/emailable-report.html ===")


def run_single(tests, dev, opts):
    """One phone: run the tests in order."""
    print(f"=== AI test session: {len(tests)} test(s) | CL_REPLAY_MODE={opts.mode} ===")
    # the up-front rebuild must target the phone the tests run on
    if dev.udid:
        os.environ["CL_UDID"] = dev.udid
    os.environ["CL_SERVER_PORT"] = str(dev.local_port)   # native_url() and every child read it
    # A pool cut to this one phone carries the dispatcher's env, but no dispatcher writes the report at the end of
    # this path: each child writes it, as for a lone phone.
    dev.env.pop("CL_SKIP_REPORT", None)
    # build the server once per session; the per-test runs only relaunch it
    if os.environ.get("CL_NATIVE_REBUILD", "1") != "0":
        if not ensure_native_server(rebuild=True):
            print("!! aborting session: device server build or bring-up failed.")
            sys.exit(2)
        os.environ["CL_NATIVE_REBUILD"] = "0"
    try:
        for i, steps in enumerate(tests):
            if _load_spec(steps).get("second_device"):
                print(f"    skipped {steps}: a two-phone spec needs two iPhones connected over USB (and no "
                      f"CL_UDID pin)")
                continue
            run_test(steps, dev, i, opts)
    finally:
        _on_each_phone([dev], "terminate", _terminate_app_everywhere)
        _teardown_servers(dev.udid)
        _on_each_phone([dev], "uninstall", _uninstall_everywhere)
    finish_session(tests)


def _on_each_phone(devices, what, fn):
    """`fn([phone])` for each phone, each guarded: a phone unplugged mid-session raises here, and that must neither
    spare the other phones nor cut the session's end short."""
    for d in devices:
        try:
            fn([d])
        except Exception as e:  # noqa: BLE001 — device calls on a phone that may be gone; the session must still end
            print(f"   (session end {d.udid[-6:] or 'phone'}: {what} failed: {e})")


def stop_everything(devices):
    """Abort-path teardown, ignoring CL_KEEP_SERVERS."""
    _on_each_phone(devices, "terminate", _terminate_app_everywhere)
    _teardown_servers(devices[0].udid, force=True)
    _on_each_phone(devices, "uninstall", lambda phones: _uninstall_everywhere(phones, force=True))


def abort_session(devices, msg):
    print(f"!! aborting session: {msg}")
    stop_everything(devices)
    sys.exit(2)


def bring_up_pool(devices, test_count):
    """Build once against device 0 (unless CL_NATIVE_REBUILD=0), start the other servers without rebuilding, and
    return the phones whose server answers."""
    d0 = devices[0]
    rebuild = os.environ.get("CL_NATIVE_REBUILD", "1") != "0"   # --no-rebuild applies to multi-phone runs too
    print(f"device 0: {'rebuild and ' if rebuild else ''}bring-up ...")
    env = dict(os.environ, CL_UDID=d0.udid, CL_SERVER_PORT=str(d0.local_port))
    try:
        rc = subprocess.run(["bash", str(STACK_SCRIPT), "up", *(["--rebuild"] if rebuild else [])],
                            cwd=str(REPO), env=env, timeout=900).returncode
    except (OSError, subprocess.SubprocessError) as e:
        print(f"!! device 0 bring-up failed: {e}")
        rc = 1
    if rc != 0:
        abort_session(devices, "device 0 server build or bring-up failed.")
    # device 0 is already up from the build: wait for it, never start a second server on it
    live = []
    if _wait_reachable(d0.url, timeout=60) or _recover_or_skip(d0, "device 0"):
        live.append(d0)
    for d in devices[1:]:
        if _bringup_device(d) or _recover_or_skip(d, "device"):
            live.append(d)
    if not live:
        abort_session(devices, "no device servers reachable (see above).")
    if len(live) < len(devices):
        print(f"native: {len(live)} of {len(devices)} device(s) usable, {len(devices) - len(live)} skipped. Tests "
              f"are queued, not pre-assigned, so all {test_count} still run.")
    print(f"native: {len(live)} resident server(s) reachable.")
    return live


def release_device(dev, dispatch, released):
    """Release a phone as soon as its queue is empty, before the server's idle watchdog fires."""
    if not dev.udid or os.environ.get("CL_KEEP_SERVERS") == "1" or dispatch.stopped:
        return
    print(f"   {dev.udid[-6:]} (:{dev.local_port}) has no tests left, releasing it now")
    env = dict(os.environ, CL_UDID=dev.udid, CL_SERVER_PORT=str(dev.local_port))
    steps = (("terminate", lambda: _terminate_app_everywhere([dev])),
             (f"{STACK_SCRIPT.name} stop",
              lambda: subprocess.run(["bash", str(STACK_SCRIPT), "stop"], cwd=str(REPO), env=env, timeout=60)),
             ("uninstall", lambda: _uninstall_everywhere([dev])))
    for step, fn in steps:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — an exception here would abort the other phones' workers
            print(f"   (release {dev.udid[-6:]}: {step} failed: {e})")
    released.add(dev.udid)


def drain(dev, dispatch, by_udid, opts, released):
    """One phone's worker: take tests from the queue until it is empty."""
    while True:
        job = dispatch.next_job(dev.udid)
        if job is None:
            release_device(dev, dispatch, released)
            return
        if job[0] == "guest":
            job[1].wait()
            continue
        try:
            if job[0] == "pair":
                phone2 = by_udid[job[4]]
                print(f"    two-phone test on {dev.label} (phone 1) + {phone2.label} (phone 2), accounts "
                      f"{sorted(job[3])} reserved until it ends")
                run_test(job[2], dev, job[1], opts,
                         extra_env={"CL_UDID_2": phone2.udid, "CL_SERVER_PORT_2": str(phone2.local_port),
                                    "CL_DEVICE_LABEL_2": phone2.label})
                phone2.restart_count += 1
            else:
                run_test(job[2], dev, job[1], opts)
        finally:
            dispatch.finish(job)


def run_multi(tests, devices, opts):
    """Several phones: one worker per phone, each taking the next test from a shared queue."""
    print(f"=== AI test session: {len(tests)} test(s) across {len(devices)} devices | CL_REPLAY_MODE={opts.mode} ===")
    for d in devices:
        print(f"    device: {d.udid}  local :{d.local_port} -> {d.url}")
    live = bring_up_pool(devices, len(tests))
    singles, pairs = [], []
    for i, steps in enumerate(tests):
        spec = _load_spec(steps)
        item = (i, steps, _spec_accounts(spec))
        (pairs if spec.get("second_device") else singles).append(item)
    pair_pref = [u.strip() for u in os.environ.get("CL_PAIR_DEVICES", "").split(",") if u.strip()]
    live_udids = [d.udid for d in live]
    pair_order = [u for u in pair_pref if u in live_udids] if pair_pref else live_udids
    dispatch = _Dispatcher(singles, pairs, pair_order)
    for u in live_udids:
        dispatch.add_worker(u)
    by_udid = {d.udid: d for d in live}
    released = set()
    pool = ThreadPoolExecutor(max_workers=len(live))
    futures = [pool.submit(drain, d, dispatch, by_udid, opts, released) for d in live]
    try:
        for f in futures:
            f.result()
    except BaseException as e:   # incl. KeyboardInterrupt: never leave runaway servers behind
        dispatch.stop()
        print(f"!! session error: {e}; tearing down resident servers and USB forwards ...")
        stop_everything(devices)
        raise
    finally:
        pool.shutdown(wait=True)
    # children skip the report; build it once here
    try:
        subprocess.run(["python3", "base/report_ai.py"], cwd=str(REPO), timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("report generation failed:", e)
    remaining = [d for d in devices if d.udid not in released]
    _on_each_phone(remaining, "terminate", _terminate_app_everywhere)
    _teardown_servers(devices[0].udid)
    _on_each_phone(remaining, "uninstall", _uninstall_everywhere)
    finish_session(tests)


def main():
    tests = sys.argv[1:]
    if not tests:
        print("run_suite: name at least one spec (steps/<platform>/<folder>/<test>.steps.json), or use "
              "`python3 qa.py execute-test <name>` / `execute-regression`")
        sys.exit(2)
    if SESSION_DIR.exists():
        shutil.rmtree(SESSION_DIR)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    opts = Options()
    devices, _ = _build_pool()
    # never wake more phones than the tests need (a two-phone test needs two)
    phones_needed = sum(2 if _load_spec(s).get("second_device") else 1 for s in tests)
    devices = devices[:phones_needed]
    if len(devices) > 1:
        run_multi(tests, devices, opts)
    else:
        run_single(tests, devices[0], opts)


if __name__ == "__main__":
    main()
