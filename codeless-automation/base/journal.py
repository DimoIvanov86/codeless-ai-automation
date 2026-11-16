"""Journal writing, credential redaction and the secret scan, shared by both MCP backends and the runner.

Reads only the environment (set on the MCP process by device_ops.write_runtime_mcp) and the app profile, so it is
cheap to import anywhere. Credentials are redacted when a row is written; journal_is_clean() is the check before a
journal is promoted.
"""
import contextlib
import fcntl
import json
import os
import re
import shutil
import sys
from pathlib import Path

from ai_config import PLATFORM, app_profile, all_account_credentials, spec_var_value

JOURNAL = os.environ.get("CL_JOURNAL", "")
CL_TEST_CASE = os.environ.get("CL_TEST_CASE", "")
CL_SPEC_SHA = os.environ.get("CL_SPEC_SHA", "")
CL_STEP_LOG = os.environ.get("CL_STEP_LOG", "")      # per-step verdicts, kept even if the run is killed
CL_ASSERT_LOG = os.environ.get("CL_ASSERT_LOG", "")  # `expect` results, which decide the verdict
DEVICE_INDEX = os.environ.get("CL_DEVICE_INDEX", "")  # "2" in phone 2's MCP of a two-phone test

# Journaled actions that verify something; a tap is not a check, ensure_selected is (it asserts a state).
CHECK_TOOLS = ("expect", "expect_delta", "ensure_selected")

_REDACT_MAP = None
_SPEC_VARS = None
_UNCHECKED_PASS_WARNED = set()


def _registration():
    return app_profile().get("registration") or {}


def registration_password():
    return os.environ.get(_registration().get("password_env", ""), "")


def _register_email_re():
    """Matches any address gen_reg_email can produce."""
    template = _registration().get("email_template", "qa+{stamp}@example.com")
    return re.compile(re.escape(template).replace(re.escape("{stamp}"), r"\d+"))


def register_handle(email):
    """A run-unique username derived from the run's sign-up address (a fixed one is taken after the first run)."""
    prefix = _registration().get("handle_prefix", "qa_")
    width = max(1, int(_registration().get("handle_max", 16)) - len(prefix))
    n = int(re.sub(r"\D", "", email) or 0)
    out = ""
    while n and len(out) < width:
        n, d = divmod(n, 36)
        out = "0123456789abcdefghijklmnopqrstuvwxyz"[d] + out
    return prefix + out.rjust(width, "0")


def _spec():
    try:
        return json.loads(Path(os.environ["CL_SPEC_FILE"]).read_text())
    except (KeyError, OSError, ValueError):
        return None


def _account_name(second=False):
    """The app.json account the spec under test logs in with (phone 2's with second=True), or None."""
    spec = _spec()
    if spec is None:
        return None
    acct = (spec.get("second_device") or {}).get("account") if second else spec.get("account")
    if not acct and not second:
        return app_profile().get("default_account")
    return (acct or {}).get("name")


def spec_var_placeholders():
    """value -> '{{NAME}}' for the spec's `vars`, so a configured value is journaled by name, not by value."""
    global _SPEC_VARS
    if _SPEC_VARS is None:
        _SPEC_VARS = {}
        for name, src in ((_spec() or {}).get("vars") or {}).items():
            value = spec_var_value(src)
            if len(value) >= 3:
                _SPEC_VARS[value] = "{{" + name + "}}"
    return _SPEC_VARS


def _account_placeholder(name, part):
    return "{{ACCOUNT_" + re.sub(r"\W", "_", name).upper() + "_" + part + "}}"


