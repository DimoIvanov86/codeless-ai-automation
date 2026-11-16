#!/usr/bin/env python3
"""Check every journal under journals/ before it is committed.

Fails on a plaintext credential or a recording bug (a fingerprint value "None"). Also prints notes that do not
fail: stale journals, parked candidates, the same tap or check twice, a popup tap recorded as required, a tap by
position, fixed coordinates, and a checked label the spec never names. Runs from hooks/pre-commit and in review.

Usage:  python3 base/verify_journals.py
"""
import json
import sys

import overlays
from ai_config import REPO, APP_DIR, spec_path, spec_paths, required_flow
from journal import journal_is_clean, CANDIDATES_DIR, KEPT_SUFFIX, MAX_KEPT_RUNS, REMINT_SUFFIX
from run_ai import spec_sha

JOURNALS = REPO / "journals"
FLOWS_FOLDER = "flows"   # journals/<platform>/flows/ holds the shared flows' journals


def _spec_of(journal, platform):
    """The spec a journal was minted from: a shared flow's under app/flows/, a test's under steps/ (the journal's
    own platform — both platforms can have a test of the same name)."""
    if journal.parent.name == FLOWS_FOLDER:
        return APP_DIR / "flows" / platform / f"{journal.stem}.steps.json"
    return spec_path(journal.stem, base=REPO / "steps" / platform)


def _add_journal_state_notes(p, notes):
    """Append one journal's STALE and NOFLOW notes; raises when its header or rows cannot be read, keeping the notes
    found before that."""
    head = json.loads(p.read_text().splitlines()[0])
    sp = _spec_of(p, head.get("platform", "ios"))
    if head.get("spec_sha") and sp.exists() and head["spec_sha"] != spec_sha(sp):
        notes.append(f"STALE   {p.name}: journal {head['spec_sha']} != spec {spec_sha(sp)} (re-mints next run)")
    # a called flow needs its own journal, or every replay of the test stops there
    for row in (json.loads(l) for l in p.read_text().splitlines()[1:] if l.strip()):
        name = (row.get("args") or {}).get("name", "") if row.get("tool") == "flow" else ""
        flow_journal = JOURNALS / head.get("platform", "ios") / FLOWS_FOLDER / f"{name}.jsonl"
        if name and not flow_journal.exists():
            notes.append(f"NOFLOW  {p.name}: calls flow '{name}', which has no journal (qa execute-test {name})")


def _flow_required_notes():
    """FLOWREQ notes: run_ai refuses to mint a spec that writes out a login a shared flow covers."""
    notes = []
    for plat in ("ios", "android"):
        for sp in spec_paths(REPO / "steps" / plat):
            try:
                need = required_flow(json.loads(sp.read_text()), plat)
            except (OSError, ValueError):
                continue
            if need:
                notes.append(f"FLOWREQ {plat}/{sp.stem.replace('.steps', '')}: signs up / logs in by itself — start it with "
                             f"{{\"flow\": \"{need}\"}}, or mark its subject (_tests_registration / _tests_login)")
    return notes


def _stale_and_flagged(files):
    """Notes that do not fail: stale journals (re-mint on the next run), parked candidates, remint_needed flags."""
    notes = []
    for p in files:
        try:
            _add_journal_state_notes(p, notes)
        except FileNotFoundError:   # a re-mint on another phone deleted it since the files were listed
            continue
        except (OSError, ValueError, AttributeError):
            notes.append(f"UNREAD  {p.name}: header unreadable")
    notes += _flow_required_notes()
    for c in sorted(JOURNALS.rglob(f"{CANDIDATES_DIR}/*.jsonl")):
        runs = _marker_text(c.with_suffix(KEPT_SUFFIX))
        used = f" ({runs} proving run(s) in a row ended transient; run {MAX_KEPT_RUNS} rejects it)" if runs else ""
        notes.append(f"CANDIDATE {c.stem}: a heal parked for proving on the next run{used}")
    for m in sorted(JOURNALS.rglob(f"{CANDIDATES_DIR}/*{REMINT_SUFFIX}")):
        flag = _marker_text(m)
        if flag is not None:
            notes.append(f"REMINT  {m.stem}: {flag[:120]}")
    return notes


def _marker_text(marker):
    """A marker file's text, None when it is not there: a replay on another phone removes one at any moment."""
    try:
        return marker.read_text().strip()
    except FileNotFoundError:
        return None


