#!/usr/bin/env python3
"""Mint runner: drive one spec on a real device through headless Claude Code and the cl-device MCP server,
then judge the run and promote its journal for $0 replay.

Sibling modules: ai_config (paths, app profile), accounts, device_ops (server, MCP config, flows, teardown),
verdict (assertions, crash scan, record), journal (journal format, redaction).
"""
import contextlib
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from string import Template

from ai_config import (REPO, PLATFORM, STEPS_FILE, OUT, SESSION_DIR, JOURNALS_DIR, APP_DIR, journal_path,
                       required_flow, flow_spec_path, app_profile, OVERALL_TIMEOUT, second_device_env, device_env,
                       native_url, rel_to_repo, test_case_of, CHEAP)
from accounts import resolve_account, resolve_second_account, account_directive, phones_directive
from device_ops import (write_runtime_mcp, ensure_native_server, native_clean_install, finalize,
                        diagnostics_and_kill, ensure_flows, kill_app)
from heartbeat import Heartbeat
from journal import (sub_text, read_step_log, journal_is_clean, journal_expect_count, journal_rows, uncovered_checks,
                     credential_subs, unsure_touch_marker, mint_fault_marker, captures_file, forget_parked_heal,
                     parked_files_locked, put_journal, LOST_FAILED_CHECK, LOST_STEP_VERDICT)
from rules_mint import mint_rules
from verdict import apply_assertions, pull_app_crashes, build_record


# A count baked into a journal line ({"query": "210 items"}); reported when a route is refused.
_COUNT_LIT_IN_JOURNAL = re.compile(r'"(?:query|value)":\s*"\d[\d,]*(?:\.\d+)?\s*[KMB]?\s*[A-Za-z]*"')


def route_self_containment_error(path, spec=None):
    """'' when a recorded route can replay on its own from a fresh install, else the reason it cannot."""
    # A rescue starts with its own `launch`, so a replayed prefix plus a rescue reads as one route with two
    # launches; it diverges on the next replay. A spec that genuinely relaunches opts in with `relaunches`.
    # Two-phone routes are checked per phone, since replay clean-installs each phone on its own `launch`.
    try:
        rows = [e for e in (json.loads(line) for line in Path(path).read_text().splitlines() if line.strip())
                if e.get("tool")]
    except (OSError, ValueError):
        return "route file is unreadable"
    spec = spec or {}
    phone1 = [r for r in rows if r.get("device", 1) == 1]
    err = _phone_route_error(phone1, _route_account(spec.get("account")), int(spec.get("relaunches") or 1),
                             ("ACCOUNT_EMAIL", "ACCOUNT_PASS"))
    second = spec.get("second_device")
    if err or not second:
        return err
    phone2 = [r for r in rows if r.get("device") == 2]
    err = _phone_route_error(phone2, second.get("account") or {}, 1, ("ACCOUNT2_EMAIL", "ACCOUNT2_PASS"))
    return f"phone 2: {err}" if err else ""


def _route_account(acct):
    # as accounts.resolve_account reads it: no account means app.json's default_account, else signed out
    if acct:
        return acct
    default = app_profile().get("default_account")
    return {"name": default} if default else {"mode": "none"}


def _phone_route_error(rows, acct, allowed, placeholders):
    raw = [r["tool"] for r in rows]
    tools = ["launch" if t == "flow" else t for t in raw]   # a flow launches and creates the session itself
    if not tools:
        return "route has no actions"
    if tools[0] != "launch":
        return f"route starts with `{tools[0]}`, not `launch` — replay always begins from a fresh install"
    if tools.count("launch") > max(1, allowed):
        at = [i for i, t in enumerate(tools, 1) if t == "launch"]
        return (f"{tools.count('launch')} `launch` actions (at {at}) but only {max(1, allowed)} allowed — "
                f"a replayed prefix glued to a rescue run that reinstalled")
    # Replay starts signed out, so a login spec's route must sign in itself (any account's credential token counts).
    if (acct.get("name") or not acct.get("mode")) and raw[0] != "flow":
        blob = json.dumps(rows)
        if not (any(p in blob for p in placeholders) or any(ph in blob for ph in credential_subs())):
            return ("no credential placeholder in the route — it never creates its session, so replay "
                    "(which always starts signed out) could not reproduce it")
    return ""


_referee_overrides = {}


def referee_verdict(test_case, spec, candidate, cached, assert_log):
    """Ask the journal referee about a refused candidate; its verdict overrides the gate only when CL_REFEREE=on."""
    import journal_referee
    if journal_referee.mode() == "off":
        return None
    v = journal_referee.judge(test_case, spec, candidate, cached, assert_log)
    journal_referee.log(SESSION_DIR, test_case, v, "refuse")
    if journal_referee.mode() == "on" and v.get("promote"):
        _referee_overrides[test_case] = v
    return v


