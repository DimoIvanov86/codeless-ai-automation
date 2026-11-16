#!/usr/bin/env python3
"""Replay a test's journal with no model ($0): every recorded action is resolved again on the live screen.

The journal (journals/<platform>/<test>.jsonl) is used only when its spec_sha matches the spec; otherwise the test
is minted again. Placeholders ({{ACCOUNT_EMAIL}}, {{VAR}} ...) are filled in at replay time. When a step diverges,
the model continues from the live screen (run_ai.py with CL_RESUME=1) and the healed route becomes a candidate
journal, proven on the next run.

What one row does is in replay_actions.py; what a replay leaves behind is in replay_evidence.py.

Usage:  CL_STEPS_FILE=steps/<platform>/<test>.steps.json python3 base/replay_ai.py
"""
import dataclasses
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import journal_referee
import run_ai as runner
from android_replay import AndroidBackend
from ai_config import (CHEAP, DEVICE_ERRORS, JOURNALS_DIR, PLATFORM, REPO, SESSION_DIR, STEPS_FILE, STRONG,
                       device_env, journal_path, model_prefs, pin_model, second_device_env, test_case_of,
                       test_overall, test_usage_limited, tier_env)
from accounts import gen_reg_email
from device_ops import ensure_flows, ensure_native_server
from heartbeat import Heartbeat
from ios_replay import IOSBackend
from journal import (journal_check_set, journal_is_clean, unsure_touch_marker, mint_fault_marker, captures_file,
                     candidate_path, remint_marker, kept_marker, parked_files_locked, MAX_KEPT_RUNS)
from replay_evidence import (bucket_of, log_divergence, save_divergence_evidence, trace_after,
                             write_session_record)

import replay_actions

OUT = Path(os.environ.get("CL_REPLAY_OUT") or REPO / "output/results/ai/replay_run.json")
# A shared flow called from inside a test: leave the app running and write no session record of its own.
FLOW_CALL = os.environ.get("CL_FLOW_CALL") == "1"


def escalation_on():
    """CL_ESCALATE=0 (qa.py --no-escalate) keeps a rescue on the first tier."""
    return os.environ.get("CL_ESCALATE", "1") == "1"


def fallback_to_model(reason, test_case):
    """No usable journal: mint from a fresh install, CHEAP first and STRONG if that fails (or STRONG straight away
    for a test pinned to it). run_ai promotes the journal on a pass."""
    print(f"\n!! {reason}\n!! cold model run (fresh install, self-heal + re-journal) ...")
    start_strong = model_prefs().get(test_case) == "max"
    _model_run(STRONG if start_strong else CHEAP, resume=False)
    overall = test_overall(test_case)
    if overall != "pass" and not start_strong and escalation_on() and not runner.usage_limit_active():
        print(f"   escalating {test_case}: {CHEAP[1]} failed -> {STRONG[0]} @ {STRONG[1]} (fresh) ...")
        _model_run(STRONG, resume=False)
        overall = test_overall(test_case)
        if overall == "pass":
            pin_model(test_case, "max")
            print(f"   -> {STRONG[1]} passed; pinned {test_case} -> start at {STRONG[1]} next run")
    return {"fell_back_to_model": True, "reason": reason, "model_overall": overall}


def _without_repeated_tap(prefix_actions, suffix):
    """The rescue's actions, minus a first tap that only repeats the last replayed one, when the replay itself saw
    that tap take no effect (the hand-over marks the row `swallowed`). Merged as it stands the route would tap
    twice, and on a run where the first tap lands the second finds nothing. Never an optional close: a second one
    is skipped when its popup is absent."""
    last, first = (prefix_actions[-1] if prefix_actions else {}), (suffix[0] if suffix else {})
    args = first.get("args") or {}
    if not (last.get("swallowed") and first.get("tool") == "tap_element" and args == (last.get("args") or {})
            and not args.get("optional")):
        return suffix
    print(f"     self-heal: the rescue began by repeating the last replayed tap ('{args.get('query', '')}'), which "
          f"the replay had seen swallowed; the route keeps it once")
    return suffix[1:]


def _park_candidate(staging, live, prefix_actions, built_on):
    """Park the merged route as `live`'s candidate. Returns where, or None when the heal was not built on the
    journal that is live now: a mint or re-mint may have replaced it, and a heal of the old one could later be
    promoted over the new. Checked under the lock: `live` is what it was when the rescue began (`built_on`), and
    it begins with the rows this replay played."""
    cand = candidate_path(live)
    with parked_files_locked(live):
        if _sha(_text_of(live)) != built_on or not _begins_with(live, prefix_actions):
            return None
        staging.replace(cand)
        kept_marker(live).unlink(missing_ok=True)   # a new candidate has not had a proving run yet
    return cand