def _redactions():
    """value -> placeholder for every credential this run can type.

    Every account gets its own tokens, so a test that signs in as a second account replays as that account. The
    spec's own account is {{ACCOUNT_EMAIL}}/{{ACCOUNT_PASS}} and phone 2's {{ACCOUNT2_*}}, which replay resolves
    from the spec, so a spec can switch accounts without a re-mint."""
    global _REDACT_MAP
    if _REDACT_MAP is not None:
        return _REDACT_MAP
    _REDACT_MAP = {}
    creds = all_account_credentials()
    for name, (email, pw) in creds.items():
        if email:
            _REDACT_MAP[email] = _account_placeholder(name, "EMAIL")
        if pw:
            _REDACT_MAP[pw] = _account_placeholder(name, "PASS")
    # Phone 2 first, so the main account wins a value both share.
    for second, (email_token, pass_token) in ((True, ("{{ACCOUNT2_EMAIL}}", "{{ACCOUNT2_PASS}}")),
                                              (False, ("{{ACCOUNT_EMAIL}}", "{{ACCOUNT_PASS}}"))):
        email, pw = creds.get(_account_name(second) or "", ("", ""))
        if email:
            _REDACT_MAP[email] = email_token
        if pw:
            _REDACT_MAP[pw] = pass_token
    reg_pw = registration_password()
    if reg_pw and reg_pw not in _REDACT_MAP:
        _REDACT_MAP[reg_pw] = "{{ACCOUNT_PASS}}"
    return _REDACT_MAP


def credential_subs():
    """placeholder -> live value: the replay side of _redactions()."""
    return {placeholder: value for value, placeholder in _redactions().items()}


def sub_text(text, subs):
    """`text` with every placeholder in `subs` replaced by its value; anything but a string is returned as is."""
    if not isinstance(text, str):
        return text
    for placeholder, value in subs.items():
        text = text.replace(placeholder, value)
    return text


def _redact_text(text, spec_vars=True):
    if not isinstance(text, str) or not text:
        return text
    if text in _redactions():
        return _redactions()[text]
    if spec_vars and text in spec_var_placeholders():
        return spec_var_placeholders()[text]
    if _register_email_re().fullmatch(text):
        return "{{REGISTER_EMAIL}}"
    reg = os.environ.get("CL_REGISTER_EMAIL", "")
    if reg and text == register_handle(reg):
        return "{{REGISTER_HANDLE}}"
    return text


def _redact_args(tool, args):
    # A credential can show up in any string arg, not only typed text: a field found by its value, a row tapped
    # or checked by the text it shows.
    a = dict(args or {})
    for k in ("text", "query", "anchor", "withLabel", "label", "value"):
        if isinstance(a.get(k), str):
            a[k] = _redact_text(a[k])
    if tool == "set_picker" and "values" in a and _is_personal_picker(a["values"]):
        a["values"] = "{{BIRTHDAY}}"
    return a


def _is_personal_picker(values):
    """A date of birth (a wheel holding a year) or any picker when the spec sets "personal_picker": true."""
    if (_spec() or {}).get("personal_picker"):
        return True
    return any(re.fullmatch(r"(19|20)\d\d", str(v).strip()) for v in values or [])


def _journaled_action_count():
    # Counted from the file, not this process: a resume continues the earlier recording and phone 2's MCP appends
    # to the same file, and the step log's `seq` must index the file.
    if not JOURNAL or not os.path.exists(JOURNAL):
        return 0
    try:
        with open(JOURNAL) as f:
            return sum(1 for line in f if '"tool"' in line)
    except OSError:
        return 0


def record_action(tool, args, fp=None):
    """Append one action to the journal. Phone 2's rows carry `"device": 2`."""
    if not JOURNAL:
        return
    try:
        with open(JOURNAL, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)   # two MCP processes write one file in a two-phone test
            f.seek(0)
            lines = f.read().splitlines()
            if not any(line.strip() for line in lines):
                # The header holds the test's identity only; device, build or time would churn a tracked file.
                f.write(json.dumps({"v": 2, "test_case": CL_TEST_CASE, "spec_sha": CL_SPEC_SHA,
                                    "platform": PLATFORM}) + "\n")
            seq = sum(1 for line in lines if '"tool"' in line) + 1
            row = {"seq": seq, "tool": tool, "args": _redact_args(tool, args)}
            if DEVICE_INDEX:
                row["device"] = int(DEVICE_INDEX)
            if fp:
                # What the control looked like at mint; replay falls back to its label when the id is gone. Spec
                # vars stay unredacted here because replay never fills placeholders in a fingerprint.
                row["fp"] = {k: (_redact_text(v, spec_vars=False) if isinstance(v, str) else v)
                             for k, v in fp.items() if v is not None}
            f.write(json.dumps(row) + "\n")
    except (OSError, TypeError, ValueError) as e:   # the action ran, but replay will never repeat it
        note_mint_fault(f"action not journaled: {tool} — {type(e).__name__}: {e}")
        mark_unsure_touch(f"action not journaled: {tool}")