def _lines(path):
    """A marker file's non-blank lines, or [] when there is none."""
    return [line for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _truncate_journal_to_last_pass(journal_tmp, step_log):
    """Cut a resumed run's inherited recording back to the last passed step, dropping the failed step's dead ends."""
    if not (journal_tmp.exists() and step_log.exists()):
        return
    keep = 0
    for line in step_log.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("verdict") == "pass" and isinstance(e.get("seq"), int):
            keep = max(keep, e["seq"])
    lines = [line for line in journal_tmp.read_text().splitlines() if line.strip()]
    if not lines:
        return
    header = lines[:1] if '"tool"' not in lines[0] else []
    actions = lines[len(header):]
    if len(actions) > keep:
        journal_tmp.write_text("\n".join(header + actions[:keep]) + ("\n" if header or keep else ""))
        print(f"    resume: journal trimmed to the last passed step "
              f"({len(actions)} -> {keep} action(s)) — dropped the failed step's dead ends")


def _journal_matches_spec(path, sha_now):
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            head = json.loads(line)
            if not head.get("tool"):
                return head.get("spec_sha") == sha_now
            return False
    except (OSError, ValueError):
        return False
    return False


def spec_identity(path):
    """The spec's definition: every key except `_` notes, serialised canonically, so editing a note keeps the journal."""
    spec = json.loads(Path(path).read_text())
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if not str(k).startswith("_")}
        if isinstance(o, list):
            return [strip(x) for x in o]
        return o
    return json.dumps(strip(spec), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def spec_sha(path):
    return hashlib.sha1(spec_identity(path).encode("utf-8")).hexdigest()[:12]


def _journal_stats(path):
    """(spec_sha, n_actions, n_tap_coords); (None, inf, inf) when unreadable, so such a journal is always replaced."""
    try:
        sha, n, coords = None, 0, 0
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            o = json.loads(line)
            if "tool" not in o:
                sha = o.get("spec_sha", sha)
                continue
            n += 1
            if o.get("tool") == "tap_coords":
                coords += 1
        return sha, n, coords
    except (OSError, ValueError):
        return None, float("inf"), float("inf")


PROMPT_FILE = Path(__file__).with_name("mint_prompt.md")


@functools.lru_cache(maxsize=1)
def prompt_sections():
    """{section name: string.Template} from base/mint_prompt.md."""
    parts = re.split(r"^<!-- section: (\w+) -->\n", PROMPT_FILE.read_text(), flags=re.M)
    return {name: Template(text.rstrip("\n")) for name, text in zip(parts[1::2], parts[2::2])}


def prompt_text(section, **values):
    return prompt_sections()[section].safe_substitute(values)


def _phone_tag(spec, step):
    second = spec.get("second_device")
    if not second:
        return ""
    if step.get("device") == second.get("role"):
        return f"[phone 2, {second.get('role')}] "
    return f"[phone 1, {spec.get('role', 'main')}] "


def app_notes():
    """app/prompt_notes.md without its HTML comments, or ''."""
    try:
        text = (APP_DIR / "prompt_notes.md").read_text()
    except OSError:
        return ""
    return re.sub(r"<!--.*?-->", "", text, flags=re.S).strip()


def step_lines(spec, subs):
    lines = []
    for n, step in enumerate(spec["steps"], 1):
        phone = _phone_tag(spec, step)
        if step.get("flow"):
            lines.append(prompt_text("flow_step", n=n, phone=phone, flow=step["flow"]))
        else:
            lines.append(prompt_text("action_step", n=n, phone=phone, action=sub_text(step["action"], subs),
                                     expected=sub_text(step["expected"], subs)))
    return "\n".join(lines)


def build_prompt(resume=False):
    spec = json.loads(STEPS_FILE.read_text())
    email, pw, mode, tvars, provider = resolve_account(spec)
    email2, pw2 = resolve_second_account(spec)
    app = f"the {app_profile()['name']} app" if app_profile().get("name") else "the app under test"
    # in register mode `email` is the run's one generated address
    subs = {"{{ACCOUNT_EMAIL}}": email, "{{ACCOUNT_PASS}}": pw, "{{REGISTER_EMAIL}}": email,
            "{{ACCOUNT2_EMAIL}}": email2, "{{ACCOUNT2_PASS}}": pw2}
    subs.update({"{{" + k + "}}": v for k, v in tvars.items()})
    android = PLATFORM == "android"
    header = prompt_text("header", device_word="Android phone" if android else "iOS device", app=app,
                         alerts="Android" if android else "iOS")
    # A test whose session comes from a flow must never sign in by hand.
    if any(s.get("flow") for s in spec["steps"]):
        account = prompt_text("flow_account")
    else:
        account = account_directive(email, pw, mode, provider)
    if spec.get("second_device"):
        account += "\n\n" + phones_directive(spec, email2, pw2)
    # The rules tagged `audience: mint` in rules.json, so the worker gets them whether or not it loads CLAUDE.md.
    parts = [header, mint_rules()]
    if android:
        parts.append(prompt_text("android_notes"))
    notes = app_notes()
    if notes:
        parts.append(f"App notes:\n{notes}")
    parts.append(account)
    if resume:
        parts.append(prompt_text("resume"))
    parts.append(f"Test case: {spec['title']}\nSteps:\n{step_lines(spec, subs)}")
    parts.append(prompt_text("tail"))
    return "\n\n".join(parts)


# Once Claude's usage limit is hit, every later mint/rescue fails the same way. The first hit writes this marker
# (shared by every phone's worker); later calls skip Claude for CL_LIMIT_RECHECK_S and the test is recorded
# inconclusive with `usage_limited`, so run_suite can list it for a re-run after the reset.
USAGE_LIMIT_MARKER = REPO / "output/results/.claude_usage_limit.json"
_USAGE_LIMIT_RX = re.compile(r"usage limit reached|you've hit your (?:\w+ )?limit|you've reached your \w+ limit|"
                             r"spend limit reached", re.I)


def _usage_limit_line(proc):
    """The CLI's usage-limit message when `proc` ended on one, else ''."""
    # Only an errored run is read, so a test whose own screen says "limit reached" is never mistaken for it.
    try:
        errored = proc.returncode != 0 or json.loads(proc.stdout or "{}").get("is_error") is True
    except (ValueError, AttributeError):
        errored = proc.returncode != 0
    blob = (proc.stdout or "") + "\n" + (proc.stderr or "")
    m = _USAGE_LIMIT_RX.search(blob) if errored else None
    if not m:
        return ""
    start = max(blob.rfind("\n", 0, m.start()), blob.rfind('"', 0, m.start())) + 1
    return blob[start:start + 200].split('"')[0].split("\n")[0].strip()


def usage_limit_active():
    """The marker's message while the last usage-limit hit is under CL_LIMIT_RECHECK_S old, else ''."""
    try:
        mark = json.loads(USAGE_LIMIT_MARKER.read_text())
    except (OSError, ValueError):
        return ""
    if time.time() - mark.get("at", 0) < int(os.environ.get("CL_LIMIT_RECHECK_S", "1800")):
        return mark.get("message", "usage limit reached")
    return ""


def run_claude(cmd, cwd, timeout, heartbeat=False):
    """Run headless `claude -p`, retrying only transient API errors; a usage limit and a timeout are not retried."""
    limited = usage_limit_active()
    if limited:
        print(f"   Claude usage limit hit earlier in this session ({limited}) — not starting Claude")
        return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({"is_error": True, "result": limited}, ensure_ascii=False),
                                           stderr="")
    attempts = int(os.environ.get("CL_AI_RETRIES", "2"))
    last = None
    for i in range(attempts + 1):
        # The iOS server closes the app after 2 idle minutes, and the model can think that long between calls.
        # Only runs that drive the phone keep it alive; the referee also comes through here.
        beat = Heartbeat() if heartbeat and PLATFORM == "ios" else contextlib.nullcontext()
        with beat:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        last = proc
        limited = _usage_limit_line(proc)
        if limited:
            print(f"!! Claude usage limit reached: {limited}")
            USAGE_LIMIT_MARKER.parent.mkdir(parents=True, exist_ok=True)
            USAGE_LIMIT_MARKER.write_text(json.dumps({"at": time.time(), "message": limited}))
            return proc
        blob = (proc.stdout or "") + (proc.stderr or "")
        transient = proc.returncode != 0 and any(
            s in blob for s in ("Overloaded", "API Error", "rate_limit", "rate limit",
                                "529", "Connection error", "ECONNRESET"))
        if not transient:
            return proc
        if i < attempts:
            wait = 30 * (i + 1)
            print(f"   transient API error (attempt {i + 1}/{attempts + 1}); retrying in {wait}s ...")
            time.sleep(wait)
    return last


