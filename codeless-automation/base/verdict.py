"""Verdict reconciliation: folds `expect` results into the recorded verdict, scans the device for app crashes and
builds the per-test session record."""
import datetime
import glob
import json
import os
import re
import subprocess
from pathlib import Path

from ai_config import PLATFORM, BUNDLE_ID, run_slot, resolve_udid, platform_profile
from journal import read_assert_log


def apply_assertions(rec, assert_path, baseline_expects=0):
    """Fold the `expect` results into the record: they are authoritative over the agent's own verdict.

    A step reported pass whose checks all failed becomes fail, and so does the overall verdict. A pass with no
    check at all is `unverified`; one that ran fewer checks than the cached journal (`baseline_expects`) is
    `under_verified`, which blocks promotion. Runs before promotion, so a contradicted run never reaches the cache."""
    asserts = read_assert_log(assert_path)
    rec["assertions"] = asserts
    # an indeterminate check (unreadable screen) never fails a step
    determinate = [a for a in asserts if not a.get("indeterminate")]
    if not determinate:
        if rec.get("overall") == "pass":
            rec["unverified"] = True   # nothing machine-checkable actually ran
        return rec
    # A step is contradicted only when none of its checks passed, so one imperfect probe cannot sink it.
    by_step = {}
    for a in determinate:
        by_step.setdefault(a.get("step") or 0, []).append(a)
    stepmap = {s.get("n"): s for s in (rec.get("steps") or [])}
    contradicted = False
    masked = []
    for n, alist in by_step.items():
        if not n:
            continue
        if any(a.get("ok") for a in alist):
            # A failed sibling check would otherwise stay invisible; report it without changing the verdict.
            masked += [f"step {n}: {str(a.get('query', ''))[:60]}" for a in alist if not a.get("ok")]
            continue
        s = stepmap.get(n)
        if s and str(s.get("verdict", "")).lower() == "pass":
            s["verdict"] = "fail"
            s["note"] = (str(s.get("note", "")) + " [auto: all expect assertions failed]").strip()
        contradicted = True
    # Checks without a step are probes, not test results: reported, never failing.
    untied = [a for a in by_step.get(0, []) if not a.get("ok")]
    if untied:
        rec["untied_assert_failures"] = [str(a.get("query", ""))[:80] for a in untied]
    if masked:
        rec["masked_assert_failures"] = masked
    if contradicted and rec.get("overall") == "pass":
        rec["overall"] = "fail"
        rec["assert_failed"] = True
    # Flagged, not failed: an intentional flow change is confirmed by a human with `execute-remint`.
    if baseline_expects and len(determinate) < baseline_expects:
        rec["under_verified"] = f"{len(determinate)}/{baseline_expects} checks ran"
    return rec


def pull_app_crashes(since_epoch):
    """App crashes on the device since `since_epoch`, as {file, type, signal, frames}; [] when none or unreadable."""
    udid = resolve_udid()
    if PLATFORM == "android":
        return _pull_android_crashes(udid, since_epoch)
    process = platform_profile("ios").get("process_name")
    if not process:
        print("   (crash scan skipped: set ios.process_name in app/app.json)")
        return []
    slot = run_slot()   # one folder per device, so parallel pulls don't mix
    dst = f"/tmp/cl_crash_scan_{slot}" if slot else "/tmp/cl_crash_scan"
    try:
        os.makedirs(dst, exist_ok=True)   # idevicecrashreport needs the folder to exist
        subprocess.run(["idevicecrashreport", "-k", "-u", udid, dst],
                       capture_output=True, text=True, timeout=90)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"   (crash scan skipped: {e})")
        return []
    found = []
    for f in sorted(glob.glob(f"{dst}/{process}-*.ips")):
        if any(k in f for k in ("cpu_resource", "diskwrites", "wakeups", "jetsam", "resource")):
            continue  # performance diagnostics, not crashes
        try:
            parts = open(f, errors="ignore").read().split("\n", 1)
            head = json.loads(parts[0])
            ts = datetime.datetime.strptime(head.get("timestamp", "").strip(),
                                            "%Y-%m-%d %H:%M:%S.%f %z").timestamp()
        except (OSError, ValueError):
            try:
                ts = os.path.getmtime(f)
            except OSError:
                continue
        if ts < since_epoch - 5:
            continue  # crash predates this test
        try:
            b = json.loads(parts[1])
            exc = b.get("exception", {})
            imgs = b.get("usedImages", [])

            def _nm(i):
                try:
                    return imgs[i].get("name", "?")
                except (IndexError, AttributeError, TypeError):
                    return "?"
            bt = b.get("lastExceptionBacktrace") or (b.get("threads") or [{}])[0].get("frames", [])
            frames = [f"{_nm(fr.get('imageIndex', -1))} +{fr.get('imageOffset')} {fr.get('symbol', '')}".strip()
                      for fr in bt[:14]]
            found.append({"file": f, "type": exc.get("type"), "signal": exc.get("signal"), "frames": frames})
        except (OSError, ValueError, AttributeError, IndexError) as e:
            print(f"   (crash report {Path(f).name} unreadable: {e})")
    return found