def unsure_touch_marker(journal_path):
    """The file beside a draft journal that lists why its recording may not match what the run did: touches that got
    no answer or were refused, an action or check result that went unrecorded, and an iOS server restart."""
    return Path(f"{journal_path}.unsure")


def mark_unsure_touch(what):
    """Record that the recording may not match what the run did: a touch that may have landed without being
    journaled (its answer was lost, the server timed out without saying whether it touched, or the Android server
    refused the click), or an action or check result whose write failed. Such a recording is never promoted and such
    a rescue never heals a journal. Both platforms."""
    if not JOURNAL:
        return
    try:
        with open(unsure_touch_marker(JOURNAL), "a") as f:
            f.write(" ".join(what.splitlines()) + "\n")   # one line each: run_ai counts and matches them by line
    except OSError as e:
        print(f"[journal] could not mark an unsure touch: {e}", file=sys.stderr)


def mint_fault_marker(step_log):
    """The file beside a run's step log that lists the bookkeeping writes that failed; run_ai copies it into the
    test's record, so the report shows them."""
    return Path(f"{step_log}.faults")


def note_mint_fault(what):
    """Report a failed bookkeeping write without stopping the run. Nobody reads an MCP backend's stderr, so the fault
    also goes to the file the report reads."""
    print(f"[journal] {what}", file=sys.stderr)
    if not CL_STEP_LOG:
        return
    try:
        with open(mint_fault_marker(CL_STEP_LOG), "a") as f:
            f.write(" ".join(what.splitlines()) + "\n")
    except OSError as e:
        print(f"[journal] could not record that fault either: {e}", file=sys.stderr)


def restart_fault(result):
    """The fault line for a failed `*_up.sh up`: its own `!!` or TIMEOUT line, else its last line. stdout is read
    last, so a timeout's stdout line wins over the server log's tail and the warnings on stderr."""
    lines = [line.strip() for line in f"{result.stderr or ''}\n{result.stdout or ''}".splitlines() if line.strip()]
    named = [line for line in lines if line.startswith("!!") or "TIMEOUT" in line]
    return f"the server could not be brought back: {(named or lines or [f'exit {result.returncode}'])[-1]}"


# A healed route waits beside its journal, in a git-ignored folder, until a clean replay proves it. Judging a
# candidate, parking one, and a mint or re-mint replacing the journal hold parked_files_locked; the replay's discards
# when it loads a journal, and its clearing of the re-mint flag, do not.
CANDIDATES_DIR = ".candidates"
REMINT_SUFFIX = ".remint_needed"
KEPT_SUFFIX = ".kept"
# Proving runs in a row that may end on a transient divergence; the last of them rejects the candidate. A shared
# flow's candidate gets one proving run per test that calls the flow, so one session can use them up.
MAX_KEPT_RUNS = 3


def candidate_path(live):
    """Where the healed route of the journal `live` is parked."""
    return live.parent / CANDIDATES_DIR / live.name


def remint_marker(live):
    """The flag a rejected candidate leaves: the test needs a fresh mint and gets no further heal."""
    return live.parent / CANDIDATES_DIR / f"{live.stem}{REMINT_SUFFIX}"


def kept_marker(live):
    """Counts the proving runs in a row that kept the candidate after a transient divergence."""
    return live.parent / CANDIDATES_DIR / f"{live.stem}{KEPT_SUFFIX}"


def forget_parked_heal(live):
    """A fresh mint supersedes the parked candidate, its count of kept runs and the re-mint flag. Call it with
    parked_files_locked held, together with the write or removal of `live`."""
    for stale in (candidate_path(live), remint_marker(live), kept_marker(live)):
        stale.unlink(missing_ok=True)


@contextlib.contextmanager
def parked_files_locked(live):
    """One process at a time over `live` and the files parked beside it. Two phones prove the candidate of a shared
    flow in the same minute; unguarded, the second promotion finds the file gone, and a promotion can land on a
    journal minted a moment before."""
    folder = candidate_path(live).parent
    folder.mkdir(parents=True, exist_ok=True)
    held = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield
    finally:
        os.close(held)   # closing frees the lock