def _begins_with(live, prefix_actions):
    """Whether the journal `live` exists and begins with exactly the rows `prefix_actions`."""
    try:
        rows = _action_rows(live)
    except (OSError, ValueError, AttributeError):
        return False
    played = [{k: v for k, v in a.items() if k != "swallowed"} for a in prefix_actions]
    return bool(rows) and rows[:len(played)] == played


def _self_heal(test_case, prefix_actions, built_on):
    """Merge the replayed prefix with the rescue's actions into a candidate journal, if it passes the gates.
    `built_on` is the fingerprint of the live journal when the rescue began. Returns True when a candidate was
    parked."""
    tmp = JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl"
    if unsure_touch_marker(tmp).exists():
        print("   self-heal refused: the rescue's recording may not match what it did (a touch with no answer, or an "
              "action or check that went unrecorded)")
        return False
    try:
        suffix = _action_rows(tmp)
    except (OSError, ValueError, AttributeError):
        print("   self-heal skipped: the rescue left no readable recording of its own actions")
        return False
    suffix = _without_repeated_tap(prefix_actions, suffix)
    # Same header as a mint writes, so a heal's diff is only the action list.
    merged = [{"v": 2, "test_case": test_case, "spec_sha": runner.spec_sha(STEPS_FILE),
               "platform": PLATFORM}]
    for seq, a in enumerate(list(prefix_actions) + suffix, 1):
        merged.append({"seq": seq, "tool": a["tool"], "args": a.get("args") or {}, **({"fp": a["fp"]} if a.get("fp") else {})})
    staging = JOURNALS_DIR / f".{test_case}.merged.jsonl"
    staging.write_text("\n".join(json.dumps(m) for m in merged) + "\n")
    if not journal_is_clean(staging):
        _keep_rejected(staging, test_case, "secret detected in merged journal")
        print("!! self-heal not parked — secret detected in merged journal")
        return False
    # A rescue that relaunched would glue two runs into one route that cannot replay (same gate as the mint).
    why_not = runner.route_self_containment_error(staging, json.loads(STEPS_FILE.read_text()))
    if why_not:
        kept = _keep_rejected(staging, test_case, why_not)
        print(f"!! self-heal not parked — merged route is not self-contained: {why_not}.\n"
              f"   keeping the existing journal; the rejected candidate is at {kept} — re-mint if the flow "
              f"genuinely changed.")
        return False
    live = journal_path(test_case, STEPS_FILE)
    live.parent.mkdir(parents=True, exist_ok=True)
    refused, how = _checks_gate(test_case, prefix_actions, suffix, staging, live)
    if refused:
        _keep_rejected(staging, test_case, refused)
        print(f"!! self-heal not parked — {refused}\n"
              f"   keeping the existing journal.\n"
              f"   if the flow changed on purpose: python3 qa.py execute-remint {test_case}\n"
              f"   if it did not: the app likely regressed where the missing check would have run.")
        return False
    cand = _park_candidate(staging, live, prefix_actions, built_on)
    if cand is None:
        why = "the live journal changed while the rescue ran, or no longer begins with the rows the replay played"
        kept = _keep_rejected(staging, test_case, why)
        print(f"!! self-heal not parked — {why}; the rescue's route is at {kept}")
        return False
    print(f"     journal self-healed -> candidate {cand.parent.name}/{cand.name} "
          f"({len(prefix_actions)} replayed + {len(suffix)} model) — {how}")
    return True


def _checks_gate(test_case, prefix_actions, suffix, staging, live):
    """(why the healed route is refused or '', how it got through). A heal may change how the test navigates,
    never how much it checks: the replayed prefix keeps every one of its checks, and the rescued tail may check
    through different queries but not fewer of them. The referee can lift a refusal when CL_REFEREE=on."""
    try:
        base_rows = _action_rows(live) if live.exists() else []
    except (OSError, ValueError, AttributeError):
        base_rows = []
    k = len(prefix_actions)
    missing = journal_check_set(base_rows[:k]) - journal_check_set(list(prefix_actions))
    base_tail, healed_tail = len(journal_check_set(base_rows[k:])), len(journal_check_set(suffix))
    if not missing and healed_tail >= base_tail:
        return "", ("the live journal is unchanged; the candidate is proven on the next run and promoted only if it "
                    "replays clean")
    why = (f"drops {len(missing)} replayed check(s): " + "; ".join(sorted(missing))[:300]) if missing else \
        f"the healed tail performs {healed_tail} check(s) where the cached journal performed {base_tail}"
    verdict = runner.referee_verdict(test_case, json.loads(STEPS_FILE.read_text()), staging, live,
                                     SESSION_DIR / ".asserts" / f"{test_case}.jsonl")
    if (verdict or {}).get("promote") and journal_referee.mode() == "on":
        return "", f"the referee overrode the checks gate: {str((verdict or {}).get('summary'))[:120]}"
    return why, ""


def _action_rows(path):
    """The action rows of a journal file, each line parsed once."""
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [row for row in rows if row.get("tool")]