def _journal_is_current(spec):
    """True when the test's live journal was recorded from the spec's current definition (same spec_sha)."""
    live = journal_path(test_case_of(STEPS_FILE), STEPS_FILE)
    try:
        header = json.loads(live.read_text().splitlines()[0])
    except (OSError, IndexError, ValueError):
        return False
    return header.get("spec_sha") == spec_sha(STEPS_FILE)


def _spec_defect(spec):
    """'' when build_prompt can read the spec, else the first thing it would trip over."""
    if not isinstance(spec, dict):
        return "it is not an object"
    if "title" not in spec:
        return "it has no `title`"
    if not isinstance(spec.get("steps"), list):
        return "it has no `steps` list"
    for i, step in enumerate(spec["steps"], 1):
        if not isinstance(step, dict):
            return f"step {i} is not an object"
        for key in ("action", "expected"):
            if key not in step and not step.get("flow"):
                return f"step {i} has no `{key}`"
            if not isinstance(step.get(key, ""), str):
                return f"step {i}'s `{key}` is not text"
    return ""


def check_spec(spec):
    """Exit before any model spend when the spec cannot run as written; returns phone 2's env or None."""
    defect = _spec_defect(spec)
    if defect:
        print(f"!! aborting: the spec {rel_to_repo(STEPS_FILE)} is malformed — {defect}")
        sys.exit(2)
    # A login or sign-up that a shared flow covers is refused. A spec whose live journal matches this definition is
    # let through, so its rescue can still run.
    need = required_flow(spec)
    if need and _journal_is_current(spec):
        print(f"   (written-out login/sign-up allowed: the journal predates the '{need}' flow and the spec is unchanged)")
        need = None
    if need:
        note = "_tests_registration" if need == "register_email" else "_tests_login"
        print(f"!! aborting: this spec signs up / logs in by itself, but the shared flow '{need}' covers that.\n"
              f"   fix the spec: make its first step {{\"flow\": \"{need}\"}} (and drop the written-out steps), or, if the\n"
              f"   test's subject is those screens, add the note \"{note}\": true")
        sys.exit(2)
    phone2 = _second_phone(spec)         # refused before a flow mint is paid for
    flows_ok, why = ensure_flows(spec)   # mint a missing or stale flow journal before this test's MCP exists
    if not flows_ok:
        print(f"!! aborting: {why}")
        sys.exit(2)
    return phone2


