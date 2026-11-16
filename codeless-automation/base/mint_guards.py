"""State and checks both MCP backends share: captured {{VARS}}, the action counter, and the refusals that keep
run-varying data out of a journal."""
import json
import os
import re
import sys
from pathlib import Path

from journal import (captures_file, count_from, log_assert, note_mint_fault, parse_count, spec_var_placeholders,
                     text_of, texts_of)

captured = {}      # VAR -> value bound by `capture` in this run
captured_at = {}   # VAR -> {query, mutations} at bind time, so expect_delta can refuse a self-comparison
typed = []         # text this run typed: asserting it is not asserting live content
# The state each tapped control had before its tap, so `expect` can refuse a `selected` check on a control whose
# state never changes.
pre_state = {}
counters = {"mutations": 0, "scrolls": 0}
_spec_text = None

MUTATING_PATHS = ("/tap", "/type", "/scroll", "/drag", "/revealAndTap", "/tapAnchored", "/launch", "/terminate",
                  "/setPicker", "/back")
_COUNT_LITERAL = re.compile(r"^\s*\d[\d,]*(?:\.\d+)?\s*[KMB]?\s*[A-Za-z]*\s*$")
_COUNT_SHAPE = re.compile(r"\dK\b|\d\s+\w")


def note_request(path):
    """Count a request: actions that change the app, and blind scrolls in a row."""
    if path in MUTATING_PATHS:
        counters["mutations"] += 1
    counters["scrolls"] = counters["scrolls"] + 1 if path == "/scroll" else 0


def mutations():
    """Actions that changed the app so far, including the other phone's in a two-phone test."""
    mine = int(os.environ.get("CL_DEVICE_INDEX") or 1)
    other = 0
    try:
        with open(os.environ.get("CL_JOURNAL", "")) as f:
            for line in f:
                other += int(_is_other_phones_action(line, mine))
    except (OSError, ValueError):
        pass
    return counters["mutations"] + other


def _is_other_phones_action(line, mine):
    """True for a journal line recording an action of the other phone that can change the app."""
    row = json.loads(line) if '"tool"' in line else {}
    return bool(row) and row.get("device", 1) != mine and row["tool"] not in ("expect", "expect_delta", "capture", "wait")


def _captures_path():
    test_case = os.environ.get("CL_TEST_CASE", "")
    step_log = os.environ.get("CL_STEP_LOG", "")
    if not test_case or not step_log:
        return None
    return captures_file(step_log, test_case, os.environ.get("CL_DEVICE_INDEX") == "2")


def bind_capture(var, value, query):
    """Remember a captured value and mirror it to disk, so a restarted or resumed process keeps its baselines."""
    captured[var] = value
    captured_at[var] = {"query": query, "mutations": mutations()}
    p = _captures_path()
    if not p:
        return
    try:
        p.write_text(json.dumps({"captured": captured, "at": captured_at}))
    except OSError as e:   # a restarted process would lose the baseline
        note_mint_fault(f"captured values not saved — {type(e).__name__}: {e}")


def load_captures():
    p = _captures_path()
    if not p or not p.exists():
        return
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        print(f"[captures] could not read {p}: {e}", file=sys.stderr)
        return
    for k, v in (d.get("captured") or {}).items():
        captured.setdefault(k, v)
    for k, v in (d.get("at") or {}).items():
        captured_at.setdefault(k, v)
    if captured:
        print(f"[captures] restored {len(captured)} value(s) from a previous process: "
              f"{', '.join(sorted(captured))}", file=sys.stderr)


def subvars(obj):
    """Expand captured {{VAR}}s in every string field of an outgoing request; the journal keeps the placeholder."""
    if not captured or not isinstance(obj, dict):
        return obj
    return {k: (subvar_text(v) if isinstance(v, str) else v) for k, v in obj.items()}


def subvar_text(text):
    for var, val in captured.items():
        text = text.replace("{{" + var + "}}", val)
    return text


def pre_state_key(query, element_type="", container="", index=0, target=""):
    return (query, element_type or "", container or "", int(index or 0), target or "")


def toggle_state(el):
    """A control's on/off state. A switch or toggle can carry it in `value` ("1"/"0") and leave `selected` false;
    mint and replay both read it here."""
    value = str(el.get("value"))
    if el.get("elementType") in ("switch", "toggle") and value in ("0", "1"):
        return value == "1"
    return bool(el.get("selected"))


def blind_scroll_refusal():
    if counters["scrolls"] < 3:
        return None
    return ("Refused: three blind scrolls in a row. If you know what you are looking for, call "
            "scroll_to('<id or text>'): it stops when the target is on screen and records the intent, so it replays "
            "when the list has a different length. If you have lost your place, call get_screen.")


def _count_literal_refusal(field, text):
    if not _COUNT_LITERAL.match(str(text or "")):
        return None
    return (f"Refused: {field}={text!r} is a count read off this screen, not a locator; it will differ on a later "
            f"run. `capture` the control by id before the action, then `expect_delta(query='<control id>', "
            f"step=N, baseline='YOUR_VAR', delta=1|0|-1)` after it.")


def _captured_literal_refusal(field, text):
    """A literal this run already captured must be written as its variable. Strings under 3 characters are
    ignored, so a captured "1" never blocks an "OK" button."""
    t = str(text or "").strip()
    if len(t) < 3:
        return None
    for var, val in captured.items():
        if t == str(val or "").strip():
            return (f"Refused: {field}={text!r} is the value you captured as {{{{{var}}}}} earlier in this run. "
                    f"Use '{{{{{var}}}}}' instead; the literal will be different on the next run.")
    return None


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _spec_words():
    """The spec's `action` and `expected` text, normalized (notes excluded); '' without a spec."""
    global _spec_text
    if _spec_text is None:
        try:
            steps = json.loads(Path(os.environ["CL_SPEC_FILE"]).read_text())["steps"]
            _spec_text = _norm(" ".join(f"{s.get('action', '')} {s.get('expected', '')}" for s in steps))
        except (KeyError, OSError, ValueError):
            _spec_text = ""
    return _spec_text


