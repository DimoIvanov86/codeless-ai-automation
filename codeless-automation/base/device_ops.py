"""Device and server lifecycle: the per-test MCP config, server bring-up and recovery, teardown, failure
screenshots and shared flows. What is done TO the phone (screenshot, terminate, clean install) lives in
ios/ios_device_ops.py and android/android_device_ops.py, reached through `platform_ops`."""
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from ai_config import (REPO, SESSION_DIR, STEPS_FILE, PLATFORM, BUNDLE_ID, run_slot, resolve_udid, native_url,
                       device_env, flow_spec_path, journal_path, rel_to_repo, test_case_of)

STACK_SCRIPT = REPO / ("android/android_up.sh" if PLATFORM == "android" else "ios/ios_up.sh")
MCP_BACKEND = "android_native_mcp.py" if PLATFORM == "android" else "ios_native_mcp.py"
if PLATFORM == "android":
    import android_device_ops as platform_ops
else:
    import ios_device_ops as platform_ops


def write_runtime_mcp(run):
    """Write a per-test MCP config whose env block carries the journal paths and cache key (env inheritance through
    `claude -p` is not reliable). `run` is the model run (run_ai.ModelRun): its draft journal, step log, check log,
    journal key and spec hash go into that block, and its `phone2` adds a second device server for a two-phone spec."""
    base = json.loads((REPO / "base/mcp.json").read_text())
    srv = base["mcpServers"]["cl-device"]
    env = srv["env"]
    env["CL_JOURNAL"] = str(run.journal_tmp)
    env["CL_STEP_LOG"] = str(run.step_log)
    env["CL_ASSERT_LOG"] = str(run.assert_log)
    env["CL_TEST_CASE"] = run.journal_key
    env["CL_SPEC_SHA"] = run.sha
    env["CL_SPEC_FILE"] = str(STEPS_FILE)   # the whitelist for free-text assertions
    if os.environ.get("CL_REGISTER_EMAIL"):   # the run's one registration address, for the mint's run_flow
        env["CL_REGISTER_EMAIL"] = os.environ["CL_REGISTER_EMAIL"]
    if os.environ.get("CL_CLEAN_INSTALL") is not None:   # resume handoff: attach, don't reinstall
        env["CL_CLEAN_INSTALL"] = os.environ["CL_CLEAN_INSTALL"]
    env["CL_APP_LANGUAGE"] = os.environ.get("CL_APP_LANGUAGE", "en")
    env["CL_APP_LOCALE"] = os.environ.get("CL_APP_LOCALE", "en_US")
    # The --slot tag lets _pkill_mcp kill only this device's MCP; killing by name alone would cut other phones'
    # MCP servers mid-call, losing taps that had already landed.
    srv["args"] = [str(REPO / PLATFORM / MCP_BACKEND), f"--slot={run_slot() or 0}"]
    # The MCP must reach this run's phone even if the worker does not pass the environment on.
    env["CL_SERVER_URL"] = native_url()
    env["CL_SERVER_PORT"] = native_url().rsplit(":", 1)[-1]
    env["CL_UDID"] = resolve_udid()
    env["CL_PLATFORM"] = PLATFORM
    env["CL_SHOT_PX"] = os.environ.get("CL_SHOT_PX", "800")
    if os.environ.get("CL_MAIN_TIMEOUT"):   # the MCP sizes its waits to the server's main-thread bound
        env["CL_MAIN_TIMEOUT"] = os.environ["CL_MAIN_TIMEOUT"]
    env["CL_BUNDLE_ID"] = BUNDLE_ID
    if run.phone2:
        # The same MCP again for phone 2 (its tools reach the agent as mcp__cl-device-2__*); it shares the journal,
        # which tags its rows `device: 2`.
        srv2 = json.loads(json.dumps(srv))
        with device_env(run.phone2):
            slot2 = run_slot() or 0
        srv2["args"] = [str(REPO / PLATFORM / MCP_BACKEND), f"--slot={slot2}"]
        srv2["env"].update(run.phone2)
        base["mcpServers"]["cl-device-2"] = srv2
    slot = run_slot()
    out = REPO / (f".mcp.runtime.{slot}.json" if slot else ".mcp.runtime.json")
    out.write_text(json.dumps(base, indent=2))
    return out