def _second_phone(spec):
    """Phone 2's env for a two-phone spec, None otherwise; exits when the spec cannot run here."""
    if not spec.get("second_device"):
        return None
    if PLATFORM == "android":
        print("!! aborting: two-phone specs (`second_device`) run on iOS only; the Android backend has no phone 2")
        sys.exit(2)
    phone2 = second_device_env()
    if not phone2:
        print("!! aborting: two-phone spec but no second phone (CL_UDID_2); connect two iPhones and run it "
              "through qa.py / run_suite.py")
        sys.exit(2)
    # A mistyped `device` would silently run that step on phone 1.
    roles = (spec.get("role", "main"), spec["second_device"].get("role"))
    unknown = sorted({str(s["device"]) for s in spec.get("steps", []) if s.get("device") not in (None, *roles)})
    if unknown:
        print(f"!! aborting: step `device` {unknown} is neither phone's role {list(roles)}")
        sys.exit(2)
    return phone2


@dataclass
class ModelRun:
    """What one model run is about and where it records: describe_run names it, prepare_logs adds what a resume took
    over, and the later phases read it (here, in device_ops.write_runtime_mcp and in verdict.build_record)."""
    spec: dict
    phone2: dict        # phone 2's env for a two-phone spec, else None
    resume: bool        # escalation / divergence handoff: continue mid-flow
    test_case: str      # the session record's name: the journal key plus SESSION_TAG
    title: str
    order: int
    journal_key: str    # replay-cache key (no SESSION_TAG)
    sha: str
    journal_tmp: Path
    step_log: Path
    assert_log: Path
    inherited: int = None        # actions inherited from an earlier attempt (None on a fresh run)
    inherited_faults: int = 0    # fault lines inherited from it


def describe_run(spec, phone2):
    """Name this run and the files it records into. Nothing is written yet."""
    journal_key = test_case_of(STEPS_FILE)
    return ModelRun(
        spec=spec, phone2=phone2,
        resume=os.environ.get("CL_RESUME") == "1",
        # SESSION_TAG (e.g. "_run03") keeps repeated runs of one test from overwriting each other's record (run_flaky).
        test_case=journal_key + os.environ.get("SESSION_TAG", ""),
        title=spec.get("title", ""),
        order=int(os.environ.get("SESSION_ORDER", "0")),
        journal_key=journal_key,
        sha=spec_sha(STEPS_FILE),
        journal_tmp=JOURNALS_DIR / ".tmp" / f"{journal_key}.jsonl",
        step_log=SESSION_DIR / ".steps" / f"{journal_key}.jsonl",
        assert_log=SESSION_DIR / ".asserts" / f"{journal_key}.jsonl")


def prepare_logs(run):
    """Leave the run's files as the model must find them: gone for a fresh attempt, cut back to the last passed step
    for a resume.

    A resume continues the previous attempt's recording, so an escalation can promote a complete route
    (launch + login + passed steps) rather than a suffix replay could never reproduce."""
    journal_tmp, step_log = run.journal_tmp, run.step_log
    for path in (journal_tmp, step_log, run.assert_log):
        path.parent.mkdir(parents=True, exist_ok=True)
    if not run.resume:
        for path in (journal_tmp, unsure_touch_marker(journal_tmp), step_log, run.assert_log,
                     mint_fault_marker(step_log), captures_file(step_log, run.journal_key),
                     captures_file(step_log, run.journal_key, phone2=True)):
            path.unlink(missing_ok=True)
        return
    run.inherited_faults = len(_lines(mint_fault_marker(step_log)))
    _truncate_journal_to_last_pass(journal_tmp, step_log)
    # Where the model took over, so the record tells an executed step from an inherited one.
    if journal_tmp.exists():
        run.inherited = sum(1 for line in journal_tmp.read_text().splitlines() if '"tool"' in line)