def _pull_android_crashes(serial, since_epoch):
    """App crashes from logcat's crash buffer since the test started (a fatal exception or a native abort), in the
    same shape as the iOS reports; [] when adb fails."""
    try:
        out = subprocess.run(["adb", "-s", serial, "logcat", "-b", "crash", "-d", "-v", "epoch"],
                             capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError) as e:
        print(f"   (crash scan skipped: {e})")
        return []
    line_re = re.compile(r"^\s*(\d+\.\d+)\s+(\d+)\s+\d+\s+\w\s+[^:]+:\s?(.*)$")
    blocks = {}
    for line in out.splitlines():
        m = line_re.match(line)
        if not m or float(m.group(1)) < since_epoch - 5:
            continue
        blocks.setdefault(m.group(2), []).append(m.group(3))
    found = []
    for pid, lines in blocks.items():
        if not any(f"Process: {BUNDLE_ID}" in l or f">>> {BUNDLE_ID} <<<" in l for l in lines):
            continue
        cause = next((l for l in lines if re.match(r"[\w.$]+(Exception|Error)\b", l.strip())), "")
        signal = next((l for l in lines if l.strip().startswith("signal ")), "")
        frames = [l.strip() for l in lines if l.strip().startswith(("at ", "#"))][:14]
        found.append({"file": f"logcat -b crash (pid {pid})", "type": cause.strip() or "native crash",
                      "signal": signal.strip(), "frames": frames})
    return found


def _extract_verdict_obj(result_text):
    """Brace-match the {"overall": ...} object out of the agent's result text (tolerates trailing data)."""
    idx = result_text.rfind('{"overall')
    if idx < 0:
        return {}
    depth = 0
    for j in range(idx, len(result_text)):
        if result_text[j] == "{":
            depth += 1
        elif result_text[j] == "}":
            depth -= 1
        if depth == 0:   # only the brace that closes the object brings it back to 0: the text at idx opens it
            try:
                return json.loads(result_text[idx:j + 1])
            except ValueError:
                return {}
    return {}


def build_record(run, proc, dt, finalize_info):
    """The per-test record for the session report, for the model run `run` (run_ai.ModelRun). Its `resumed_from` is
    how many actions the model inherited from a diverged replay (None on a cold run)."""
    rec = {"test_case": run.test_case, "title": run.title, "seconds": round(dt, 1), "order": run.order,
           "resumed_from": run.inherited,
           "app_killed": (finalize_info or {}).get("app_killed"),
           "app_kill_error": (finalize_info or {}).get("app_kill_error"),
           "failure_png": (finalize_info or {}).get("failure_png")}
    try:
        cc = json.loads(proc.stdout)
    except (TypeError, ValueError):
        rec.update({"overall": "inconclusive", "is_error": True, "error": "unparseable output", "steps": []})
        return rec
    if cc.get("is_error"):
        rec.update({"overall": "inconclusive", "is_error": True,
                    "error": (cc.get("result") or "")[:300], "steps": []})
        return rec
    v = _extract_verdict_obj(cc.get("result", ""))
    u = cc.get("usage", {})
    mu = cc.get("modelUsage", {}) or {}
    model = (max(mu.items(), key=lambda kv: (kv[1].get("costUSD", 0), kv[1].get("outputTokens", 0)))[0]
             if mu else "?")
    rec.update({"overall": v.get("overall", "inconclusive"), "steps": v.get("steps", []),
                "turns": cc.get("num_turns"), "cost": round(cc.get("total_cost_usd", 0), 3),
                "tokens_out": u.get("output_tokens"), "cache_read": u.get("cache_read_input_tokens"),
                "model": model, "is_error": False})
    return rec