def _keep_rejected(staging, test_case, why):
    """Keep a refused candidate in .rejected/ with the reason, so the refusal can be examined later."""
    out = JOURNALS_DIR / ".rejected"
    dest = out / f"{test_case}.jsonl"
    try:
        out.mkdir(parents=True, exist_ok=True)   # in the try: load_journal calls this before main's error handling
        staging.replace(dest)
        (out / f"{test_case}.why.txt").write_text(why + "\n")
    except OSError as e:
        print(f"   could not keep the refused candidate: {e}")
        staging.unlink(missing_ok=True)
        return "(could not be kept)"
    return f"journals/{PLATFORM}/.rejected/{test_case}.jsonl"


def _model_run(tier, resume, flows_done=0):
    """Run run_ai.py on `tier`: resume=True continues on the phone as it is, resume=False starts from a fresh
    install. `flows_done` tells a resume how many flow steps the replay already ran, so it does not sign in twice."""
    env = dict(os.environ, CL_STEPS_FILE=os.environ.get("CL_STEPS_FILE", str(STEPS_FILE)), **tier_env(tier))
    if resume:
        env["CL_RESUME"] = "1"
        env["CL_CLEAN_INSTALL"] = "0"
        env["CL_FLOWS_DONE"] = str(flows_done)
    else:
        # A fresh run signs up again, so it needs a new address.
        env.pop("CL_RESUME", None)
        env["CL_CLEAN_INSTALL"] = "1"
        env.pop("CL_FLOWS_DONE", None)
        env.pop("CL_REGISTER_EMAIL", None)
    return subprocess.run(["python3", "base/run_ai.py"], cwd=str(REPO), env=env)


def _hand_over_captures(prefix_actions, subs, step_log, test_case):
    """Write the values the replayed prefix captured where the rescue's device server restores them from, so the
    rescue can check a count against a baseline the replay read. Written even when empty, so an older file never
    lends its values."""
    bound = {}
    for a in prefix_actions:
        var = (a.get("args") or {}).get("as") if a.get("tool") == "capture" else None
        if var and subs.get("{{" + var + "}}") is not None:
            bound[var] = subs["{{" + var + "}}"]
    try:
        captures_file(step_log, test_case).write_text(json.dumps({"captured": bound, "at": {}}))
    except OSError as e:   # the rescue's count checks then fail for want of a baseline; nothing passes falsely
        print(f"   (could not hand the prefix's captured values to the rescue: {e})")