def prepare_devices(spec, phone2, resume):
    """Bring the device servers up and give every phone a fresh, signed-out app."""
    # run_suite rebuilds once up front and sets CL_NATIVE_REBUILD=0 for its per-test children.
    rebuild = os.environ.get("CL_NATIVE_REBUILD", "1") != "0" and not resume
    if not ensure_native_server(rebuild=rebuild):
        print("!! aborting: the device server is unavailable.")
        sys.exit(2)
    if phone2:
        with device_env(phone2):
            if not ensure_native_server(rebuild=False):
                print("!! aborting: phone 2's device server is unavailable.")
                sys.exit(2)
    if resume:
        return
    # A spec that opens with a flow is reset by the flow; phone 2 is always reset here, or its first `launch`
    # opens whatever the last run left.
    if not (spec.get("steps") or [{}])[0].get("flow"):
        native_clean_install()
    if phone2:
        with device_env(phone2):
            native_clean_install()


def start_session():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    # SESSION_NEW=1 (a standalone run) starts a fresh session report; run_suite sets 0 to accumulate.
    if os.environ.get("SESSION_NEW", "1") == "1":
        for f in SESSION_DIR.glob("*"):
            if f.is_file():
                f.unlink()


def worker_command(prompt, runtime_mcp, phone2):
    return [
        "claude", "-p", prompt,
        "--mcp-config", str(runtime_mcp), "--strict-mcp-config",
        "--dangerously-skip-permissions",
        # Only the device tools: harness tools distract a device-driving agent.
        "--allowedTools", "mcp__cl-device", *(["mcp__cl-device-2"] if phone2 else []),
        # --allowedTools does not remove other tools. A worker with Bash can run host teardown scripts and kill the
        # session that started it; host cleanup is the orchestrator's job.
        "--disallowedTools", "Bash",
        "--model", os.environ.get("CL_AI_MODEL", CHEAP[0]),
        "--output-format", "json",
    ]


def run_worker(run, cmd, timeout):
    """Run the mint worker; returns (result, record, seconds)."""
    phone2 = run.phone2
    t0 = time.monotonic()
    try:
        with ExitStack() as keepalive:
            if phone2:
                # The agent works one phone at a time; poll both so the idle one's server does not close its app.
                keepalive.enter_context(Heartbeat(url=native_url()))
                keepalive.enter_context(Heartbeat(url=phone2["CL_SERVER_URL"]))
            proc = run_claude(cmd, str(REPO), timeout, heartbeat=not phone2)
    except subprocess.TimeoutExpired as te:
        return timed_out(run, te, time.monotonic() - t0, timeout)
    seconds = time.monotonic() - t0
    result = {"seconds": round(seconds, 1), "returncode": proc.returncode,
              "stdout": proc.stdout, "stderr": proc.stderr[-6000:]}
    fin = finalize(proc.stdout, run.test_case)   # failure screenshot first, then the app is killed
    result["finalize"] = fin
    if fin.get("app_kill_error"):
        print(f"    !! app not terminated after the run ({str(fin['app_kill_error'])[:160]}); it may "
              f"still be running on the phone")
    if phone2:
        with device_env(phone2):
            result["finalize_phone2"] = kill_app("test finished")
    rec = build_record(run, proc, seconds, fin)
    limited = _usage_limit_line(proc)
    if limited:
        rec["overall"] = "inconclusive"
        rec["usage_limited"] = limited
        print(f"!! {run.test_case}: inconclusive, Claude usage limit ({limited}); re-run it after the reset")
    return result, rec, seconds


def timed_out(run, te, seconds, timeout):
    print(f"\n!! overall timeout after {seconds:.0f}s, killing the run and capturing diagnostics")
    diag = diagnostics_and_kill(f"overall timeout after {timeout}s without completing")
    if run.phone2:
        with device_env(run.phone2):
            kill_app("overall timeout")
    stdout = te.stdout.decode() if isinstance(te.stdout, bytes) else (te.stdout or "")
    stderr = te.stderr.decode() if isinstance(te.stderr, bytes) else (te.stderr or "")
    result = {"seconds": round(seconds, 1), "returncode": "TIMEOUT", "overall": "fail",
              "timeout": True, "diagnostics": diag, "stdout": stdout, "stderr": stderr[-6000:]}
    png = None
    shot = (diag or {}).get("screenshot")
    if shot and Path(shot).exists():
        png = f"{run.test_case}_failure.png"
        try:
            (SESSION_DIR / png).write_bytes(Path(shot).read_bytes())
        except OSError as e:
            print(f"    (failure screenshot not copied: {e})")
            png = None
    rec = {"test_case": run.test_case, "title": run.title, "overall": "fail", "is_error": True,
           "error": f"overall timeout after {timeout}s", "seconds": round(seconds, 1),
           "order": run.order, "steps": [], "failure_png": png}
    return result, rec, seconds


