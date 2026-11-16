"""Judge a candidate journal against its spec instead of against a check count.

The count gates compare check actions with spec steps, so a route that covers every expectation with fewer checks
is refused. The referee asks a model which candidate action proves each step. Its verdict must cite check actions
and validate() re-checks every citation in code: a weakened journal that passes would report green forever, so a
bad citation discards the whole verdict. It never overrides the secret scan, the launch/session rules or a rise
in unanchored tap_coords.

CL_REFEREE: shadow (default) logs the verdict and the count gate decides; on lets it override the count gates;
off skips it.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import run_ai as runner
from ai_config import REFEREE, REPO
from journal import CHECK_TOOLS


def mode():
    return (os.environ.get("CL_REFEREE") or "shadow").strip().lower()


def _actions(path):
    """[(index, tool, args)] for a journal, 1-based to match what the referee is asked to cite."""
    try:
        rows = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return []
    return [(i, r["tool"], r.get("args") or {}) for i, r in enumerate((r for r in rows if r.get("tool")), 1)]


def _render(acts):
    return "\n".join(f"  [{i}] {tool} {json.dumps(args, ensure_ascii=False)[:150]}" for i, tool, args in acts)


def _prompt(test_case, spec, candidate, cached, asserts):
    steps = "\n".join(
        f"  step {s.get('n') or i}: action {str(s.get('action',''))[:300]}\n"
        f"        expected {str(s.get('expected','')).strip()[:400] or '(none — nothing to verify)'}"
        for i, s in enumerate(spec.get("steps") or [], 1))
    ran = "\n".join(f"  step {a.get('step')}: {a.get('query')} -> {'ok' if a.get('ok') else 'FAILED'}"
                    for a in asserts) or "  (none recorded)"
    return f"""You are the referee for a mobile test's replay journal. Decide whether the candidate journal
should replace the cached one as the test's $0 replay route.

Judge only this: does the candidate still machine-check everything the spec's expected text asks for?
Do not compare check counts. A shorter route that covers every expectation is better, not worse.

Test: {test_case}

Spec:
{steps}

Candidate journal actions (cite these indices):
{_render(candidate)}

Cached journal actions (context only — what the candidate would replace):
{_render(cached)}

Assertions that actually ran on device this run:
{ran}

Rules
- Only {CHECK_TOOLS} are checks. A `tap_element`, `type_text`, `scroll_to` or `launch` is not a check.
- For every spec step whose expected text is non-empty, give a verdict:
    "covered"      — the candidate machine-checks that expectation. You must cite the action index/indices.
    "uncovered"    — the candidate performs the step but nothing verifies its expectation.
    "unverifiable" — the expectation cannot be machine-checked at all (e.g. "looks correct", a visual claim).
- Every "covered" needs at least one citation, and each citation must be an index of a check action above.
  A citation that is not a check action invalidates your whole verdict, so do not guess.
- covers_spec = true only if no step is "uncovered". "unverifiable" steps do not block coverage.
- replayable = will this route replay deterministically on a fresh install, action by action, with no model?
  Answer it separately from coverage — a route can verify everything and still be unfit to cache. Say false
  and name each blocker when you see any of: the same flow walked twice (a replayed prefix glued to a rescue
  run), a hardcoded value that varies per run (a title, a count, a date, a username the app chose),
  an unanchored coordinate tap, selection by index, or an assertion that could pass on the wrong row.
- Do not output a promote field. Coverage and replayability are combined in code, not by you.
- spec_drift = true if the app flow clearly changed so the spec's steps no longer describe it (e.g. steps
  merged, a screen removed). Say what changed in spec_drift_note — a human will update the spec.
- risks: anything that would make this route replay badly (unanchored coordinate taps, a hardcoded value that
  varies per run such as a title or a count, an assertion on a stale screen).