def resume_handoff(reason, prefix_actions, test_case, bucket="drift", subs=None):
    """After a divergence, let the model continue from the live screen. If that fails, run STRONG from a fresh
    install (its own journal is promoted by run_ai) and pin the test to STRONG. Only a passing resume on the first
    tier is merged into a candidate journal."""
    start_strong = model_prefs().get(test_case) == "max"
    tier = STRONG if start_strong else CHEAP
    print(f"\n!! replay diverged: {reason}\n!! resuming on the live device with {tier[0]} @ {tier[1]} (no reinstall) ...")
    # The rescue's recording must hold only the model's actions; run_ai keeps it on CL_RESUME, so clear it here.
    (JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl").unlink(missing_ok=True)
    unsure_touch_marker(JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl").unlink(missing_ok=True)
    # and none of an earlier attempt's verdicts, checks or captured values (a shared flow is rescued under its own
    # name, so a second rescue of it in one session would find the first one's)
    step_log = SESSION_DIR / ".steps" / f"{test_case}.jsonl"
    step_log.parent.mkdir(parents=True, exist_ok=True)
    for path in (mint_fault_marker(step_log), step_log, SESSION_DIR / ".asserts" / f"{test_case}.jsonl",
                 captures_file(step_log, test_case, phone2=True)):
        path.unlink(missing_ok=True)
    _hand_over_captures(prefix_actions, subs or {}, step_log, test_case)
    # what a heal of this rescue would be built on: a mint or re-mint may replace the journal while the model runs
    built_on = _sha(_text_of(journal_path(test_case, STEPS_FILE)))
    _model_run(tier, resume=True, flows_done=sum(a["tool"] == "flow" for a in prefix_actions))
    overall, escalated = test_overall(test_case), False
    if overall != "pass" and not start_strong and escalation_on() and not runner.usage_limit_active():
        escalated = True
        print(f"   escalating {test_case}: {CHEAP[1]} resume failed -> {STRONG[0]} @ {STRONG[1]} fresh (clean install) ...")
        _model_run(STRONG, resume=False)
        overall = test_overall(test_case)
        if overall == "pass":
            pin_model(test_case, "max")
            print(f"   -> {STRONG[1]} passed; pinned {test_case} -> start at {STRONG[1]} next run")
        elif not test_usage_limited(test_case):   # the limit is no verdict on the test
            print(f"   {test_case} failed on both {CHEAP[1]} and {STRONG[1]} -> real failure.")
    # Heal only real drift: a transient divergence is not the journal's fault. A test whose earlier candidate
    # failed needs a re-mint, not another heal.
    healed = False
    if overall == "pass" and not escalated:
        marker = remint_marker(journal_path(test_case, STEPS_FILE))
        if bucket == "transient":
            print(f"     divergence classified transient ({reason[:80]}) — journal kept, no heal")
        elif marker.exists():
            print(f"     no heal: an earlier candidate for {test_case} was rejected — re-mint needed ({marker.name})")
        else:
            healed = _self_heal(test_case, prefix_actions, built_on)
    return {"resumed": True, "reason": reason, "model_overall": overall,
            "model": (STRONG[0] if escalated else tier[0]), "journal_healed": healed}


def load_journal(test_case, expected_sha):
    """Return (actions, header) for the test's journal, or (None, reason) when there is none to play."""
    live = journal_path(test_case, STEPS_FILE)
    # A candidate (a healed route) is replayed instead of the live journal until this run proves or rejects it.
    cand = candidate_path(live)
    parked = _text_of(cand)   # read once: another phone may promote or replace it any moment
    if (parked.strip() or cand.exists()) and _candidate_can_be_proven(cand, parked, test_case, expected_sha):
        actions, header = _journal_rows(parked, test_case, expected_sha)
        # the judgement goes by the text that was played: the parked file may be another one by then
        return actions, dict(header, _candidate=str(cand), _candidate_sha=_sha(parked))
    actions, header = _journal_rows(_text_of(live), test_case, expected_sha)
    if actions is None:
        return None, header
    return actions, dict(header, _candidate="", _candidate_sha="")


def _candidate_can_be_proven(cand, parked, test_case, expected_sha):
    """Whether this run can play the parked candidate. One that cannot be read is set aside and one minted from
    another version of the spec is deleted: neither can ever be judged, and left parked an unreadable one would send
    every run to the model with the live journal untried."""
    actions, header = _journal_rows(parked, test_case, "")
    if actions is not None and header.get("spec_sha") == expected_sha:
        return True
    try:
        if actions is None:
            aside = _keep_rejected(cand, test_case, "the parked candidate cannot be read (it is empty, or a line of it "
                                                    "is not a JSON object)")
            print(f"     candidate for '{test_case}' set aside unplayed — it cannot be read ({aside})")
        else:
            cand.unlink(missing_ok=True)
            print(f"     discarded a stale candidate for '{test_case}' ({header.get('spec_sha')} != {expected_sha})")
        kept_marker(journal_path(test_case, STEPS_FILE)).unlink(missing_ok=True)
    except OSError as e:   # this runs before main's own error handling: the live journal is played either way
        print(f"     (could not remove the unusable candidate for '{test_case}': {e})")
    return False


def _journal_rows(text, test_case, expected_sha):
    """(actions, header) of a journal's text, or (None, reason) when it is empty, unreadable or of another spec
    version."""
    if not text.strip():
        return None, f"no journal for '{test_case}'"
    try:
        lines = [json.loads(l) for l in text.splitlines() if l.strip()]
        header = lines[0] if lines and lines[0].get("v") == 2 else {}
        actions = [l for l in lines if l.get("tool")]
    except (ValueError, AttributeError):
        # a merge conflict left in the file, or a hand edit: treated as a missing journal, so the replay still
        # writes its result
        return None, f"the journal for '{test_case}' cannot be read (a line of it is not a JSON object)"
    if header.get("spec_sha") and expected_sha and header["spec_sha"] != expected_sha:
        return None, f"spec changed (journal {header['spec_sha']} != spec {expected_sha}) — cache invalid"
    return actions, header


def _text_of(path):
    """The file's text, '' when it is not there or cannot be read."""
    try:
        return path.read_text()
    except (OSError, ValueError):
        return ""


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _kept_runs(marker):
    try:
        return int(marker.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0


@dataclasses.dataclass
class ReplayRun:
    """One replay of a journal: the test, its phone(s), the journal being played and how far it got. A rejected
    candidate switches `actions` (and, for a register spec, `subs`) to the live journal."""
    spec: dict
    test_case: str
    actions: list
    subs: dict
    b: object
    b2: object = None
    phone2: dict = None
    started: float = dataclasses.field(default_factory=time.monotonic)
    executed: list = dataclasses.field(default_factory=list)
    diverged: str = None          # the note of the action this pass stopped at; None while it plays or when clean
    retap_at: int = None          # 1-based index of the last tap re-issued in this pass
    still_swallowed: int = None   # 1-based index of a re-issued tap after which the next action still missed
    candidate_sha: str = ""       # fingerprint of the parked candidate this replay started on, '' for the live journal

    @property
    def live_journal(self):
        return journal_path(self.test_case, STEPS_FILE)

    def elapsed(self):
        return time.monotonic() - self.started

    def terminate_all(self):
        self.b.terminate()
        if self.b2:
            self.b2.terminate()


def step_args(a, prewaited=False, prewait_found=False):
    """The args a handler gets for journal row `a`: the recorded args plus the mint-time fingerprint and, when the
    loop already waited for the target, the flags that let the handler skip its own wait."""
    args = a.get("args") or {}
    if a.get("fp"):
        args = dict(args, _fp=a["fp"])
    if prewaited:
        args = dict(args, _prewaited=True, _prewait_found=prewait_found)
    return args


def wait_for_target(run, i, a, b):
    """Wait for the screen the last action should have opened. Returns (waited, found)."""
    target = replay_actions.prewait_target(a, run.subs)
    if not target:
        return False, False
    query = target[0]
    started = time.monotonic()
    found = replay_actions.wait_present(b, target, timeout=15, sweep_after=3.0)
    waited = time.monotonic() - started
    if not found:
        print(f"  [{i}/{len(run.actions)}] pre-wait: '{query}' not present after 15 s — executing anyway")
    elif waited > 2.5:
        print(f"  [{i}/{len(run.actions)}] pre-wait: '{query}' appeared after {waited:.1f}s")
        if a["tool"] == "tap_element":
            time.sleep(1.0)   # a screen that is still building swallows taps
    return True, found


def retap_swallowed(run, i, a, b, note):
    """Re-issue the previous tap once when its target is still on screen (the tap was swallowed), then retry `a`.
    Returns (ok, note), or None when the re-tap does not apply."""
    if i < 2:
        return None
    prev = run.actions[i - 2]
    prev_query = (prev.get("args") or {}).get("query", "")
    # never for a toggle: when the failing step checks the control just tapped, a second tap would undo the first
    if (prev["tool"] != "tap_element" or not run.executed[-1]["ok"]
            or not prev_query or prev_query == (a.get("args") or {}).get("query")
            or prev.get("device") != a.get("device")):
        return None
    if not b.present(prev_query, target=(prev.get("args") or {}).get("target", "")):
        return None     # the screen changed, so the tap landed
    print(f"  [{i}/{len(run.actions)}] {a['tool']} -> {note}\n"
          f"     '{prev_query}' is still on screen — its tap was swallowed; re-tapping once and retrying")
    ok_prev, _ = replay_actions.replay_action(b, prev["tool"], step_args(prev), run.subs)
    if not ok_prev:
        return None
    ok, note = replay_actions.replay_action(b, a["tool"], step_args(a), run.subs)
    if not ok:
        run.still_swallowed = i - 1   # a heal keeps this tap once if the rescue makes it again
        return False, note
    run.retap_at = i - 1
    return True, f"{note} (after re-issuing the swallowed tap)"


def run_step(run, i, a, b):
    """Run journal row `i` on backend `b`. Returns (ok, note)."""
    if a["tool"] in replay_actions.PRE_SWEEP_TOOLS:
        replay_actions.pre_action_sweep(b, a, run.subs)
    waited, found = wait_for_target(run, i, a, b)
    args = step_args(a, waited, found)
    ok, note = replay_actions.replay_action(b, a["tool"], args, run.subs)
    if not ok and a["tool"] in ("scroll_to", "capture", "expect_delta", "ensure_selected"):
        # these tools have no retry of their own
        replay_actions.clear_overlays(b, rounds=1)
        ok, note = replay_actions.replay_action(b, a["tool"], args, run.subs)
        if ok:
            note = f"{note} (after an overlay sweep + retry)"
    if not ok:
        retried = retap_swallowed(run, i, a, b, note)
        if retried:
            ok, note = retried
    if ok and a["tool"] in ("tap_element", "tap_anchored", "reveal_and_tap", "tap_coords") \
            and i < len(run.actions) and not replay_actions.prewait_target(run.actions[i], run.subs):
        time.sleep(1.0)   # the next action has no target to wait for
    return ok, note


def run_row(run, i, a):
    """Run row `i` on the phone it was journaled on."""
    if a.get("device") == 2:
        with device_env(run.phone2):
            return run_step(run, i, a, run.b2)
    return run_step(run, i, a, run.b)


def play(run):
    """Replay every action from the first. Returns the divergence note, or None when all of them passed."""
    run.retap_at = run.still_swallowed = None
    run.executed = []
    run.diverged = None   # an earlier pass's divergence must not stand beside this pass's rows if it is cut short
    replay_actions.forget_swept_dismisses()
    with ExitStack() as keepalive:
        if run.phone2:
            # keep the waiting phone's server from idling out and closing the app
            keepalive.enter_context(Heartbeat(url=run.b.base))
            keepalive.enter_context(Heartbeat(url=run.b2.base))
        for i, a in enumerate(run.actions, 1):
            try:
                ok, note = run_row(run, i, a)
            except Exception as e:  # noqa: BLE001 — a divergence, not an aborted run; record and teardown follow
                ok, note = False, f"exception during {a['tool']}: {type(e).__name__}: {str(e)[:120]}"
            run.executed.append({"seq": a.get("seq", i), "tool": a["tool"], "ok": ok, "note": note})
            print(f"  [{i}/{len(run.actions)}] {a['tool']} -> {note}")
            trace_after(run.b2 if a.get("device") == 2 else run.b, run.test_case, a.get("seq", i))
            if not ok:
                return note
    return None


def _diverged_phone(run):
    """The backend of the phone the diverged action ran on: its busy check and its screen explain the divergence."""
    a = run.actions[len(run.executed) - 1]
    return run.b2 if a.get("device") == 2 and run.b2 else run.b


def _retap_excuses(run):
    """1 when a re-issued tap makes this pass's divergence transient, else 0: only when the action right before the
    diverged one needed the re-tap to pass. Counted run-wide, a real drift ten actions later read as a flake."""
    return 1 if (run.diverged and run.retap_at is not None and run.retap_at >= len(run.executed) - 2) else 0


def _diverged_udid(run):
    """The phone a divergences.csv row is about: the one the diverged action ran on, phone 1 for a clean replay."""
    if run.diverged and _diverged_phone(run) is run.b2:
        return run.phone2.get("CL_UDID", "")
    return os.environ.get("CL_UDID", "")


def classify(run):
    """transient / drift / none for the pass that just ended at `run.diverged`."""
    busy = False
    if run.diverged:
        b = _diverged_phone(run)
        try:
            busy = b.main_busy()
        except DEVICE_ERRORS:
            busy = False
    return bucket_of(run.diverged, _retap_excuses(run), busy=busy)


def _judge_candidate(run, cpath, bucket):
    """What the pass that just played the parked candidate `cpath` proved about it: 'promoted', 'kept' or
    'rejected'. When the parked file is no longer the one this pass played, another run judged, replaced or removed
    it first: see _judged_elsewhere."""
    with parked_files_locked(run.live_journal):
        if _sha(_text_of(cpath)) != run.candidate_sha:
            return _judged_elsewhere(run, cpath)
        return _judge_own_candidate(run, cpath, bucket)


def _judged_elsewhere(run, cpath):
    """The parked file is not the candidate this pass played any more, so this pass's result says nothing about
    what is parked now: nothing is promoted, counted or rejected here. 'promoted-elsewhere': the live journal now is
    what was played. Otherwise the candidate is gone ('rejected-elsewhere') or another rescue parked a newer one
    ('replaced-elsewhere'); after a divergence the live journal is played, never the newer candidate."""
    if _sha(_text_of(run.live_journal)) == run.candidate_sha:
        print(f"     candidate for '{run.test_case}' was already promoted by another phone's run")
        return "promoted-elsewhere"
    state = "replaced-elsewhere" if cpath.exists() else "rejected-elsewhere"
    print(f"     candidate for '{run.test_case}' was "
          + ("replaced by a newer one" if cpath.exists() else "rejected, discarded or dropped by a re-mint")
          + " meanwhile")
    return state


def _judge_own_candidate(run, cpath, bucket):
    """Apply this pass's result to the candidate it played; called with the lock held."""
    live, diverged = run.live_journal, run.diverged
    kept = kept_marker(live)
    if diverged is None:
        try:
            cpath.replace(live)
        except FileNotFoundError:   # load_journal on another phone discarded it; it does that without the lock
            return _judged_elsewhere(run, cpath)
        remint_marker(live).unlink(missing_ok=True)
        kept.unlink(missing_ok=True)
        print(f"     candidate proven at $0 -> promoted to journals/{PLATFORM}/{live.parent.name}/{live.name}")
        return "promoted"
    if bucket == "transient":
        # not the candidate's fault, so it gets another proving run. Not for ever: a "transient" that returns on
        # every run is the route's own, and each such run pays a rescue that never heals.
        runs = _kept_runs(kept) + 1
        if runs < MAX_KEPT_RUNS:
            kept.write_text(f"{runs}\n")
            print(f"     candidate kept after transient proving run {runs} of {MAX_KEPT_RUNS} ({diverged[:80]}); "
                  f"it is proven again on the next run")
            return "kept"
        diverged = f"{MAX_KEPT_RUNS} proving runs in a row ended on a transient divergence, the last: {diverged}"
    cpath.unlink(missing_ok=True)
    kept.unlink(missing_ok=True)
    remint_marker(live).parent.mkdir(parents=True, exist_ok=True)
    remint_marker(live).write_text(f"candidate rejected {time.strftime('%Y-%m-%d %H:%M')}: {diverged}\n")
    print(f"!! candidate rejected — {diverged[:100]}; the live journal is unchanged and the test is flagged\n"
          f"   for a fresh re-mint (no further heals) unless the live journal passes on this run: "
          f"python3 qa.py execute-remint {run.test_case}")
    return "rejected"


def _switch_to_live_journal(run, sha):
    """After a rejected candidate, or a divergence on one rejected or replaced elsewhere: make the live journal the
    one `run` plays. False when there is none to play."""
    # The live file itself, never load_journal: another phone's rescue may have parked a new candidate by now, and
    # that one is proven by a run that starts on it.
    live_actions, _ = _journal_rows(_text_of(run.live_journal), run.test_case, sha)
    if live_actions and (run.spec.get("account") or {}).get("mode") == "register":
        # the candidate already signed up with this run's address
        os.environ["CL_REGISTER_EMAIL"] = gen_reg_email()
        run.subs = replay_actions.make_subs(run.spec)
    if live_actions:
        print(f"     replaying the live journal for '{run.test_case}' now ({len(live_actions)} actions, $0) ...")
        run.actions = live_actions
    return bool(live_actions)


def play_journal(run, sha, candidate, result):
    """Play the journal and put how it went in `result`. A parked candidate is played first and judged by that
    pass; the live journal is played as a second pass after a rejection, and after a divergence on a candidate
    another phone's run rejected or replaced meanwhile."""
    run.diverged = play(run)
    bucket = classify(run)
    state = _judge_candidate(run, Path(candidate), bucket) if candidate else ""
    live_untried = state == "rejected" or (state in ("rejected-elsewhere", "replaced-elsewhere")
                                           and run.diverged is not None)
    if live_untried and _switch_to_live_journal(run, sha):
        result["actions_total"] = len(run.actions)
        run.diverged = play(run)
        bucket = classify(run)
        state += "-live-" + ("pass" if run.diverged is None else "diverged")
        if run.diverged is None:
            # proven good on this run, so the test needs no re-mint and may be healed again
            remint_marker(run.live_journal).unlink(missing_ok=True)
            print(f"     live journal passed — {run.test_case} needs no re-mint")
    result.update({"bucket": bucket, **({"candidate": state} if state else {}), "seconds": round(run.elapsed(), 1),
                   "actions_executed": len(run.executed), "diverged": run.diverged, "executed": run.executed})


def _resume_with_model(run, bucket):
    """Hand a diverged one-phone replay over to the model, which continues on the phone as it is."""
    run.b.close()    # leave the app where it is for the resumed model run
    prefix = run.actions[:max(0, len(run.executed) - 1)]
    if prefix and run.still_swallowed == len(prefix):
        prefix[-1] = dict(prefix[-1], swallowed=True)   # tells the heal; merged journal rows never carry the key
    # two phones rescuing the same flow would share its recording and logs, so a flow rescue takes a lock
    rescue_lock = None
    if FLOW_CALL:
        lock_path = REPO / "output" / f".flowrescue_{PLATFORM}_{run.test_case}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        rescue_lock = open(lock_path, "a+")
        fcntl.flock(rescue_lock, fcntl.LOCK_EX)
    try:
        return resume_handoff(run.diverged, prefix, run.test_case, bucket=bucket, subs=run.subs)
    finally:
        if rescue_lock:
            rescue_lock.close()


def hand_off(run, result):
    """Decide what a finished replay leads to and record it in `result["overall"]`."""
    if run.diverged is None:
        if not FLOW_CALL:
            run.terminate_all()
        result["overall"] = "pass(replay)"
    elif os.environ.get("CL_NO_RESCUE") == "1":
        run.terminate_all()
        result["overall"] = "diverged(no-rescue)"
    elif run.phone2:
        # a resume cannot pick up two phones, so a two-phone test is minted again
        run.terminate_all()
        result["fallback"] = fallback_to_model(f"two-phone replay diverged: {run.diverged}", run.test_case)
        result["overall"] = "fell-back-to-model"
    else:
        fallback = _resume_with_model(run, result["bucket"])
        result["fallback"] = fallback
        result["overall"] = "resumed-via-model" if fallback.get("model_overall") == "pass" else "fell-back-to-model"


def write_result(run, result):
    """What every replay leaves behind, however it ended: the result file, its row in divergences.csv and, for a
    test (not a flow called from one), the session record of a pass, an unrescued divergence or a replay error."""
    result.setdefault("seconds", round(run.elapsed(), 1))
    result.setdefault("actions_executed", len(run.executed))
    result.setdefault("diverged", run.diverged)
    result.setdefault("executed", run.executed)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2))
    log_divergence(run.test_case, result, run.executed, _retap_excuses(run), _diverged_udid(run))
    if FLOW_CALL:
        return
    if result.get("overall") == "pass(replay)":
        write_session_record(run.spec, run.test_case, result["seconds"], run.executed)
    elif result.get("overall") == "diverged(no-rescue)":
        write_session_record(run.spec, run.test_case, result["seconds"], run.executed,
                              failure={"error": f"diverged (no rescue): {run.diverged}"})
    elif result.get("overall") == "error" and test_overall(run.test_case) is None:
        # the report lists only recorded tests; not when the model run it handed over to already left the record
        write_session_record(run.spec, run.test_case, result["seconds"], run.executed,
                              failure={"error": f"replay error: {result['error']}", "is_error": True})


def write_early_result(result):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2))