def count_literals(path):
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text().splitlines() if line.strip() and _COUNT_LIT_IN_JOURNAL.search(line))


def check_verification(rec, spec, journal_key, journal_tmp, assert_log):
    """Apply the `expect` results and compare with what the cached journal checks.

    Returns (same_spec, missing_checks). The baseline is the cached journal's check count; a journal from an older
    spec version is a weaker baseline (half its checks, minus those moved into flows)."""
    cached = journal_path(journal_key, STEPS_FILE)
    cached_checks = journal_expect_count(cached)
    same_spec = _journal_matches_spec(cached, spec_sha(STEPS_FILE))
    baseline = cached_checks if same_spec else cached_checks // 2
    if not same_spec:
        moved = sum(journal_expect_count(journal_path(s["flow"], flow_spec_path(s["flow"])))
                    for s in spec["steps"] if s.get("flow"))
        baseline = max(0, baseline - moved)
    apply_assertions(rec, assert_log, baseline_expects=baseline)
    if not same_spec and not rec.get("under_verified"):
        checked = {a.get("step") for a in rec.get("assertions") or [] if a.get("ok")}
        unchecked = [s.get("n") for s in rec.get("steps") or []
                     if str(s.get("verdict", "")).lower() == "pass" and s.get("n") not in checked]
        # Up to two steps may be honestly unprovable; the agent says so when it re-reports them.
        if len(unchecked) > 2:
            rec["under_verified"] = f"step(s) {', '.join(map(str, unchecked))} passed with no check"
    # Same spec: compare check sets, which name the check that went missing (a count cannot).
    missing = set()
    if same_spec and journal_tmp.exists():
        missing = uncovered_checks(journal_rows(cached), journal_rows(journal_tmp))
    if rec.get("under_verified") and same_spec and journal_tmp.exists() and not missing:
        # for the same spec the check sets decide, and they refuse nothing: only a repeated check was dropped
        print(f"     {rec['under_verified']}: the route makes every distinct check the cached journal makes, so the "
              f"count is no reason to refuse it")
    elif rec.get("under_verified"):
        # The gate counts checks but cannot judge them, so show both routes. The refused one goes in through a
        # re-mint or the referee only: a hand copy skips the secret scan, the lock and the parked candidate's clean-up.
        stale = "  [stale, cannot replay]" if not same_spec else ""
        print("\n".join([
            f"!! under-verified: only {rec['under_verified']} for this test.",
            "   part of the flow was not checked, so this run will not update the replay cache.",
            f"   refused route: {journal_expect_count(journal_tmp)} checks, {count_literals(journal_tmp)} count "
            f"literal(s)  ->  {rel_to_repo(journal_tmp)}",
            f"   cached route : {cached_checks} checks, {count_literals(cached)} count literal(s){stale}",
            "   read both before trusting the count. If the refused route is the better one, re-mint; never copy"
            " it over the journal by hand.",
            f"   if the flow changed on purpose: python3 qa.py execute-remint {journal_key}",
            "   if it did not: the app likely regressed where the missing check would have run."]))
    return same_spec, missing


def apply_crash_guard(rec, result, started, phone2):
    """A crash during a run whose every step and at least one machine check passed happened outside the verified
    flow (install, teardown): keep the pass and flag it. Otherwise the crash fails the test."""
    crashes = pull_app_crashes(started)
    if phone2:
        with device_env(phone2):
            crashes += pull_app_crashes(started)
    if not crashes:
        return
    crash = crashes[-1]
    rec["app_crash"] = crash
    result["app_crash"] = crash
    verified = any(a.get("ok") is True and not a.get("indeterminate") for a in rec.get("assertions", []))
    print(f"\n   app crash detected: {crash.get('type')} / {crash.get('signal')}   ({Path(crash['file']).name})")
    for frame in crash.get("frames", []):
        print("     " + frame)
    if rec.get("overall") == "pass" and verified:
        rec["crash_out_of_flow"] = True
        print("!! the crash was outside the verified flow (all steps and a machine check passed); recording a pass "
              "with crash_out_of_flow. Report the crash to the app developers.")
    else:
        rec["overall"] = "fail"
        rec["is_error"] = True
        rec["error"] = f"app crashed: {crash.get('type')}/{crash.get('signal')}"
        print("!! the run was not verified complete; marking it failed (no retry).")


def all_steps_and_checks_passed(rec, spec, need_a_check):
    """Every spec step reported pass and every determinate check passed (at least one, when need_a_check)."""
    total = len(spec.get("steps", []))
    reported = rec.get("steps", []) or []
    determinate = [a for a in rec.get("assertions", []) if not a.get("indeterminate")]
    if need_a_check and not determinate:
        return False
    return (total > 0 and len(reported) >= total and all(s.get("verdict") == "pass" for s in reported)
            and all(a.get("ok") for a in determinate))