def put_journal(source, live):
    """Make `live` a copy of `source` in one rename; call it with parked_files_locked held. A replay on another
    phone reads the journal without that lock and must never see half of it."""
    incoming = candidate_path(live).with_suffix(".incoming")   # the parked folder: git-ignored, same disk
    shutil.copyfile(source, incoming)
    incoming.replace(live)


def captures_file(step_log, test_case, phone2=False):
    """Where a test's captured values are mirrored, one file per phone, so a restarted or resumed process keeps
    them."""
    return Path(step_log).with_name(f"captures_{test_case}{'_phone2' if phone2 else ''}.json")


# Routes that touch the app, on both platforms. When the answer to one is lost or unclear it may have landed, so it
# is never sent again. /scrollTo and /permission are left out: both look before they act, so a second call after a
# lost answer finds the target already in view or the alert already gone.
NOT_RESENT = ("/tap", "/scroll", "/drag", "/revealAndTap", "/tapAnchored", "/setPicker", "/back")
LOST_TOUCH_NOTE = "no answer from the device; the touch may or may not have been sent"
UNCLEAR_TOUCH_NOTE = "the server timed out before the action itself started"


def is_touch(path, obj):
    """A route in NOT_RESENT, or typing into the focused field (it appends, so a second try would type twice)."""
    return path in NOT_RESENT or (path == "/type" and bool((obj or {}).get("focused")))


def touch_outcome(path, obj, r):
    """Read a failed touch answer. `done` means the route's own action started; `tapped` means some touch happened,
    possibly only a preparatory one (a reveal tap, closing the keyboard, an earlier picker wheel, part of the text).

    - timeout with done: the action was made, so it counts as ok
    - tapped false: nothing was touched, a plain failure that may be retried
    - a timeout without done, or any other error after a touch: the screen may have changed, so CLICK_FAILED
      (the original error is kept in `cause`)
    A crash counts as the error "exception". Answers without these fields (other errors, Android) are returned
    unchanged."""
    # A crash (the server caught an exception) carries no `error`, but it is a failure after a possible touch too.
    error = r.get("error") or ("exception" if r.get("crashed") else "")
    if not is_touch(path, obj) or r.get("ok") is True or not error:
        return r
    if error == "timeout" and r.get("done") is True:
        return {**r, "ok": True, "error": ""}
    if r.get("tapped") is False:
        return r
    if error == "timeout":
        return {**r, "ok": False, "error": "CLICK_FAILED", "cause": error, "note": UNCLEAR_TOUCH_NOTE}
    if r.get("tapped") is True or r.get("done") is True:
        return {**r, "ok": False, "error": "CLICK_FAILED", "cause": error,
                "note": f"{error} after a preparatory touch; the screen may have changed"}
    return r


def lost_touch(path, detail):
    """The CLICK_FAILED answer for a touch whose reply never arrived."""
    return {"ok": False, "error": "CLICK_FAILED", "note": f"{LOST_TOUCH_NOTE} ({str(detail)[:120]})"}


def mint_touch_answer(path, obj, r):
    """touch_outcome for a mint tool, marking the recording unsure when the touch may have landed."""
    r = touch_outcome(path, obj, r)
    if r.get("error") == "CLICK_FAILED":      # only a touch is ever answered CLICK_FAILED
        mark_unsure_touch(f"{path}: {r.get('note', '')}")
    return r


def log_step(n, verdict, note=""):
    if not CL_STEP_LOG:
        return
    try:
        with open(CL_STEP_LOG, "a") as f:
            # `seq` lets a resume cut the recording back to the last passed step.
            f.write(json.dumps({"n": n, "verdict": str(verdict or "").lower(), "note": note,
                                "seq": _journaled_action_count()}) + "\n")
    except OSError as e:   # the agent's final steps JSON still carries the verdict
        note_mint_fault(f"{LOST_STEP_VERDICT} (step {n}) — {type(e).__name__}: {e}")