def _shared_flows_ready(spec, test_case):
    """Mint every shared flow the spec calls whose journal is missing or stale. False when one could not be had:
    the reason is then this replay's result and session record."""
    flows_ok, why = ensure_flows(spec)
    if not flows_ok:
        print(f"!! replay: {why}")
        write_early_result({"mode": "replay", "overall": "error", "error": why})
        write_session_record(spec, test_case, 0, [], failure={"error": why, "is_error": True})
    return bool(flows_ok)


def second_phone(spec):
    """Phone 2's env for a two-phone spec (None otherwise); exits when the spec cannot run here."""
    if not spec.get("second_device"):
        return None
    if PLATFORM == "android":
        print("!! aborting replay: two-phone specs (`second_device`) run on iOS only — the Android backend has no phone 2")
        sys.exit(2)
    phone2 = second_device_env()
    if not phone2:
        print("!! aborting replay: two-phone spec but no second phone (CL_UDID_2) — run it through run_suite.py")
        sys.exit(2)
    with device_env(phone2):
        if not ensure_native_server():
            print("!! aborting replay: phone 2's device server unavailable.")
            sys.exit(2)
    return phone2


def _replay_without_journal(test_case, why):
    """No usable journal (missing, unreadable, or minted from another version of the spec): a flow called at mint
    reports it, anything else becomes a cold model run. Either way the result file says so."""
    if FLOW_CALL and os.environ.get("CL_NO_RESCUE") == "1":
        print(f"replay: {why} — a flow called at mint must already be minted: qa execute-test {test_case}")
        write_early_result({"mode": "replay", "overall": "no-journal", "reason": why})
        return
    print(f"replay: {why} -> cold model run")
    write_early_result({"mode": "replay", "overall": "fell-back-to-model", "reason": why,
                        "fallback": fallback_to_model(why, test_case)})