def reconcile_verdict(rec, result, spec):
    """Turn a timeout or a lost final verdict into a pass when the steps and checks prove the run completed."""
    if rec.get("app_crash"):
        return
    timed_out_run = result.get("returncode") == "TIMEOUT"
    if timed_out_run and rec.get("overall") == "fail" and all_steps_and_checks_passed(rec, spec, need_a_check=True):
        # finished, then kept looping
        rec["overall"] = "pass"
        rec["is_error"] = False
        rec["timed_out_after_complete"] = True
        print("!! timed out after the run was verified complete (all steps and checks passed); recording a pass "
              "(timed_out_after_complete).")
    elif (not timed_out_run and rec.get("overall") == "inconclusive" and not rec.get("is_error")
            and all_steps_and_checks_passed(rec, spec, need_a_check=False)):
        # a clean run whose final JSON was lost
        rec["overall"] = "pass"
        rec["reconciled_from_steps"] = True
        print("!! the final verdict was inconclusive but every spec step and check passed; reconciling to a pass.")


def record_write_faults(rec, journal_tmp, step_log, inherited_faults):
    """Put the unsure and fault lines in the record for the report, and make a pass inconclusive when a failed check
    could not be logged: the verdict is built from the check log."""
    unsure = _lines(unsure_touch_marker(journal_tmp))
    faults = _lines(mint_fault_marker(step_log))
    if any(f.startswith(LOST_STEP_VERDICT) for f in faults[:inherited_faults]):
        # the resume cut the inherited recording back to the last step the step log calls passed
        unsure.append("a step verdict was lost before this resume: the inherited recording may be cut short")
    if unsure:
        rec["unsure_touches"] = unsure
    if faults:
        rec["mint_faults"] = faults
        print(f"!! {len(faults)} bookkeeping write(s) failed during this run:\n       " + "\n       ".join(faults)[:600])
    # the unsure lines too: when the session directory itself is gone, the fault file is lost with the check log
    if rec.get("overall") == "pass" and any(line.startswith(LOST_FAILED_CHECK) for line in faults + unsure):
        rec["overall"] = "inconclusive"
        print("!! a FAILED check could not be logged — the verdict is inconclusive, not pass")


def _why_a_pass_is_not_cached(run, rec):
    """'' when a passing run's recording may become the journal, else why not. Printed: a pass that silently keeps
    the old journal looks promoted to whoever reads the run log."""
    if rec.get("app_crash"):
        return "the app crashed during the run (outside the verified flow); a crashed run is never cached"
    if rec.get("timed_out_after_complete"):
        return "the run timed out after finishing; a timed-out run is never cached"
    if rec.get("reconciled_from_steps"):
        return "the final verdict was lost and the pass was rebuilt from the step verdicts"
    if not run.journal_tmp.exists():
        return "the run wrote no recording"
    err = route_self_containment_error(run.journal_tmp, run.spec)
    return f"the route cannot replay on its own: {err}" if err else ""


def _better_than_cached(dest, journal_tmp, sha):
    """(promote, why): whether the new recording may replace the journal at `dest` — when there is none, when it
    is of another version of the spec, or when the new route is leaner."""
    if not dest.exists():
        return True, "new journal (none cached)"
    old_sha, old_n, old_c = _journal_stats(dest)
    if old_sha != sha:
        return True, f"existing journal stale (spec_sha {old_sha} != {sha})"
    _, new_n, new_c = _journal_stats(journal_tmp)
    if (new_n, new_c) < (old_n, old_c):
        return True, f"leaner ({new_n} steps/{new_c} coords < cached {old_n}/{old_c})"
    return False, f"cached journal as good or better ({old_n} steps/{old_c} coords <= {new_n}/{new_c})"


def _cached_but_for_its_checks(run, rec):
    """Whether this run's recording would become the journal if no check gate stood in the way."""
    cached = journal_path(run.journal_key, STEPS_FILE)
    return (rec.get("overall") == "pass" and not _why_a_pass_is_not_cached(run, rec)
            and journal_is_clean(run.journal_tmp) and _better_than_cached(cached, run.journal_tmp, run.sha)[0])


def _checks_refuse_the_route(run, rec, same_spec, missing):
    """Whether the check gate keeps this run's route out of the cache: against the cached journal of the same spec
    it drops a check that journal makes (also when it makes another in its place); against a journal of an edited
    spec, or none, it is flagged under-verified. CL_REFEREE=on lets the referee's verdict lift the gate."""
    if not (missing if same_spec else rec.get("under_verified")):
        return False
    # The referee is a paid model call whose only power is to lift this gate, so it is asked only when lifting it
    # would cache the route.
    if _cached_but_for_its_checks(run, rec):
        referee_verdict(run.journal_key, run.spec, run.journal_tmp, journal_path(run.journal_key, STEPS_FILE),
                        run.assert_log)
    return not _referee_overrides.get(run.journal_key)