def log_assert(step, query, should_exist, ok, indeterminate=False):
    """Record an `expect` result. Indeterminate checks (the screen could not be read) never fail a step."""
    if not CL_ASSERT_LOG:
        return
    try:
        with open(CL_ASSERT_LOG, "a") as f:
            f.write(json.dumps({"step": step, "query": query, "should_exist": should_exist,
                                "ok": (None if indeterminate else bool(ok)),
                                "indeterminate": bool(indeterminate)}) + "\n")
    except OSError as e:   # never promote a run whose checks are incomplete
        if indeterminate:   # it judges nothing, so only the report hears of it
            note_mint_fault(f"indeterminate check result not logged (step {step}) — {type(e).__name__}: {e}")
            return
        # a failed check outside any step (step 0) is advisory in the verdict, so its loss must not decide it either
        lost = LOST_FAILED_CHECK if not ok and step else "check result not logged"
        note_mint_fault(f"{lost} (step {step}) — {type(e).__name__}: {e}")
        mark_unsure_touch(f"{lost} (step {step})")


# A lost FAILED check makes a passing verdict inconclusive (run_ai): the verdict is built from the check log.
LOST_FAILED_CHECK = "FAILED check result not logged"
# A lost step verdict keeps an escalation resume from promoting: the resume cuts the inherited recording back to the
# last step the step log calls passed, so it may have cut actions that ran.
LOST_STEP_VERDICT = "step verdict not logged"


def flows_already_run():
    """Flow steps the replayed prefix already ran before a resume handed over, counted in the inherited recording."""
    if os.environ.get("CL_RESUME") != "1":
        return 0
    try:
        rows = sum(1 for l in Path(os.environ.get("CL_JOURNAL", "")).read_text().splitlines() if '"tool": "flow"' in l)
    except OSError:
        rows = 0
    return max(rows, int(os.environ.get("CL_FLOWS_DONE", "0") or 0))


def refuse_unchecked_pass(step, verdict):
    """Refuse the first report_step(step, 'pass') for a step with no passing `expect`; a second report is accepted,
    so a step nothing on screen can prove never blocks the run."""
    if str(verdict).lower() != "pass" or step in _UNCHECKED_PASS_WARNED or not CL_ASSERT_LOG:
        return None
    if any(a.get("step") == step and a.get("ok") for a in read_assert_log(CL_ASSERT_LOG)):
        return None
    _UNCHECKED_PASS_WARNED.add(step)
    return (f"Not recorded: step {step} has no passing expect(step={step}). Assert its expected result with "
            f"expect(..., step={step}) first — replay checks only what you assert, so an unasserted step can go "
            f"wrong on a later run unnoticed. If nothing on screen can prove it, call report_step({step}, ...) "
            f"again and say why in `note`.")


def _json_lines(path):
    """The parsed lines of a JSONL file, skipping blank and truncated ones; [] when unreadable."""
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def read_step_log(path):
    """The per-step verdicts from report_step, the last one per step."""
    by_n = {}
    for o in _json_lines(path):
        by_n[o.get("n")] = {"n": o.get("n"), "verdict": o.get("verdict", "inconclusive"), "note": o.get("note", "")}
    return [by_n[k] for k in sorted(by_n, key=lambda x: (x is None, x))]


def read_assert_log(path):
    out = []
    for o in _json_lines(path):
        ok_raw = o.get("ok")
        out.append({"step": o.get("step", 0), "query": o.get("query", ""),
                    "should_exist": bool(o.get("should_exist", True)),
                    "ok": (None if ok_raw is None else bool(ok_raw)),
                    "indeterminate": bool(o.get("indeterminate"))})
    return out


def parse_count(text):
    """The first number in `text`, or None when it cannot be compared (a shortened '4.5K' has lost the digits a
    delta needs). Mint and replay both read counts through this."""
    s = str(text or "")
    if re.search(r"\d\s*[KMB]\b", s, re.I):
        return None
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", s)
    return float(m.group().replace(",", "")) if m else None


def _inside(e, el):
    """True when element e's centre lies within el's frame (/describe reports centres)."""
    try:
        return (abs(float(e.get("x") or 0) - float(el.get("x") or 0)) <= float(el.get("w") or 0) / 2 + 1
                and abs(float(e.get("y") or 0) - float(el.get("y") or 0)) <= float(el.get("h") or 0) / 2 + 1)
    except (TypeError, ValueError):
        return False