def _connect_phones(run, phone2):
    """Give `run` phone 2's backend in a two-phone test. Returns where each phone's server log stands now, so a
    divergence saves only this test's part of it."""
    if phone2:
        with device_env(phone2):
            run.b2 = type(run.b)()   # reads its server URL when it is made
        run.phone2 = phone2
    offsets = {}
    for b in filter(None, (run.b, run.b2)):
        log = b.server_log()
        offsets[id(b)] = log.stat().st_size if log.exists() else 0
    return offsets


def main():
    if not ensure_native_server():
        print("!! aborting replay: device server unavailable.")
        sys.exit(2)
    spec = json.loads(STEPS_FILE.read_text())
    test_case = test_case_of(STEPS_FILE)
    sha = runner.spec_sha(STEPS_FILE)
    if not FLOW_CALL and not _shared_flows_ready(spec, test_case):
        return
    # after the flows, unlike run_ai.main: this also starts phone 2's server, which would idle through a flow mint
    phone2 = second_phone(spec)
    actions, info = load_journal(test_case, sha)
    if actions is None:
        _replay_without_journal(test_case, info)
        return
    candidate = info.get("_candidate")
    if candidate:
        print(f"replaying the candidate journal for '{test_case}' (a heal from an earlier run, proven on this run) ...")
    print(f"replaying {len(actions)} journaled actions for '{test_case}' [{PLATFORM}] (no model, $0) ...")
    backend = AndroidBackend if PLATFORM == "android" else IOSBackend
    run = ReplayRun(spec, test_case, actions, replay_actions.make_subs(spec), backend(),
                    candidate_sha=info.get("_candidate_sha", ""))
    log_offsets = _connect_phones(run, phone2)
    result = {"mode": "replay", "test_case": test_case, "backend": "native", "actions_total": len(actions),
              "model_tokens": 0, "approx_cost_usd": 0.0}
    try:
        play_journal(run, sha, candidate, result)
        if run.diverged is not None:
            phone = _diverged_phone(run)
            result["evidence"] = save_divergence_evidence(phone, test_case, run.executed, run.diverged,
                                                           log_offsets[id(phone)])
            if result["evidence"]:
                print(f"   divergence evidence -> {result['evidence']}")
        hand_off(run, result)
    except Exception as e:  # noqa: BLE001 — still leave a record and a terminated app
        result["overall"] = result.get("overall") or "error"
        result["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        print(f"!! replay error: {result['error']}")
        run.terminate_all()
    finally:
        write_result(run, result)
    print(f"\n==== REPLAY {result.get('overall')} in {result.get('seconds')}s, $0 model -> {OUT}")


if __name__ == "__main__":
    main()