def promote_journal(run, rec, same_spec, missing):
    """Promote the draft journal only for a clean pass of a self-contained, secret-free route that checks at least
    what the cached journal checks, and only when it is new, replaces a stale journal, or is leaner. A pass that
    is not promoted says why."""
    unsure = rec.get("unsure_touches") or []
    if unsure and rec.get("overall") == "pass":
        # a touch may have landed unjournaled, or an action or check went unrecorded: every replay would diverge
        print("     journal not promoted: the recording may not match what the run did; re-mint:\n       "
              + "\n       ".join(unsure)[:400])
        return
    if _checks_refuse_the_route(run, rec, same_spec, missing):
        # A leaner route must not win by checking less. CL_REFEREE=on can overturn this gate only.
        if same_spec:
            print(f"     journal not promoted: the new route drops {len(missing)} check(s) the cached journal "
                  f"performs; keeping the cached route:\n       " + "\n       ".join(sorted(missing))[:600])
        else:
            print(f"     journal not promoted: under-verified ({rec['under_verified']}); keeping the cached route")
        return
    if rec.get("overall") != "pass":
        return
    refused = _why_a_pass_is_not_cached(run, rec)
    if refused:
        print(f"     journal not promoted: {refused}")
    elif not journal_is_clean(run.journal_tmp):
        print("!! journal not promoted: a secret slipped past redaction; fix before sharing")
    else:
        _promote_unless_cached_is_better(run)


def _promote_unless_cached_is_better(run):
    dest = journal_path(run.journal_key, STEPS_FILE)
    dest.parent.mkdir(parents=True, exist_ok=True)
    promote, why = _better_than_cached(dest, run.journal_tmp, run.sha)
    if not promote:
        print(f"     journal kept (not re-promoted): {why}")
        return
    try:
        with parked_files_locked(dest):   # never in the middle of a replay judging the parked candidate
            put_journal(run.journal_tmp, dest)
            forget_parked_heal(dest)      # a fresh mint supersedes the candidate, its count and the re-mint flag
    except OSError as e:
        print("journal promote failed:", e)
        return
    print(f"     journal promoted -> {rel_to_repo(dest)} ({why})")


def write_record(run, rec, result, started, seconds):
    rec["device"] = os.environ.get("CL_DEVICE_LABEL") or os.environ.get("CL_UDID") or "(default)"
    if run.phone2:
        rec["device"] += f" + {run.phone2['CL_DEVICE_LABEL']}"
    # Wall-clock anchors: the report shows a parallel run's real elapsed time, not the sum of tests.
    rec["started"] = round(started, 3)
    rec["finished"] = round(started + seconds, 3)
    OUT.write_text(json.dumps(result, indent=2))
    (SESSION_DIR / f"{run.test_case}.json").write_text(json.dumps(rec, indent=2))
    # run_suite sets CL_SKIP_REPORT=1 and writes the shared report once at the end.
    if os.environ.get("CL_SKIP_REPORT") != "1":
        try:
            subprocess.run(["python3", "base/report_ai.py"], cwd=str(REPO), timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            print("report generation failed:", e)
    print(f"\n==== {run.test_case}: {rec.get('overall')} in {result['seconds']}s -> session record written")
    # A step passes when any of its checks passes, so a failed sibling check is otherwise invisible.
    for m in rec.get("masked_assert_failures") or []:
        print(f"     !! check failed but the step still passed (another check carried it): {m}")
    if os.environ.get("CL_SKIP_REPORT") != "1":   # else run_suite writes it at the end
        print("     report -> output/results/emailable-report.html")
    print((result.get("stdout") or "")[-1500:])


def main():
    spec = json.loads(STEPS_FILE.read_text())
    phone2 = check_spec(spec)
    run = describe_run(spec, phone2)
    prepare_logs(run)
    # Fix a register-mode address before the MCP config is written: the mint's run_flow needs the same one.
    resolve_account(spec)
    runtime_mcp = write_runtime_mcp(run)
    prepare_devices(spec, phone2, run.resume)
    cmd = worker_command(build_prompt(resume=run.resume), runtime_mcp, phone2)
    start_session()
    timeout = int(spec.get("timeout_s") or OVERALL_TIMEOUT)
    print(f"launching headless Claude Code + cl-device MCP (timeout {timeout}s) ...")
    started = time.time()   # wall-clock anchor for the app-crash scan
    result, rec, seconds = run_worker(run, cmd, timeout)
    # A run killed before its final JSON still has the per-step verdicts it reported as it went.
    if not rec.get("steps"):
        rec["steps"] = read_step_log(run.step_log)
    same_spec, missing = check_verification(rec, spec, run.journal_key, run.journal_tmp, run.assert_log)
    apply_crash_guard(rec, result, started, phone2)
    reconcile_verdict(rec, result, spec)
    record_write_faults(rec, run.journal_tmp, run.step_log, run.inherited_faults)
    promote_journal(run, rec, same_spec, missing)
    write_record(run, rec, result, started, seconds)


if __name__ == "__main__":
    main()