STORAGE_LOG = REPO / "output/results/device-storage.csv"


def log_storage(udid, event, before, after):
    """Append the phone's free space around each clean install, so storage loss over long runs shows as a trend."""
    try:
        STORAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        new = not STORAGE_LOG.exists()
        with STORAGE_LOG.open("a") as f:
            if new:
                f.write("time,udid,event,test,free_before_mb,free_after_mb,delta_mb\n")
            d = (after - before) if (before is not None and after is not None) else ""
            test = os.environ.get("CL_TEST_CASE") or test_case_of(STEPS_FILE)
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{udid},{event},{test},"
                    f"{before if before is not None else ''},{after if after is not None else ''},{d}\n")
    except OSError as e:
        print(f"   (storage log not written: {e})")


def _pkill_mcp():
    """Kill only this slot's MCP server; native_teardown.sh reaps the rest."""
    os.system(f"pkill -f '{MCP_BACKEND} --slot={run_slot() or 0}' 2>/dev/null")


SERVER_API_REQUIRED = 2   # xcui-server's /status "api": the routes and parameters this client calls


def ensure_native_server(rebuild=False):
    """Bring the server up and refuse an iOS server build older than this client needs."""
    if not _ensure_native_server_up(rebuild):
        return False
    if PLATFORM == "android":
        return True
    try:
        with urllib.request.urlopen(native_url() + "/status", timeout=5) as r:
            api = int(json.loads(r.read() or b"{}").get("api") or 0)
    except (OSError, ValueError):
        return True          # reachable but /status unreadable this instant: the run's own calls will say more
    if api < SERVER_API_REQUIRED:
        print(f"!! the iOS server build is too old for this client (api {api}, needs {SERVER_API_REQUIRED}): update "
              f"xcui-server and rebuild — ios/ios_up.sh up --rebuild")
        return False
    return True


def _ensure_native_server_up(rebuild=False):
    """True once the device server answers. rebuild=True recompiles the iOS server first and treats a build failure
    as fatal; otherwise the stack is only relaunched when it is down."""
    base = native_url()

    def reachable(attempts=1):
        # A busy single-threaded server can miss one /status; retry before calling it down.
        for i in range(attempts):
            try:
                with urllib.request.urlopen(base + "/status", timeout=3) as r:
                    answered = r.status == 200
            except OSError:   # URLError and timeouts are OSErrors
                answered = False
            if answered:
                return True
            if i < attempts - 1:
                time.sleep(2)
        return False

    if rebuild and PLATFORM != "android":   # Android runs a pinned, prebuilt server APK
        print("native: rebuilding the resident server from the current source (once per run) ...")
        try:
            rc = subprocess.run(["bash", str(STACK_SCRIPT), "up", "--rebuild"],
                                cwd=str(REPO), timeout=900).returncode
        except (OSError, subprocess.SubprocessError) as e:
            print(f"!! ios_up.sh --rebuild failed: {e}")
            rc = 1
        if rc != 0:
            print("!! the server rebuild failed; aborting rather than running against an old build.")
            return False
        return reachable(attempts=6)

    if reachable(attempts=6):
        return True
    print(f"device server not reachable — bringing the stack up via `{STACK_SCRIPT.name} up` ...")
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "up"], cwd=str(REPO), timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"!! {STACK_SCRIPT.name} failed: {e}")
    if reachable(attempts=6):
        return True
    # Stop + up this device only: a shared rebuild would stall the other phones of a parallel run.
    print("!! `up` didn't revive it; hard reset (stop + relaunch this device's wedged runner) ...")
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "stop"], cwd=str(REPO), timeout=60)
        subprocess.run(["bash", str(STACK_SCRIPT), "up"], cwd=str(REPO), timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"!! {STACK_SCRIPT.name} hard-reset failed: {e}")
    if reachable(attempts=6):
        return True
    print("!! device server still not reachable after a hard reset" + (
        "" if PLATFORM == "android" else " — on a new machine build it once: ios/ios_up.sh up --rebuild"))
    return False