def count_from(el, elements=None):
    """The number a control shows: from its label, its value, or the smallest text element inside it.
    A count button is often labelled with a placeholder ('items') and carries the number elsewhere."""
    for src in (el.get("label"), el.get("value")):
        n = parse_count(src)
        if n is not None:
            return n
    try:
        if float(el.get("w") or 0) <= 0 or float(el.get("h") or 0) <= 0:
            return None
    except (TypeError, ValueError):
        return None
    best = None
    for e in elements or []:
        if not _inside(e, el):
            continue
        n = parse_count(e.get("label"))
        if n is None:
            n = parse_count(e.get("value"))
        area = float(e.get("w") or 0) * float(e.get("h") or 0)
        if n is not None and (best is None or area < best[1]):
            best = (n, area)
    return best[0] if best else None


def texts_of(el, elements=None):
    """Every text the control shows: its label and value, plus any text inside its frame. An "unchanged" check
    passes when the captured string is any of these, whichever source the capture read it from."""
    out = [str(el.get("label") or "").strip(), str(el.get("value") or "").strip()]
    for e in elements or []:
        if _inside(e, el):
            out.append(str(e.get("label") or "").strip())
            out.append(str(e.get("value") or "").strip())
    return [t for t in out if t]


def text_of(el, elements=None):
    """The control's count text: the first text with a digit, else any text."""
    candidates = texts_of(el, elements)
    for c in candidates:
        if re.search(r"\d", c):
            return c
    return candidates[0] if candidates else ""


def pick_element(query, elements, near=""):
    """The match to measure. In a list the same id repeats per row, so `near` (a title on the wanted row) picks the
    copy closest to it; when that row is not on screen, None, rather than measuring another row."""
    matches = [e for e in elements
               if query in str(e.get("id") or "") or query in str(e.get("label") or "")]
    if not matches:
        return None
    if not near:
        return matches[0]
    anchors = [e for e in elements if near.lower() in str(e.get("label") or "").lower()]
    if not anchors:
        return None
    ay = float(anchors[0].get("y") or 0)
    return min(matches, key=lambda e: abs(float(e.get("y") or 0) - ay))


def journal_check_set(rows):
    """The set of checks (CHECK_TOOLS) a list of journal rows performs, one key per check.
    Phone 2's checks are keyed apart: the same id can be checked on both phones."""
    keys = ("query", "should_exist", "selected", "value", "label", "target", "type", "container", "index", "baseline", "delta")
    return {json.dumps({"tool": a.get("tool"), **({"device": a["device"]} if a.get("device") else {}),
                        **{k: (a.get("args") or {}).get(k) for k in keys}}, sort_keys=True)
            for a in rows if a.get("tool") in CHECK_TOOLS}


def uncovered_checks(cached_rows, new_rows):
    """The cached journal's checks the new route does not cover. A presence check is covered by a new one on the same
    query that holds every condition it held and may add more; absence checks, expect_delta and ensure_selected need an exact match."""
    new = [json.loads(k) for k in journal_check_set(new_rows)]

    def covered(c):
        if c["tool"] != "expect" or c["should_exist"] is False:
            return any(n == c for n in new)
        return any(n["tool"] == "expect" and n["query"] == c["query"] and n["should_exist"] == c["should_exist"]
                   and all(n[k] == v for k, v in c.items() if v is not None) for n in new)
    return {k for k in journal_check_set(cached_rows) if not covered(json.loads(k))}


def journal_rows(path):
    """The action rows of a journal (header skipped)."""
    return [r for r in _json_lines(path) if r.get("tool")]


def journal_expect_count(path):
    """How many checks a journal performs: the baseline a new route for the same test must not fall below."""
    return sum(1 for r in _json_lines(path) if r.get("tool") in CHECK_TOOLS)


def journal_is_clean(path):
    """False when a journal still contains a credential or a generated sign-up address."""
    try:
        text = Path(path).read_text()
    except OSError:
        return True
    creds = {v for pair in all_account_credentials().values() for v in pair if v and len(v) >= 4}
    reg_pw = registration_password()
    if reg_pw and len(reg_pw) >= 4:
        creds.add(reg_pw)
    # Whole-token matches only: a short digit password would otherwise match inside ordinary test data.
    if any(re.search(r"(?<!\w)" + re.escape(c) + r"(?!\w)", text) for c in creds):
        return False
    return not _register_email_re().search(text)