def _spec_words(path, head):
    """The spec's action/expected text, lower-case ('' without a spec): a label it never names was read off the
    screen."""
    try:
        steps = json.loads(_spec_of(path, head.get("platform", "ios")).read_text()).get("steps") or []
    except (OSError, ValueError):
        return ""
    return " ".join(f"{st.get('action', '')} {st.get('expected', '')}" for st in steps).lower()


def _recording_issues(path):
    """(failures, notes) for one journal's actions. A failure is always a bug; a note is worth a look."""
    try:
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("a line is not an object")
    except FileNotFoundError:   # a re-mint on another phone deleted it since the files were listed
        return [], []
    except ValueError as e:
        return [f"{path.relative_to(JOURNALS)}: not valid JSON lines ({e})"], []
    head = rows[0] if rows and "tool" not in rows[0] else {}
    platform = "android" if head.get("platform") == "android" else "ios"   # the journal's, not this shell's
    popups = overlays.POPUPS_BY_PLATFORM[platform]
    shared = overlays.SHARED_TAPS_BY_PLATFORM[platform]
    # a close no other dialog shares is skipped at replay without its popup; a required tap on the popup is not
    conditional = {x for _a, kind, x in popups if kind == "tap_element"} - shared
    anchors = {a for a, _k, _x in popups} - conditional
    swept_by = {close: popup for popup, close in overlays.PRE_ACTION_BY_PLATFORM[platform] if close in shared}
    spec_text = _spec_words(path, head)
    fails, notes, prev = [], [], None
    for a in (r for r in rows if r.get("tool")):
        tool, args, fp = a["tool"], a.get("args") or {}, a.get("fp") or {}
        at = f"{path.relative_to(JOURNALS)} #{a.get('seq')} {tool}({str(args.get('query', ''))[:40]})"
        if any(v == "None" for v in fp.values()):
            fails.append(f"{at}: a fingerprint value is the text 'None' (a missing attribute read as a string)")
        if prev and prev.get("tool") == tool and (prev.get("args") or {}) == args and tool in ("tap_element", "expect"):
            notes.append(f"{at}: the same {tool} twice in a row")
        required_tap = tool == "tap_element" and not args.get("optional")
        if required_tap and args.get("query") in anchors:
            notes.append(f"{at}: taps a known popup itself, recorded as required (fails on a run without the popup)")
        elif required_tap and args.get("query") in swept_by:
            notes.append(f"{at}: taps a button other dialogs share, recorded as required; the replay's popup sweep "
                         f"presses it too when '{swept_by[args['query']]}' is up, before this step")
        if tool == "tap_element" and args.get("index") and not args.get("container"):
            notes.append(f"{at}: tap by position (index {args['index']}) — the order of repeated elements must hold")
        if tool in ("tap_coords", "drag"):
            notes.append(f"{at}: fixed coordinates — tied to one screen size")
        label = str(args.get("label") or "")
        if tool == "expect" and label and "{{" not in label and spec_text and label.lower() not in spec_text:
            notes.append(f"{at}: checks the label '{label[:40]}', which the spec never names — live content (a title, a "
                         f"username) changes between runs; capture it and assert {{{{VAR}}}}")
        prev = a
    return fails, notes


def main():
    # skip the .tmp/ and .rejected/ drafts, but scan .candidates/: one clean replay makes a candidate live
    def scanned(p):
        parts = p.relative_to(JOURNALS).parts
        return not any(part.startswith(".") and part != CANDIDATES_DIR for part in parts)
    files = sorted(p for p in JOURNALS.rglob("*.jsonl") if scanned(p))
    if not files:
        print("no journals to verify.")
        return 0
    bad = [p for p in files if not journal_is_clean(p)]
    quality = {p: _recording_issues(p) for p in files if CANDIDATES_DIR not in p.parts}
    broken = [f for fails, _ in quality.values() for f in fails]
    for p in files:
        print(("LEAK " if p in bad else "ok   ") + ("(candidate) " if CANDIDATES_DIR in p.parts else "") + p.name)
    if bad:
        print(f"\n!! {len(bad)} journal(s) contain a plaintext secret; do not commit. "
              f"Fix redaction (journal._redact_*) and re-record.")
        return 1
    if broken:
        print("\n!! recording bugs — DO NOT commit; fix the cause and re-mint:\n  " + "\n  ".join(broken))
        return 1
    print(f"\n{len(files)} journal(s) verified secret-free.")
    notes = _stale_and_flagged([p for p in files if CANDIDATES_DIR not in p.parts])
    notes += [n for _, ns in quality.values() for n in ns]
    if notes:
        print("\nstate report (does not fail the check):\n  " + "\n  ".join(notes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