def restart_native_server():
    """Recycle the server session (stop + up). A long session degrades while /status stays green, so run_suite
    restarts it periodically."""
    print("native: recycling the resident server (periodic restart — avoids long-session degradation) ...")
    try:
        subprocess.run(["bash", str(STACK_SCRIPT), "stop"], cwd=str(REPO), timeout=60)
        subprocess.run(["bash", str(STACK_SCRIPT), "up"], cwd=str(REPO), timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"!! native restart failed: {e}")
    return ensure_native_server(rebuild=False)


def native_clean_install():
    """Reset the app to a fresh, signed-out state (an iOS reinstall, an Android `pm clear`); no-op when
    CL_CLEAN_INSTALL=0."""
    if os.environ.get("CL_CLEAN_INSTALL", "1") == "0":
        return {"clean_install": "skipped (CL_CLEAN_INSTALL=0)"}
    return platform_ops.clean_install()


def diagnostics_and_kill(reason):
    """On a hang: screenshot the device, kill this slot's MCP and the app, return what happened."""
    info = {"reason": reason}
    # The worker is already dead (run_claude's timeout); kill only this slot's MCP, never other phones' workers.
    _pkill_mcp()
    time.sleep(2)
    try:
        shot = REPO / "output/results/ai/ai_mcp_timeout_screen.png"
        platform_ops.screenshot(shot)
        info["screenshot"] = str(shot)
    except Exception as e:  # noqa: BLE001 — teardown goes on; the error is recorded
        info["screenshot_error"] = repr(e)
    if os.environ.get("CL_NO_TEARDOWN") == "1":
        info["app_kept"] = True   # left mid-flow for a resume handoff
        return info
    try:
        platform_ops.terminate()
        info["app_killed"] = True
    except Exception as e:  # noqa: BLE001 — teardown goes on; the error is recorded
        info["app_kill_error"] = repr(e)
    return info


def kill_app(reason="test finished"):
    """Terminate the app under test (no reinstall)."""
    info = {"reason": reason}
    _pkill_mcp()
    time.sleep(2)
    try:
        platform_ops.terminate()
        info["app_killed"] = True
    except Exception as e:  # noqa: BLE001 — teardown goes on; the error is recorded
        info["kill_error"] = repr(e)
    return info


def _overall_verdict(stdout):
    try:
        res = json.loads(stdout).get("result", "")
        ms = list(re.finditer(r'"overall"\s*:\s*"(pass|fail|inconclusive)"', res))
        return ms[-1].group(1) if ms else "inconclusive"
    except (TypeError, ValueError, AttributeError):
        return "inconclusive"


def finalize(stdout, test_case):
    """After a run that did not time out: screenshot the final screen on fail/inconclusive, then kill the app."""
    info = {"verdict": _overall_verdict(stdout)}
    _pkill_mcp()
    time.sleep(2)
    if info["verdict"] in ("fail", "inconclusive"):
        try:
            SESSION_DIR.mkdir(parents=True, exist_ok=True)
            png_name = f"{test_case}_failure.png"
            platform_ops.screenshot(SESSION_DIR / png_name)
            info["failure_png"] = png_name
        except Exception as e:  # noqa: BLE001 — teardown goes on; the error is recorded
            info["failure_screen_error"] = repr(e)
    if os.environ.get("CL_NO_TEARDOWN") == "1" and info["verdict"] in ("fail", "inconclusive"):
        info["app_kept"] = True   # left mid-flow for a resume handoff
        return info
    # A flow's rescue hands the phone back, signed in, to the test that called it.
    if os.environ.get("CL_FLOW_CALL") == "1" and info["verdict"] == "pass":
        info["app_kept"] = True
        return info
    try:
        platform_ops.terminate()
        info["app_killed"] = True
    except Exception as e:  # noqa: BLE001 — teardown goes on; the error is recorded
        info["app_kill_error"] = repr(e)
    return info