def unspecified_literal_refusal(field, text, looks_like_id):
    """Refuse asserting free text the spec never mentions: fixed UI text is named in the spec, content the app
    rotates (titles, usernames) is not. `looks_like_id(text)` is the platform's test for an element id."""
    t = str(text or "").strip()
    if len(t) < 6 or "{{" in t or t in spec_var_placeholders():
        return None
    # A generated value (an e-mail address, a long digit run) is never an id.
    generated = "@" in t or re.search(r"\d{6,}", t)
    if not generated and looks_like_id(t):
        return None
    if any(t in s for s in typed) or re.fullmatch(r"\d+\s*/\s*\d+", t):
        return None
    spec = _spec_words()
    if not spec or _norm(t) in spec:
        return None
    return (f"Refused: {field}={text!r} is not a string this spec mentions, so it is content you read off the "
            f"screen (a title, a username, an item name), not fixed UI text. Target the control's id, or `capture` "
            f"the text and assert '{{{{VAR}}}}'. If it really is fixed UI text this test must check, it belongs in the "
            f"spec; say so in your final report.")


def assertion_refusal(looks_like_id, query, value="", label=""):
    """The first reason not to record a check on these strings, or None."""
    refusal = _count_literal_refusal("query", query)
    if refusal:
        return refusal
    # value and label get the count check only in '10K' / '5 items' shapes, so label="0" still passes
    for field, text in (("value", value), ("label", label)):
        if _COUNT_SHAPE.search(str(text or "")):
            refusal = _count_literal_refusal(field, text)
            if refusal:
                return refusal
    fields = (("query", query), ("value", value), ("label", label))
    for field, text in fields:
        refusal = _captured_literal_refusal(field, text)
        if refusal:
            return refusal
    for field, text in fields:
        refusal = unspecified_literal_refusal(field, text, looks_like_id)
        if refusal:
            return refusal
    return None


def state_mismatch(r, selected, value, label):
    """'' when the element `r` shows every asserted state, else what differs."""
    if selected is not None and toggle_state(r) is not bool(selected):
        return f" selected={r.get('selected')!r} value={r.get('value')!r} expected {selected!r}"
    want = subvar_text(value)
    if value and want.lower() not in str(r.get("value") or "").lower():
        return f" value={r.get('value')!r} does not contain {want!r}"
    want = subvar_text(label)
    if label and want.lower() not in str(r.get("label") or "").lower():
        return f" label={r.get('label')!r} does not contain {want!r}"
    return ""


def unchanged_state_refusal(query, before, now, selected):
    """Refuse a `selected` check on a control that reads the same before and after its tap: that attribute does
    not carry its state, so the check proves nothing."""
    if before is None or toggle_state(before) != toggle_state(now) or toggle_state(now) is bool(selected):
        return None
    return (f"Refused: '{query}' reads the same state (selected={now.get('selected')!r}, value={now.get('value')!r}) "
            f"as before its tap, so this attribute does not carry the control's state and the check proves nothing. "
            f"Assert the result of the tap instead: an element that appeared or disappeared, or the content it changed.")


def value_on_label_refusal(query, r, value):
    """Refuse `value=` on an element whose value is empty and whose label holds the text: it can never pass."""
    want = subvar_text(value)
    live_label = str(r.get("label") or "")
    if str(r.get("value") or "").strip() or not want or want.lower() not in live_label.lower():
        return None
    return (f"Refused: '{query}' has an empty value; the text {want!r} is in its label ({live_label[:60]!r}). "
            f"Assert label={want!r} instead. Use `value` for fields, switches and counts, `label` for text.")


def self_comparison_refusal(var, query):
    meta = captured_at.get(var) or {}
    if meta.get("query") != query or meta.get("mutations") != mutations():
        return None
    return (f"Refused: '{var}' was read from '{query}' and nothing has changed the app since, so this compares a "
            f"value with itself. Capture the baseline before the action you are testing.")


def delta_result(query, step, var, delta, read):
    """Judge an expect_delta read, log it, return the tool message. `read` is (the control, the elements it was
    picked from); the control is None when it is not on screen."""
    el, els = read
    label = f"{query} (change {delta:+g})"
    if el is None:
        log_assert(step, label, True, None, indeterminate=True)
        return {"result": f"expect_delta '{query}': not on screen; not counted.", "indeterminate": True}
    before_text, live_text = captured.get(var), text_of(el, els)
    # Identical text means unchanged, which also covers a shortened value like '10K'.
    if delta == 0 and before_text and str(before_text).strip() in texts_of(el, els):
        log_assert(step, f"{query} (unchanged)", True, True)
        return {"result": f"expect_delta '{query}': unchanged ({live_text!r})", "ok": True}
    before, after = parse_count(before_text), count_from(el, els)
    if before is None or after is None:
        log_assert(step, label, True, None, indeterminate=True)
        return {"result": f"expect_delta '{query}': could not read a number (baseline={before_text!r}, "
                          f"now={live_text!r}); not counted.", "indeterminate": True}
    ok = abs((before + delta) - after) < 1e-9
    log_assert(step, label, True, ok)
    return {"result": f"expect_delta '{query}': {before:g} {delta:+g} -> expected {before + delta:g}, "
                      f"got {after:g}: {'OK' if ok else 'FAIL'}", "ok": ok}