Reply with only this JSON object:
{{"covers_spec": true|false,
  "per_step": [{{"n": 1, "verdict": "covered|uncovered|unverifiable", "citations": [12], "why": "short"}}],
  "replayable": true|false, "blockers": ["what would break on replay"],
  "spec_drift": true|false, "spec_drift_note": "", "risks": [], "summary": "one sentence"}}"""


def _extract_json(text):
    t = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    else:
        i, j = t.find("{"), t.rfind("}")
        if i != -1 and j > i:
            t = t[i:j + 1]
    try:
        d = json.loads(t)
        return d if isinstance(d, dict) else None
    except ValueError:
        return None


def _ask(prompt):
    """One headless text-only claude call (no tools, no device)."""
    model, effort, timeout = REFEREE
    cmd = ["claude", "-p", prompt, "--model", model, "--allowedTools", "",
           "--disallowedTools", "Bash", "--output-format", "json"]
    prev = os.environ.get("CLAUDE_CODE_EFFORT_LEVEL")
    os.environ["CLAUDE_CODE_EFFORT_LEVEL"] = effort
    try:
        proc = runner.run_claude(cmd, str(REPO), timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"claude call failed ({type(e).__name__}: {e})"
    finally:
        if prev is None:
            os.environ.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
        else:
            os.environ["CLAUDE_CODE_EFFORT_LEVEL"] = prev
    if proc.returncode != 0:
        return None, f"claude exited {proc.returncode}: {(proc.stderr or '')[-200:]}"
    try:
        body = (json.loads(proc.stdout) or {}).get("result") or ""
    except (TypeError, ValueError, AttributeError):
        return None, "unparseable claude envelope"
    v = _extract_json(body)
    return (v, "") if v else (None, "reply was not valid JSON")


def _unanchored_coords(acts):
    return sum(1 for _, tool, args in acts if tool == "tap_coords" and not (args or {}).get("anchor"))


def _repeated_block(acts, min_len=6):
    """The longest contiguous action block that appears twice, as (length, first_start, second_start).

    Catches one flow walked twice (a replayed prefix glued to a rescue run that started over). Actions compare
    by tool + main argument, so a second visit to a screen with different data does not count."""
    sig = [f"{t}:{(a or {}).get('query') or (a or {}).get('name') or (a or {}).get('text') or ''}"
           for _, t, a in acts]
    n = len(sig)
    best = (0, -1, -1)
    for i in range(n):
        for j in range(i + min_len, n):
            k = 0
            while j + k < n and sig[i + k] == sig[j + k] and i + k < j:
                k += 1
            if k >= min_len and k > best[0]:
                best = (k, i + 1, j + 1)
    return best


def deterministic_blockers(candidate, cached):
    """Replay hazards code can prove, so the model's `replayable` cannot wave them away. A hardcoded title
    looks like any fixed label in a journal, so that one stays a model judgment."""
    out = []
    # only a rise in blind taps blocks: a first mint's unanchored tap_coords can be correct (a control with no id)
    if cached:
        new_blind, old_blind = _unanchored_coords(candidate), _unanchored_coords(cached)
        if new_blind > old_blind:
            out.append(f"{new_blind} unanchored tap_coords vs {old_blind} in the cached route — an unanchored "
                       f"coordinate tap fires on whatever occupies those pixels")
    length, first, second = _repeated_block(candidate)
    if length:
        out.append(f"actions [{second}..{second + length - 1}] repeat [{first}..{first + length - 1}] "
                   f"({length} actions) — the same flow walked twice, which replay cannot reproduce")
    return out


def validate(verdict, candidate):
    """Re-check the referee's citations in code. Returns '' if sound, else why the verdict is discarded."""
    by_index = {i: tool for i, tool, _ in candidate}
    for row in (verdict.get("per_step") or []):
        if row.get("verdict") != "covered":
            continue
        cites = row.get("citations") or []
        if not cites:
            return f"step {row.get('n')} claimed covered with no citation"
        for c in cites:
            if c not in by_index:
                return f"step {row.get('n')} cites action [{c}] which does not exist"
            if by_index[c] not in CHECK_TOOLS:
                return f"step {row.get('n')} cites action [{c}] which is a {by_index[c]}, not a check"
    return ""


def judge(test_case, spec, candidate_path, cached_path, assert_log):
    """Referee a candidate. Always returns a verdict dict; promote=False on any failure."""
    candidate = _actions(candidate_path)
    if not candidate:
        return {"promote": False, "error": "candidate journal unreadable or empty", "mode": mode()}
    try:
        asserts = [json.loads(line) for line in Path(assert_log).read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        asserts = []
    cached = _actions(cached_path)
    verdict, err = _ask(_prompt(test_case, spec, candidate, cached, asserts))
    if err or not verdict:
        return {"promote": False, "error": err or "no verdict", "mode": mode()}
    verdict["mode"] = mode()
    bad = validate(verdict, candidate)
    if bad:
        verdict["citation_error"] = bad
    # promote is computed here, never taken from the model: a route can cover the spec and still not replay
    det = deterministic_blockers(candidate, cached)
    if det:
        verdict["deterministic_blockers"] = det
    verdict["promote"] = bool(verdict.get("covers_spec") and verdict.get("replayable")
                              and not bad and not det)
    return verdict


def log(session_dir, test_case, verdict, count_gate_verdict):
    """Save the verdict with the run's other per-test files and print a one-line summary."""
    out = Path(session_dir) / ".referee"
    out.mkdir(parents=True, exist_ok=True)
    payload = dict(verdict, test_case=test_case, count_gate=count_gate_verdict)
    (out / f"{test_case}.json").write_text(json.dumps(payload, indent=1, ensure_ascii=False))
    tag = "PROMOTE" if verdict.get("promote") else "refuse"
    why = (verdict.get("citation_error") or verdict.get("error")
           or "; ".join(verdict.get("deterministic_blockers") or [])
           or "; ".join(verdict.get("blockers") or []) if not verdict.get("promote") else "")
    extra = f"[covers={verdict.get('covers_spec')} replayable={verdict.get('replayable')}] " \
            f"{why or verdict.get('summary') or ''}"
    agree = "agrees with" if bool(verdict.get("promote")) == (count_gate_verdict == "promote") else "disagrees with"
    print(f"     referee[{verdict.get('mode')}]: {tag} — {agree} the count gate ({count_gate_verdict}). {str(extra)[:160]}")
    if verdict.get("spec_drift"):
        print(f"     referee: spec drift: {str(verdict.get('spec_drift_note'))[:200]}")