def ensure_flows(spec):
    """Mint every shared flow `spec` calls whose journal is missing or stale. Returns (ok, note).

    Called only at the start of a test, never inside a mint: a nested mint ends by killing this phone's MCP, which
    inside run_flow would be the caller's own. One lock per flow, so a second phone waits and finds it minted."""
    from run_ai import spec_sha   # here, not at the top: run_ai imports this module
    for name in dict.fromkeys(st["flow"] for st in spec.get("steps") or [] if st.get("flow")):
        fspec = flow_spec_path(name)
        if not fspec.exists():
            return False, f"flow '{name}' not found under app/flows/{PLATFORM}/"
        jp = journal_path(name, fspec)

        def current():
            try:
                return json.loads(jp.read_text().splitlines()[0]).get("spec_sha") == spec_sha(fspec)
            except (OSError, IndexError, ValueError):
                return False
        if current():
            continue
        if os.environ.get("CL_NO_RESCUE") == "1":   # a $0 run never pays for a mint
            return False, (f"flow '{name}' has {'a stale' if jp.exists() else 'no'} journal and this run spends nothing "
                           f"— mint it first: qa execute-test {name}")
        lock = REPO / "output" / f".flow_{PLATFORM}_{name}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            if current():
                continue                            # another phone minted it while we waited
            print(f"   flow '{name}' has {'a stale' if jp.exists() else 'no'} journal — minting it before the test ...",
                  file=sys.stderr)
            env = dict(os.environ, CL_STEPS_FILE=rel_to_repo(fspec), CL_CLEAN_INSTALL="1",
                       CL_FLOW_ACCOUNT=json.dumps(spec.get("account") or {}))
            # its own run: its own generated address, a full model run with escalation, its own result file
            for k in ("CL_FLOW_CALL", "CL_NO_RESCUE", "CL_RESUME", "CL_REGISTER_EMAIL", "CL_FLOWS_DONE"):
                env.pop(k, None)
            env["CL_REPLAY_OUT"] = str(SESSION_DIR.parent / "ai" / f"flowmint_{name}{run_slot() or ''}.json")
            subprocess.run(["python3", "base/replay_ai.py"], cwd=str(REPO), env=env, timeout=3600)
            if not current():
                return False, f"flow '{name}' could not be minted (see its run above): qa execute-test {name}"
            print(f"   flow '{name}' minted", file=sys.stderr)
    return True, ""


def run_flow(name, account, rescue):
    """Run the shared flow `name` as its own replay, as the calling test's `account`. Returns (ok, note).

    A divergence inside the flow is rescued and healed into the flow's journal, so the test's journal never absorbs a
    login. rescue=False at mint: a broken flow stops the mint rather than letting the model sign in by hand. A
    register flow inherits the caller's CL_REGISTER_EMAIL, so both use the same account."""
    spec = flow_spec_path(name)
    if not spec.exists():
        return False, f"flow '{name}' not found under app/flows/{PLATFORM}/"
    out = SESSION_DIR.parent / "ai" / f"flow_{name}{run_slot() or ''}.json"
    out.unlink(missing_ok=True)
    # A flow always starts from a cleared app, even inside a resumed rescue.
    env = dict(os.environ, CL_STEPS_FILE=rel_to_repo(spec), CL_FLOW_CALL="1",
               CL_FLOW_ACCOUNT=json.dumps(account), CL_REPLAY_OUT=str(out), CL_CLEAN_INSTALL="1")
    env.pop("CL_RESUME", None)
    # the caller's per-test paths are not the flow's
    for k in ("CL_JOURNAL", "CL_TEST_CASE", "CL_SPEC_SHA", "CL_STEP_LOG", "CL_ASSERT_LOG", "CL_SPEC_FILE"):
        env.pop(k, None)
    if not rescue:
        env["CL_NO_RESCUE"] = "1"
    proc = subprocess.run(["python3", "base/replay_ai.py"], cwd=str(REPO), env=env,
                          capture_output=True, text=True, timeout=2400)
    # stderr: inside the MCP backend stdout is the protocol channel
    for line in proc.stdout.splitlines():
        print(f"     [flow {name}] {line}", file=sys.stderr)
    try:
        res = json.loads(out.read_text())
    except (OSError, ValueError):
        return False, f"flow '{name}' left no result (exit {proc.returncode}): {proc.stderr[-300:]}"
    overall = res.get("overall", "")
    if overall == "pass(replay)":
        return True, f"flow '{name}' replayed ({res.get('actions_executed')} actions, {res.get('seconds')}s)"
    if overall == "resumed-via-model":
        return True, f"flow '{name}' diverged ({str(res.get('diverged'))[:80]}) and was rescued into its own journal"
    return False, f"flow '{name}' {overall}: {str(res.get('diverged') or res.get('reason') or res.get('error'))[:160]}"
