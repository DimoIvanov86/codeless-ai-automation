#!/usr/bin/env python3
"""Replay a test's journal with no model ($0): every recorded action is resolved again on the live screen.

The journal (journals/<platform>/<test>.jsonl) is used only when its spec_sha matches the spec; otherwise the test
is minted again. Placeholders ({{ACCOUNT_EMAIL}}, {{VAR}} ...) are filled in at replay time. When a step diverges,
the model continues from the live screen (run_ai.py with CL_RESUME=1) and the healed route becomes a candidate
journal, proven on the next run.

Usage:  CL_STEPS_FILE=steps/<platform>/<test>.steps.json python3 base/replay_ai.py
"""
import csv
import dataclasses
import datetime
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from contextlib import ExitStack
from pathlib import Path

import journal_referee
import run_ai as runner
from android_replay import AndroidBackend
from ai_config import (BUNDLE_ID, CHEAP, DEVICE_ERRORS, JOURNALS_DIR, PLATFORM, REPO, SESSION_DIR, STEPS_FILE, STRONG,
                       device_env, journal_path, model_prefs, pin_model, second_device_env, test_overall, tier_env)
from accounts import resolve_account, resolve_second_account, gen_reg_email
from device_ops import run_flow, ensure_flows, ensure_native_server
from heartbeat import Heartbeat
from ios_replay import IOSBackend, unreadable
from journal import (parse_count, count_from, text_of, texts_of, pick_element, credential_subs,
                     journal_check_set, journal_is_clean, sub_text, unsure_touch_marker)
from mint_guards import toggle_state
from overlays import (INAPP_OVERLAYS as _INAPP_OVERLAYS, LATE_CONDITIONAL_DISMISSES as _LATE_DISMISSES,
                      PRE_ACTION_DISMISSES, SHARED_WITH_REQUIRED_TAPS, belongs_to_overlay,
                      is_conditional_dismiss as _is_conditional_dismiss)

OUT = Path(os.environ.get("CL_REPLAY_OUT") or REPO / "output/results/ai/replay_run.json")
# A shared flow called from inside a test: leave the app running and write no session record of its own.
FLOW_CALL = os.environ.get("CL_FLOW_CALL") == "1"

_PRESWEPT = set()   # close buttons the pre-action sweep already tapped this run


def _pre_action_sweep(b, a, subs):
    """Close a popup from PRE_ACTION_DISMISSES that is already up before a touch that is not about it.

    The popup would take the touch while the target still looks present, so the miss-time sweep never runs.
    Steps that belong to the popup, and optional close steps, are left alone."""
    args = a.get("args") or {}
    query = sub_text(args.get("query") or "", subs)
    # On Android an optional row on a shared button may be meant for a different popup, so it still gets the sweep.
    shared_row = PLATFORM == "android" and query in SHARED_WITH_REQUIRED_TAPS
    if (args.get("optional") and not shared_row) or belongs_to_overlay(query) \
            or belongs_to_overlay(args.get("anchor") or ""):
        return
    if PLATFORM == "android":
        _android_sweep(b, a, query if shared_row else "")
        return
    for anchor, dismiss in PRE_ACTION_DISMISSES:
        try:   # a short wait: a popup that is already up already has its close button
            up = b._post("/find", {"query": dismiss, "hittable": False, "timeout": 0.3}).get("found") is True
        except DEVICE_ERRORS:
            up = False
        if up:
            _sweep_close(b, a, anchor, dismiss)


def _android_sweep(b, a, shared_query):
    """Android looks for the popup itself (its close may always be on screen) and reads the screen again after each
    close, since one popup can bring up the next."""
    closed_any = False
    for _ in PRE_ACTION_DISMISSES:
        try:
            up = b.probe([anchor for anchor, _dismiss in PRE_ACTION_DISMISSES])
        except DEVICE_ERRORS:
            break
        first = next(((anchor, dismiss) for anchor, dismiss in PRE_ACTION_DISMISSES if anchor in up), None)
        if first is None or not _sweep_close(b, a, *first):
            break
        closed_any = True
    if closed_any and shared_query:
        try:     # give a late dialog time to draw the row's button
            b.find_state(shared_query, scope={"timeout": 3.0})
        except DEVICE_ERRORS:
            pass


def _sweep_close(b, a, anchor, dismiss):
    step_error = b.last_error      # the sweep's tap must not become the step's reported error
    try:
        closed = b.tap_query(dismiss, {"timeout": 1.5})
    except RuntimeError as e:      # may have landed: never tapped again
        print(f"    (pre-action sweep: closing '{anchor}' failed — {str(e)[:120]})")
        closed = False
    finally:
        b.last_error = step_error
    if closed:
        print(f"    (pre-action sweep: '{anchor}' was up — tapped '{dismiss}' before {a['tool']})")
        if dismiss not in SHARED_WITH_REQUIRED_TAPS:
            _PRESWEPT.add(dismiss)
        time.sleep(0.8)
    return closed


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


def _self_heal(test_case, prefix_actions):
    """Merge the replayed prefix with the rescue's actions into a candidate journal, if it passes the gates.
    Returns True when a candidate was written."""
    tmp = JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl"
    if unsure_touch_marker(tmp).exists():
        print("   self-heal refused: a touch in the rescue got no answer or was refused and may have landed without being journaled")
        return False
    try:
        suffix = _action_rows(tmp)
    except (OSError, ValueError):
        return False
    # Same header as a mint writes, so a heal's diff is only the action list.
    merged = [{"v": 2, "test_case": test_case, "spec_sha": runner.spec_sha(STEPS_FILE),
               "platform": PLATFORM}]
    for seq, a in enumerate(list(prefix_actions) + suffix, 1):
        merged.append({"seq": seq, "tool": a["tool"], "args": a.get("args", {}), **({"fp": a["fp"]} if a.get("fp") else {})})
    staging = JOURNALS_DIR / f".{test_case}.merged.jsonl"
    staging.write_text("\n".join(json.dumps(m) for m in merged) + "\n")
    if not journal_is_clean(staging):
        _keep_rejected(staging, test_case, "secret detected in merged journal")
        print("!! self-heal not promoted — secret detected in merged journal")
        return False
    # A rescue that relaunched would glue two runs into one route that cannot replay (same gate as the mint).
    why_not = runner.route_self_containment_error(staging, json.loads(STEPS_FILE.read_text()))
    if why_not:
        kept = _keep_rejected(staging, test_case, why_not)
        print(f"!! self-heal not promoted — merged route is not self-contained: {why_not}.\n"
              f"   keeping the existing journal; the rejected candidate is at {kept} — re-mint if the flow "
              f"genuinely changed.")
        return False
    # A heal may change how the test navigates, never how much it checks. The replayed prefix must keep every one
    # of its checks verbatim; the rescued tail may check through different queries, but not fewer of them.
    live = journal_path(test_case, STEPS_FILE)
    live.parent.mkdir(parents=True, exist_ok=True)
    try:
        base_rows = _action_rows(live) if live.exists() else []
    except (OSError, ValueError):
        base_rows = []
    k = len(prefix_actions)
    missing = journal_check_set(base_rows[:k]) - journal_check_set(list(prefix_actions))
    base_tail, healed_tail = len(journal_check_set(base_rows[k:])), len(journal_check_set(suffix))
    if missing or healed_tail < base_tail:
        why = (f"drops {len(missing)} replayed check(s): " + "; ".join(sorted(missing))[:300]) if missing else \
              f"the healed tail performs {healed_tail} check(s) where the cached journal performed {base_tail}"
        verdict = runner.referee_verdict(test_case, json.loads(STEPS_FILE.read_text()), staging, live,
                                    SESSION_DIR / ".asserts" / f"{test_case}.jsonl", "refuse")
        if (verdict or {}).get("promote") and journal_referee.mode() == "on":
            cand = _candidate_path(live)
            cand.parent.mkdir(parents=True, exist_ok=True)
            staging.replace(cand)
            print(f"     journal self-healed -> candidate {cand.parent.name}/{cand.name} "
                  f"({len(prefix_actions)} replayed + {len(suffix)} model) — the referee overrode the "
                  f"checks gate: {str((verdict or {}).get('summary'))[:120]}")
            return True
        _keep_rejected(staging, test_case, why)
        print(f"!! self-heal not promoted — {why}\n"
              f"   keeping the existing journal.\n"
              f"   if the flow changed on purpose: python3 qa.py execute-remint {test_case}\n"
              f"   if it did not: the app likely regressed where the missing check would have run.")
        return False
    cand = _candidate_path(live)
    cand.parent.mkdir(parents=True, exist_ok=True)
    staging.replace(cand)
    print(f"     journal self-healed -> candidate {cand.parent.name}/{cand.name} ({len(prefix_actions)} replayed + {len(suffix)} model) — "
          f"the live journal is unchanged; the candidate is proven on the next run and promoted only if it replays clean")
    return True


def _action_rows(path):
    """The action rows of a journal file, each line parsed once."""
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return [row for row in rows if row.get("tool")]


def _keep_rejected(staging, test_case, why):
    """Keep a refused candidate in .rejected/ with the reason, so the refusal can be examined later."""
    out = JOURNALS_DIR / ".rejected"
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{test_case}.jsonl"
    try:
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


def resume_handoff(reason, prefix_actions, test_case, bucket="drift"):
    """After a divergence, let the model continue from the live screen. If that fails, run STRONG from a fresh
    install (its own journal is promoted by run_ai) and pin the test to STRONG. Only a passing resume on the first
    tier is merged into a candidate journal."""
    start_strong = model_prefs().get(test_case) == "max"
    tier = STRONG if start_strong else CHEAP
    print(f"\n!! replay diverged: {reason}\n!! resuming on the live device with {tier[0]} @ {tier[1]} (no reinstall) ...")
    # The rescue's recording must hold only the model's actions; run_ai keeps it on CL_RESUME, so clear it here.
    (JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl").unlink(missing_ok=True)
    unsure_touch_marker(JOURNALS_DIR / ".tmp" / f"{test_case}.jsonl").unlink(missing_ok=True)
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
        else:
            print(f"   {test_case} failed on both {CHEAP[1]} and {STRONG[1]} -> real failure.")
    # Heal only real drift: a transient divergence is not the journal's fault. A test whose earlier candidate
    # failed needs a re-mint, not another heal.
    healed = False
    if overall == "pass" and not escalated:
        marker = _remint_marker(journal_path(test_case, STEPS_FILE))
        if bucket == "transient":
            print(f"     divergence classified transient ({reason[:80]}) — journal kept, no heal")
        elif marker.exists():
            print(f"     no heal: an earlier candidate for {test_case} was rejected — re-mint needed ({marker.name})")
        else:
            healed = _self_heal(test_case, prefix_actions)
    return {"resumed": True, "reason": reason, "model_overall": overall,
            "model": (STRONG[0] if escalated else tier[0]), "journal_healed": healed}


def _clear_overlays(b, rounds=3):
    """Accept a system alert and close every known popup on screen, up to `rounds` passes. Returns how many it
    closed. One /probe per pass answers all anchors at once."""
    dismissed = 0
    for _ in range(rounds):
        did = 0
        if b.accept_alert(wait=0):
            did += 1
        try:
            live = b.probe([anchor for anchor, _k, _a in _INAPP_OVERLAYS])
        except DEVICE_ERRORS:
            break
        for anchor, kind, arg in _INAPP_OVERLAYS:
            if anchor not in live:
                continue
            try:
                if kind == "tap_element":
                    if b.tap_query(arg):
                        print(f"    (overlay sweep: '{anchor}' was up — tapped '{arg}')")
                        did += 1
                        time.sleep(0.8)
                else:
                    b.tap_recorded(arg[0], arg[1], space=arg[2] if len(arg) > 2 else "")
                    print(f"    (overlay sweep: '{anchor}' was up — tapped {arg})")
                    did += 1
                    time.sleep(0.8)
            except Exception as e:
                print(f"    (overlay sweep: closing '{anchor}' failed — {type(e).__name__}: {str(e)[:120]})")
        dismissed += did
        if did == 0:
            break
    return dismissed


def _wait_present(b, query, timeout=20, scope=None, target="", field=False, sweep_after=0.0):
    """Poll until the element is on screen, clearing an alert or a popup once along the way. `field=True` resolves
    it the way type_text does; `sweep_after` delays that one sweep, so a merely late target does not pay for it."""
    start = time.monotonic()
    end = start + timeout
    cleared_once = False
    while True:
        if (b.present_field(query, {**(scope or {}), **({"target": target} if target else {})}) if field
                else b.present(query, target=target, scope=scope)):
            return True
        if time.monotonic() - start < sweep_after:
            if time.monotonic() > end:
                return False
            time.sleep(0.5)
            continue
        if not b.accept_alert(wait=0) and not cleared_once:
            _clear_overlays(b, rounds=1)
            cleared_once = True
        if time.monotonic() > end:
            return False
        time.sleep(1.0)


def make_subs(spec):
    """placeholder -> live value for this run. The spec's own account pair is set last, so it wins."""
    email, pw, _, tvars, _ = resolve_account(spec)
    email2, pw2 = resolve_second_account(spec)
    subs = dict(credential_subs())
    subs.update({
        "{{ACCOUNT_EMAIL}}": email,
        "{{ACCOUNT_PASS}}": pw,
        "{{ACCOUNT2_EMAIL}}": email2,
        "{{ACCOUNT2_PASS}}": pw2,
        "{{REGISTER_EMAIL}}": email,
    })
    for k, v in (tvars or {}).items():
        subs["{{" + k + "}}"] = v
    return subs


def _dismiss_present(b, q, target=""):
    """b.present, polling for a close button that is known to appear late (LATE_CONDITIONAL_DISMISSES)."""
    deadline = time.time() + _LATE_DISMISSES.get(q, 0)
    while True:
        if b.present(q, target=target):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


# One handler per journaled tool. A handler gets the backend, the row's args with placeholders filled in, and the
# run's {{VAR}} values (which capture adds to), and returns (ok, note); ok=False is a divergence.
# sweep=True: run the pre-action popup sweep first. prewait=True: wait up to 15 s for the target first.
_ACTIONS = {}


def _action(tool, sweep=False, prewait=False):
    def register(handler):
        handler.sweep, handler.prewait = sweep, prewait
        _ACTIONS[tool] = handler
        return handler
    return register


@_action("launch")
def _do_launch(b, args, subs):
    """Start the app from a clean state (reinstalled on iOS, data cleared on Android)."""
    ok, note = b.launch()
    if not ok:
        return False, note
    _clear_overlays(b)
    return True, "launched"


@_action("open_app")
def _do_open_app(b, args, subs):
    """Bring an app to the front by bundle id (the app under test's by default) — no reinstall."""
    # Not `launch`: no reinstall, and it must not count toward the one-launch invariant.
    bid = args.get("bundle_id") or BUNDLE_ID
    ok = b.open_app(bid)
    time.sleep(3)
    return ok, (f"opened {bid}" if ok else f"could not open {bid}")


@_action("flow")
def _do_flow(b, args, subs):
    """Replay a shared flow journal (sign in, register) as the row's account."""
    return run_flow(args.get("name", ""), args.get("account") or {},
                    rescue=os.environ.get("CL_NO_RESCUE") != "1")


@_action("handle_alert")
def _do_handle_alert(b, args, subs):
    """Accept a system alert if one comes up within 3 s."""
    btn = b.accept_alert(wait=3)
    return True, (f"alert accepted [{btn}]" if btn else "alert accepted (none in 3s)")


@_action("wait")
def _do_wait(b, args, subs):
    """Pause for as long as the mint did, capped at 60 s."""
    s = max(0.0, min(60.0, float(args.get("seconds", 0))))
    time.sleep(s)
    return True, f"wait {s:.1f}s"


@_action("back")
def _do_back(b, args, subs):
    """Go back one screen, the same way the mint did."""
    return b.back()


@_action("tap_element", sweep=True, prewait=True)
def _do_tap_element(b, args, subs):
    """Skip a dismiss whose overlay is not up this run; otherwise tap, trying each fallback in turn."""
    q = args["query"]
    fp = args.get("_fp") or {}                    # the control as it was at mint
    # `type` matters too: a structural tap is journaled with an empty query.
    extra = {k: args[k] for k in ("index", "container", "contains", "target", "type", "withLabel") if args.get(k)}
    # A button's recorded label tells apart two buttons that share an id.
    if (not extra and fp.get("elementType") == "button" and fp.get("label")
            and fp["label"] != q and len(fp["label"]) <= 40):
        extra["withLabel"] = fp["label"]
    skipped = _skipped_dismiss(b, q, args)
    if skipped:
        return True, skipped
    return _tap_with_fallbacks(b, q, extra, fp)


def _skipped_dismiss(b, q, args):
    """The note for a dismiss tap skipped because its overlay is not up this run, else ''."""
    # `optional` is set at mint only when the tap closed a popup that was really up, so a required tap of a
    # generic label is never skipped. Presence is checked in the tree the tap targets (a system sheet's own).
    window = _LATE_DISMISSES.get(q)
    if args.get("optional") and not _dismiss_present(b, q, target=args.get("target", "")):
        return (f"skipped optional dismiss '{q}' (marked at mint — not present after its {window:g} s window)"
                if window else f"skipped optional dismiss '{q}' (marked at mint — overlay not present this run)")
    # A known close button with no optional flag (the popup list grew after the mint) is skipped when absent too.
    if _is_conditional_dismiss(q) and not _dismiss_present(b, q):
        return (f"skipped conditional dismiss '{q}' (not present after its {window:g} s window)"
                if window else f"skipped conditional dismiss '{q}' (not present — overlay sweep owns it)")
    if q in _PRESWEPT and not b.present(q):
        return f"skipped '{q}': the pre-action sweep already closed its overlay"
    return ""


def _tap_with_fallbacks(b, q, extra, fp):
    """Tap `q`; on a miss try each fallback in this order — the first one that lands wins."""
    if b.tap_query(q, extra):
        # The server pressed the keyboard's return key for a label like 'Return'; say so in the log.
        if b.last_result.get("returnKey"):
            return True, f"pressed the keyboard return key for '{q}' (no control matched that label)"
        return True, f"tapped '{q}'"
    # The id may have changed between builds: try the label the control had at mint, scoped to its type.
    if fp.get("label") and fp["label"] != q:
        alt = {k: extra[k] for k in ("target", "index", "container") if k in extra}
        if fp.get("elementType") and fp["elementType"] != "other":
            alt["type"] = fp["elementType"]
        if b.tap_query(fp["label"], alt):
            return True, f"tapped '{q}' via its recorded label '{fp['label']}' ({fp.get('elementType')})"
    # Off screen (a smaller phone, a list that re-laid out) or covered by a header or the keyboard: scroll, then tap.
    why = b.last_error or ""
    if why in ("OFF_SCREEN", "COVERED") and b.scroll_to(q, center=True) and b.tap_query(q, extra):
        return True, f"tapped '{q}' (after scrolling it into view — it was {'covered' if why == 'COVERED' else 'off-screen'})"
    # The loop already waited for the target; a popup may still be covering it.
    _clear_overlays(b, rounds=1)
    if b.tap_query(q, extra):
        return True, f"tapped '{q}' (after an overlay sweep)"
    return False, (f"tap_element('{q}') failed: {b.last_error or 'unknown'} "
                   f"(after the 15 s pre-wait + overlay sweep)")


@_action("tap_anchored", sweep=True)
def _do_tap_anchored(b, args, subs):
    """Tap the control of a type next to an anchor label; one overlay sweep and a retry on a miss."""
    anchor, ttype = args.get("anchor", ""), args.get("target_type", "button")
    if b.tap_anchored(anchor, ttype):
        return True, f"tapped {ttype} anchored on '{anchor}'"
    _clear_overlays(b, rounds=1)      # nothing was touched (a touch that may have landed raised instead)
    if b.tap_anchored(anchor, ttype):
        return True, f"tapped {ttype} anchored on '{anchor}'"
    return False, f"tap_anchored({ttype} near '{anchor}') failed: {b.last_error or 'NO_ANCHOR_MATCH'}"


@_action("tap_coords", sweep=True)
def _do_tap_coords(b, args, subs):
    """A recorded coordinate tap, skipped when the sheet it was aimed at (its anchor) is not on screen."""
    # Without its anchor on screen the tap would hit whatever is there now. A system sheet's anchor is looked
    # for in SpringBoard's tree.
    anchor, ascope = args.get("anchor"), args.get("anchor_scope", "app")
    if anchor:
        live = (anchor in b.probe([anchor], scope="springboard")) if ascope == "springboard" \
            else b.present(anchor)
        if not live:
            return True, (f"skipped conditional tap_coords (anchor '{anchor}' not present this run"
                          + (f", {ascope} scope)" if ascope != "app" else ")"))
    b.tap_recorded(args["x"], args["y"], args.get("space", ""))
    return True, "tap_coords"


@_action("reveal_and_tap", sweep=True)
def _do_reveal_and_tap(b, args, subs):
    """Reveal an overlay that hides itself, then tap the query on it."""
    q = args.get("query", "")
    if b.reveal_and_tap(q, args.get("reveal_x", 0.0), args.get("reveal_y", 0.0),
                        args.get("target_x", 0.0), args.get("target_y", 0.0)):
        return True, f"revealed the overlay and tapped '{q}'"
    return False, f"reveal_and_tap('{q}') failed: {b.last_error or 'TARGET_NOT_ON_HUD'}"


@_action("type_text", sweep=True, prewait=True)
def _do_type_text(b, args, subs):
    """Type into a field; on a miss clear an overlay, find the field again and type once more."""
    q, text = args["query"], args.get("text", "")
    # `type` / `container` tell apart fields that share an id
    xtra = {k: args[k] for k in ("target", "focused", "type", "container") if args.get(k)}
    if args.get("_prewait_found"):
        xtra["timeout"] = 2   # the loop already waited for this field
    ok, note = b.type(q, text, xtra)
    if not ok:
        if "NOT_FOCUSED" in note:
            # The field is there but did not take focus: something lies on top of it.
            _clear_overlays(b, rounds=1)
        # Wait through the field resolver: a plain find does not match placeholders.
        fscope = {k: args[k] for k in ("type", "index", "container") if args.get(k)}
        if xtra.get("focused") or not _wait_present(b, q, timeout=8, scope=fscope, field=True):
            return False, f"type_text field '{q}' not found ({b.last_error or ''}; after the pre-wait + field re-check)"
        ok, note = b.type(q, text, xtra)
    return ok, note


@_action("scroll", sweep=True)
def _do_scroll(b, args, subs):
    """One swipe in the recorded direction."""
    if not b.scroll(args["direction"]):
        return False, f"scroll {args['direction']} failed: {b.last_error or 'unknown'}"
    time.sleep(0.8)
    return True, f"scroll {args['direction']}"


@_action("scroll_to", sweep=True)
def _do_scroll_to(b, args, subs):
    """Scroll until the query is on screen; one overlay sweep and a retry on a miss."""
    q = args.get("query", "")
    if b.scroll_to(q):
        return True, f"scroll_to('{q}')"
    _clear_overlays(b, rounds=1)                 # a sheet may be eating the swipes
    if b.scroll_to(q):
        return True, f"scroll_to('{q}') (after an overlay sweep)"
    return False, f"scroll_to('{q}') could not bring it into view"


@_action("drag", sweep=True)
def _do_drag(b, args, subs):
    """A recorded drag from one point to another."""
    if not b.drag(args["x1"], args["y1"], args["x2"], args["y2"], args.get("duration", 0.6)):
        return False, f"drag failed: {b.last_error or 'unknown'}"
    time.sleep(0.8)
    return True, "drag"


@_action("set_picker")
def _do_set_picker(b, args, subs):
    """Set a picker's wheels; a redacted date of birth becomes a fixed adult date."""
    vals = args.get("values")
    if vals == "{{BIRTHDAY}}" or not isinstance(vals, list):
        vals = ["January", "1", "2000"]          # the real date was redacted at record time
    return b.set_picker(vals)


@_action("expect", prewait=True)
def _do_expect(b, args, subs):
    """A state check (selected / value / label) or a presence check (on screen / gone), each given time to settle."""
    scope = {k: args[k] for k in ("type", "container", "index") if args.get(k)}
    if "selected" in args or "value" in args or "label" in args:
        return _expect_state(b, args, scope)
    return _expect_presence(b, args, scope)


def _expect_state(b, args, scope):
    """Poll the element until it shows every state the step asserts (selected / value / label)."""
    q = args.get("query", "")
    tgt = args.get("target", "")
    # Poll: an element often renders before its text or state arrives.
    deadline, swept = time.time() + 10, False
    while True:
        r = b.find_state(q, tgt, scope=scope)
        if unreadable(r):
            return True, f"expect '{q}': indeterminate (screen unreadable), not counted"
        fail = _state_mismatch(q, r, args)
        if not fail:
            state = ", ".join(f"{k}={args[k]!r}" for k in ("selected", "value", "label") if k in args)
            return True, f"expect ok: '{q}' ({state})"
        if time.time() >= deadline:
            if not swept:
                # A popup may be covering it: sweep once and give it one more, shorter window.
                _clear_overlays(b, rounds=1)
                swept, deadline = True, time.time() + (5 if args.get("_prewaited") else 10)
                continue
            return False, fail
        time.sleep(0.3)


def _state_mismatch(q, r, args):
    """The 'expect failed' note for the first asserted state element `r` does not show, else ''.
    `selected` is read with mint_guards.toggle_state, the same rule the mint's expect used."""
    if not r.get("found"):
        return f"expect failed: '{q}' not found (state assertion)"
    for key in ("selected", "value", "label"):
        if key not in args:
            continue
        want, got = args[key], r.get(key)
        if key in ("value", "label"):
            want, got = str(want), str(got or "")
            ok = want.lower() in got.lower()
        else:
            got = toggle_state(r)
            ok = bool(want) is got
        if not ok:
            return f"expect failed: '{q}' {key}={got!r}, expected {want!r}"
    return ""


def _expect_presence(b, args, scope):
    """Check the element is on screen (should_exist true) or gone (false), giving it time to appear or leave."""
    q, should = args.get("query", ""), args.get("should_exist", True)
    tgt = args.get("target", "")
    # For an absence check, an element that exists but is off screen counts as gone.
    present = b.present(q, visible_only=not should, target=tgt, scope=scope)
    if present != should:
        _clear_overlays(b, rounds=1)
        present = b.present(q, visible_only=not should, target=tgt, scope=scope)
    if not present and should and not args.get("_prewaited"):
        present = _wait_present(b, q, timeout=10, target=tgt, scope=scope)
    # A landmark may be below the fold. Never scroll to "confirm" an absence.
    if not present and should and b.scroll_to(q):
        present = b.present(q, target=tgt, scope=scope)
    if present and not should:
        # a closing animation may still be running
        end_abs = time.monotonic() + 5
        while present and time.monotonic() < end_abs:
            time.sleep(0.5)
            present = b.present(q, visible_only=True, target=tgt, scope=scope)
    if present != should:
        return False, f"expect failed: '{q}' should be {'present' if should else 'absent'} — intent not met"
    return True, f"expect ok: '{q}'"


@_action("expect_delta", prewait=True)
def _do_expect_delta(b, args, subs):
    """Check a count moved by the expected delta from the value captured earlier."""
    q, var, delta = args.get("query", ""), args.get("baseline", ""), float(args.get("delta", 1))
    # The visible list first (it cannot match a screen behind this one); /find reaches past its 250-element cap.
    near = args.get("near", "")
    els = b._post("/describe", {"max": 250, "includeCells": True,
                                "includeText": True}).get("elements") or []
    el = pick_element(q, els, near)
    if el is None and not near:
        r = b.find_state(q)
        if unreadable(r):
            return True, f"expect_delta '{q}': screen unreadable — not counted"
        if r.get("found") is True:
            el = r
    if el is None:
        return False, (f"expect_delta failed: '{q}' not on screen"
                       + (f" near '{near}' (the anchored row scrolled away)" if near else ""))
    before_text, live_text = subs.get("{{" + var.strip("{}") + "}}"), text_of(el, els)
    if delta == 0 and before_text and str(before_text).strip() in texts_of(el, els):
        return True, f"expect_delta ok: '{q}' unchanged ({live_text!r})"
    before, after = parse_count(before_text), count_from(el, els)
    if before is None or after is None:
        return True, (f"expect_delta '{q}': could not read a number "
                      f"(baseline={before_text!r}, now={live_text!r}) — not counted")
    if abs((before + delta) - after) >= 1e-9:
        return False, (f"expect_delta failed: '{q}' {before:g} {delta:+g} -> "
                       f"expected {before + delta:g}, got {after:g}")
    return True, f"expect_delta ok: '{q}' {before:g} {delta:+g} = {after:g}"


@_action("capture", prewait=True)
def _do_capture(b, args, subs):
    """Read a live value (an attribute, or a count) off the screen into {{VAR}} for the later steps; polls up
    to 10 s for it."""
    q, attr, var = args.get("query", ""), args.get("attr", "label"), args.get("as", "")
    cscope = {k: args[k] for k in ("index", "container", "contains") if k in args}
    if not var:
        return False, "capture: no target variable name recorded"
    # Poll: a cell can render before its text arrives.
    deadline = time.time() + 10
    while True:
        if attr == "count":
            val, why = _read_count(b, q, var)
        else:
            val, why = _read_attr(b, q, attr, cscope, var)
        if val:
            subs["{{" + var + "}}"] = val
            return True, f"captured {{{{{var}}}}} = '{val}'" + (" (count)" if attr == "count" else "")
        if time.time() >= deadline:
            return False, why
        time.sleep(0.3)


def _read_count(b, q, var):
    """One reading of the count on `q`: (its text, '') or ('', why it cannot bind)."""
    r = b.find_state(q)
    el = r if r.get("found") is True else None
    els = []
    if el is not None and parse_count(el.get("label")) is None \
            and parse_count(el.get("value")) is None:
        els = b._post("/describe", {"max": 250, "includeCells": True,
                                    "includeText": True}).get("elements") or []
    val = text_of(el, els) if el else ""
    if val:
        return val, ""
    return "", f"capture('{q}'): no count text found — cannot bind {{{{{var}}}}}"


def _read_attr(b, q, attr, cscope, var):
    """One reading of `attr` on `q`: (its text, '') or ('', why it cannot bind)."""
    r = b.find_state(q, scope=cscope)
    if unreadable(r):
        return "", f"capture('{q}'): screen unreadable — cannot bind {{{{{var}}}}}"
    if r.get("found") is not True:
        return "", f"capture('{q}'): element not found — cannot bind {{{{{var}}}}}"
    val = str(r.get(attr) or "").strip()
    if val:
        return val, ""
    return "", f"capture('{q}'): {attr} is empty — cannot bind {{{{{var}}}}}"


@_action("ensure_selected", prewait=True)
def _do_ensure_selected(b, args, subs):
    """Bring a toggle to the wanted on/off state: read it, tap only on a mismatch, read it again."""
    q, want = args.get("query", ""), bool(args.get("selected", True))
    r = b.find_state(q)
    if unreadable(r):
        return False, f"ensure_selected('{q}'): screen unreadable"
    if r.get("found") is not True:
        return False, f"ensure_selected('{q}'): element not found"
    was = toggle_state(r)
    if was == want:
        return True, f"ensure_selected('{q}'): already {want} — no tap"
    if not b.tap_query(q):
        return False, f"ensure_selected('{q}'): tap failed: {b.last_error or 'unknown'}"
    time.sleep(1.0)
    after = b.find_state(q)
    now = toggle_state(after)
    if now != want:
        return False, (f"ensure_selected('{q}'): tapped but state={now}, wanted {want} "
                       f"(value={after.get('value')!r}, selected={after.get('selected')!r})")
    return True, f"ensure_selected('{q}'): {was} -> {now}"


def replay_action(b, tool, args, subs):
    """Execute one journaled decision via live re-resolution through the backend. Returns (ok, note)."""
    # Every string arg can hold a placeholder; set_picker handles {{BIRTHDAY}} itself.
    args = {k: (sub_text(v, subs) if isinstance(v, str) and k != "values" else v)
            for k, v in (args or {}).items()}
    handler = _ACTIONS.get(tool)
    if handler is None:
        return False, f"unknown tool {tool} — no replay handler"
    return handler(b, args, subs)


PRE_SWEEP_TOOLS = frozenset(t for t, h in _ACTIONS.items() if h.sweep)
PREWAIT_TOOLS = frozenset(t for t, h in _ACTIONS.items() if h.prewait)


def _write_session_record(spec, test_case, dt, executed, overall="pass", error=""):
    """Write a session record (mode:replay) + regenerate the report, so a replayed test shows up in
    emailable-report.html alongside model runs — a pass, or a `diverged(no-rescue)` run reported as a fail."""
    tag = test_case + os.environ.get("SESSION_TAG", "")
    now = time.time()
    device = os.environ.get("CL_DEVICE_LABEL") or os.environ.get("CL_UDID") or "(default)"
    phone2 = second_device_env() if spec.get("second_device") else None
    if phone2:
        device += f" + {phone2['CL_DEVICE_LABEL']}"
    rec = {"test_case": tag, "title": spec.get("title", ""), "overall": overall, "mode": "replay",
           **({"error": error} if error else {}),
           "seconds": round(dt, 1), "order": int(os.environ.get("SESSION_ORDER", "0")),
           "turns": 0, "cost": 0.0, "model": "replay ($0)",
           "device": device,
           "started": round(now - dt, 3), "finished": round(now, 3),
           "steps": [{"n": e.get("seq", i + 1), "verdict": "pass" if e.get("ok") else "fail", "note": e["note"]}
                     for i, e in enumerate(executed)]}
    try:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        (SESSION_DIR / f"{tag}.json").write_text(json.dumps(rec, indent=2))
        if os.environ.get("CL_SKIP_REPORT") != "1":   # run_suite writes it once at the end
            subprocess.run(["python3", "base/report_ai.py"], cwd=str(REPO), timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("session record/report failed:", e)


def load_journal(test_case, expected_sha):
    """Return (actions, header) for the keyed journal, or (None, reason) if unusable/stale."""
    live = journal_path(test_case, STEPS_FILE)
    # A candidate (a healed route) is replayed instead of the live journal until it is proven or rejected.
    cand = _candidate_path(live)
    path, is_candidate = live, False
    try:
        if cand.exists() and cand.read_text().strip():
            chead = json.loads(cand.read_text().splitlines()[0])
            if chead.get("spec_sha") == expected_sha:
                path, is_candidate = cand, True
            else:
                cand.unlink(missing_ok=True)
                print(f"     discarded a stale candidate for '{test_case}' ({chead.get('spec_sha')} != {expected_sha})")
    except (OSError, ValueError) as e:
        print(f"     ignoring an unreadable candidate for '{test_case}': {e}")
    if not path.exists() or not path.read_text().strip():
        return None, f"no journal for '{test_case}'"
    lines = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    header = lines[0] if lines and lines[0].get("v") == 2 else {}
    actions = [l for l in lines if l.get("tool")]
    if header.get("spec_sha") and expected_sha and header["spec_sha"] != expected_sha:
        return None, f"spec changed (journal {header['spec_sha']} != spec {expected_sha}) — cache invalid"
    header = dict(header, _candidate=str(cand) if is_candidate else "")
    return actions, header


def _candidate_path(live):
    return live.parent / ".candidates" / live.name


def _remint_marker(live):
    return live.parent / ".candidates" / f"{live.stem}.remint_needed"


DIVERGENCE_CODES = (
    "NO_MATCH", "OFF_SCREEN", "COVERED", "CLICK_FAILED", "UNEXPECTED_ALERT", "NOT_FOUND", "TYPE_MISMATCH",
    "TYPE_DEADLINE", "NOT_FOCUSED", "NO_FIELD", "FIELD_GONE", "SECURE_LEN_MISMATCH", "TOO_LATE",
    "ANCHOR_NOT_VISIBLE", "NO_ANCHOR_MATCH", "TARGET_NOT_ON_HUD", "NO_PICKER", "NO_NAV_BACK", "NO_APP",
    "timeout", "busy", "unreadable", "exception", "selected=", "does not contain",
    "should be absent", "should be present", "not on screen",
)
TRANSIENT_CODES = ("timeout", "busy", "unreadable", "OFF_SCREEN", "COVERED", "CLICK_FAILED", "UNEXPECTED_ALERT",
                   "TYPE_DEADLINE", "TOO_LATE", "exception")


def _divergence_code(note):
    return next((c for c in DIVERGENCE_CODES if c in note), "other")


def _bucket_of(note, swallowed_retries=0, busy=False):
    """'transient' when the server could not read or answer, a touch was refused, an unknown system dialog was in
    front, the target was off screen or covered, or a swallowed tap was re-issued; 'drift' otherwise."""
    if not note:
        return "none"
    retapped = "re-issuing" in note or "re-tapped" in note
    if busy or swallowed_retries or retapped or _divergence_code(note) in TRANSIENT_CODES:
        return "transient"
    return "drift"


# The server presses whatever the return key currently is, so there is nothing to wait for.
RETURN_KEY_QUERIES = ("return", "enter")


def _prewait_target(a, subs):
    """(query, scope, target, field) the loop should wait for before running action `a`, or None.
    Skips: optional / conditional-dismiss taps (their absence is the point), focused typing (no field),
    absence expects, and system-sheet expects (another process's tree — expect's own path handles them)."""
    args = a.get("args") or {}
    q = args.get("query") or ""
    if a["tool"] not in PREWAIT_TOOLS or not q:
        return None
    if a["tool"] == "tap_element" and (args.get("optional") or _is_conditional_dismiss(q) or q.lower() in RETURN_KEY_QUERIES):
        return None
    if a["tool"] == "type_text" and args.get("focused"):
        return None
    if a["tool"] == "expect" and (args.get("should_exist") is False or args.get("target")):
        return None
    scope = {k: args[k] for k in ("type", "container", "index") if args.get(k)}
    return sub_text(q, subs), scope, args.get("target", ""), a["tool"] == "type_text"


EVIDENCE_DIR = REPO / "output/results/divergences"


def _trace_after(b, test_case, seq):
    """With CL_TRACE_AFTER="9,13" (journal seqs), save 8 screenshots one second apart after those actions into
    output/results/trace/, to see what the screen did between an action and the next check."""
    want = {x.strip() for x in os.environ.get("CL_TRACE_AFTER", "").split(",") if x.strip()}
    if str(seq) not in want or not getattr(b, "base", None):
        return
    out = REPO / "output/results/trace" / f"{test_case}_{time.strftime('%H-%M-%S')}_seq{seq}"
    out.mkdir(parents=True, exist_ok=True)
    for n in range(8):
        try:
            with urllib.request.urlopen(b.base + "/screenshot", timeout=10) as r:
                (out / f"{n:02d}.png").write_bytes(r.read())
        except OSError as e:
            (out / f"{n:02d}.err").write_text(repr(e))
        time.sleep(1)
    print(f"   trace -> {out.relative_to(REPO)}")


def _save_divergence_evidence(b, test_case, executed, note, log_offset):
    """What the screen looked like when the replay diverged, so a failure explains itself instead of being
    reconstructed from logs: a screenshot (JPEG, CL_SHOT_PX), the element tree, and this test's part of the
    server log. Read-only — taken before the app is terminated. Only the newest CL_DIVERGENCE_KEEP folders are
    kept (default 100, ~20 MB); 0 turns it off. Returns the folder, or "" when nothing was saved."""
    keep = int(os.environ.get("CL_DIVERGENCE_KEEP", "100"))
    if keep <= 0:
        return ""
    try:
        from PIL import Image   # only needed here, and only when a replay diverges
        step = len(executed)
        seq = executed[-1].get("seq", "") if executed else ""
        folder = EVIDENCE_DIR / f"{time.strftime('%Y-%m-%dT%H-%M-%S')}_{test_case}_step{step}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "divergence.txt").write_text(f"{test_case} step {step} (journal seq {seq}): {note}\n")
        try:
            png, tree = b.evidence()
        except Exception as e:
            png, tree = b"", {"error": f"{type(e).__name__}: {e}"}
        try:
            img = Image.open(io.BytesIO(png)).convert("RGB")
            px = int(os.environ.get("CL_SHOT_PX", "800"))
            img.thumbnail((px, px))
            img.save(folder / "screen.jpg", quality=80)
        except Exception as e:
            (folder / "screen-error.txt").write_text(f"{type(e).__name__}: {png[:300]!r}\n")
        (folder / "describe.json").write_text(json.dumps(tree, indent=1, ensure_ascii=False))
        log = b.server_log()
        if log.exists():
            with log.open("rb") as src:
                src.seek(log_offset if log_offset <= log.stat().st_size else 0)
                (folder / "server.log").write_bytes(src.read())
        for old in sorted(p for p in EVIDENCE_DIR.iterdir() if p.is_dir())[:-keep]:
            shutil.rmtree(old, ignore_errors=True)
        return str(folder.relative_to(REPO))
    except Exception as e:
        print(f"    (divergence evidence not saved: {e})")
        return ""


def _log_divergence(test_case, result, executed, swallowed_retries):
    """One row per replay in output/results/divergences.csv, clean replays included (bucket `none`)."""
    try:
        path = REPO / "output/results/divergences.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        note = result.get("diverged") or ""
        last = executed[-1] if (executed and note) else {}
        outcome = result.get("overall", "")
        if result.get("candidate"):
            outcome += f"+candidate-{result['candidate']}"
        row = {
            "time": datetime.datetime.now().isoformat(timespec="seconds"),
            "test_case": test_case,
            "udid": os.environ.get("CL_UDID", ""),
            "seq": last.get("seq", ""),
            "tool": last.get("tool", ""),
            "note": note[:160],
            "code": _divergence_code(note) if note else "",
            "bucket": result.get("bucket") or _bucket_of(note, swallowed_retries) or "none",
            "outcome": outcome,
            "actions_executed": result.get("actions_executed", ""),
            "actions_total": result.get("actions_total", ""),
            "healed": str((result.get("fallback") or {}).get("journal_healed", "")),
        }
        with path.open("a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row))
            if new:
                writer.writeheader()
            writer.writerow(row)
    except OSError as e:
        print(f"    (divergences.csv not written: {e})")


@dataclasses.dataclass
class ReplayRun:
    """One replay of a journal: the backends, the actions, and what has run so far."""
    test_case: str
    actions: list
    subs: dict
    b: object
    b2: object = None
    phone2: dict = None
    started: float = dataclasses.field(default_factory=time.monotonic)
    executed: list = dataclasses.field(default_factory=list)
    retap_at: int = None   # index of the last re-issued tap (a tap is re-issued at most once)

    def elapsed(self):
        return time.monotonic() - self.started

    def terminate_all(self):
        self.b.terminate()
        if self.b2:
            self.b2.terminate()


def step_args(a, prewaited=False, prewait_found=False):
    """The args a handler gets for journal row `a`: the recorded args plus the mint-time fingerprint and, when the
    loop already waited for the target, the flags that let the handler skip its own wait."""
    args = a.get("args", {})
    if a.get("fp"):
        args = dict(args, _fp=a["fp"])
    if prewaited:
        args = dict(args, _prewaited=True, _prewait_found=prewait_found)
    return args


def wait_for_target(run, i, a, b):
    """Wait for the screen the last action should have opened. Returns (waited, found)."""
    target = _prewait_target(a, run.subs)
    if not target:
        return False, False
    query, scope, server_target, field_target = target
    started = time.monotonic()
    found = _wait_present(b, query, timeout=15, scope=scope, target=server_target, field=field_target,
                          sweep_after=3.0)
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
    prev_query = prev.get("args", {}).get("query", "")
    if (prev["tool"] != "tap_element" or not run.executed[-1]["ok"] or run.retap_at == i - 1
            or not prev_query or prev_query == (a.get("args") or {}).get("query")
            or prev.get("device") != a.get("device")):
        return None
    if not b.present(prev_query, target=prev.get("args", {}).get("target", "")):
        return None     # the screen changed, so the tap landed
    print(f"  [{i}/{len(run.actions)}] {a['tool']} -> {note}\n"
          f"     '{prev_query}' is still on screen — its tap was swallowed; re-tapping once and retrying")
    ok_prev, _ = replay_action(b, prev["tool"], step_args(prev), run.subs)
    if not ok_prev:
        return None
    ok, note = replay_action(b, a["tool"], step_args(a), run.subs)
    if not ok:
        return False, note
    run.retap_at = i - 1
    return True, f"{note} (after re-issuing the swallowed tap)"


def run_step(run, i, a, b):
    """Run journal row `i` on backend `b`. Returns (ok, note)."""
    if a["tool"] in PRE_SWEEP_TOOLS:
        _pre_action_sweep(b, a, run.subs)
    waited, found = wait_for_target(run, i, a, b)
    args = step_args(a, waited, found)
    ok, note = replay_action(b, a["tool"], args, run.subs)
    if not ok and a["tool"] in ("scroll_to", "capture", "expect_delta", "ensure_selected"):
        # these tools have no retry of their own
        _clear_overlays(b, rounds=1)
        ok, note = replay_action(b, a["tool"], step_args(a), run.subs)
        if ok:
            note = f"{note} (after an overlay sweep + retry)"
    if not ok:
        retried = retap_swallowed(run, i, a, b, note)
        if retried:
            ok, note = retried
    if ok and a["tool"] in ("tap_element", "tap_anchored", "reveal_and_tap", "tap_coords") \
            and i < len(run.actions) and not _prewait_target(run.actions[i], run.subs):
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
    run.retap_at = None
    run.executed = []
    _PRESWEPT.clear()
    with ExitStack() as keepalive:
        if run.phone2:
            # keep the waiting phone's server from idling out and closing the app
            keepalive.enter_context(Heartbeat(url=run.b.base))
            keepalive.enter_context(Heartbeat(url=run.b2.base))
        for i, a in enumerate(run.actions, 1):
            try:
                ok, note = run_row(run, i, a)
            except Exception as e:
                # a transient divergence, not an aborted run: the record and teardown still happen
                ok, note = False, f"exception during {a['tool']}: {type(e).__name__}: {str(e)[:120]}"
            run.executed.append({"seq": a.get("seq", i), "tool": a["tool"], "ok": ok, "note": note})
            print(f"  [{i}/{len(run.actions)}] {a['tool']} -> {note}")
            _trace_after(run.b2 if a.get("device") == 2 else run.b, run.test_case, a.get("seq", i))
            if not ok:
                return note
    return None


def classify(run, diverged):
    """transient / drift / none for this run's divergence. Only a re-tap right before it makes it transient."""
    swallowed = 1 if (diverged and run.retap_at is not None and run.retap_at >= len(run.executed) - 1) else 0
    busy = False
    if diverged:
        try:
            busy = run.b.main_busy()
        except DEVICE_ERRORS:
            busy = False
    return _bucket_of(diverged, swallowed, busy=busy)


def prove_candidate(run, spec, sha, candidate, diverged, bucket):
    """Settle a candidate journal after its replay. Returns (diverged, bucket, state) — when the candidate is
    rejected the live journal is replayed at once, and its result replaces the candidate's."""
    live = journal_path(run.test_case, STEPS_FILE)
    if diverged is None:
        Path(candidate).replace(live)
        _remint_marker(live).unlink(missing_ok=True)
        print(f"     candidate proven at $0 -> promoted to journals/{PLATFORM}/{live.parent.name}/{live.name}")
        return diverged, bucket, "promoted"
    if bucket == "transient":
        print(f"     candidate kept — this divergence is transient ({diverged[:80]}); it is proven again on the next run")
        return diverged, bucket, "kept"
    Path(candidate).unlink(missing_ok=True)
    _remint_marker(live).parent.mkdir(parents=True, exist_ok=True)
    _remint_marker(live).write_text(f"candidate rejected {time.strftime('%Y-%m-%d %H:%M')}: {diverged}\n")
    print(f"!! candidate rejected — it diverged too ({diverged[:100]}); the live journal is unchanged and the test\n"
          f"   is flagged for a fresh re-mint (no further heals): python3 qa.py execute-remint {run.test_case}")
    live_actions, _ = load_journal(run.test_case, sha)
    if not live_actions:
        return diverged, bucket, "rejected"
    if (spec.get("account") or {}).get("mode") == "register":
        # the candidate already signed up with this run's address
        os.environ["CL_REGISTER_EMAIL"] = gen_reg_email()
        run.subs = make_subs(spec)
    print(f"     replaying the live journal for '{run.test_case}' now ({len(live_actions)} actions, $0) ...")
    run.actions = live_actions
    diverged = play(run)
    if diverged is None:
        _remint_marker(live).unlink(missing_ok=True)
        print(f"     live journal passed — the bad heal is gone and {run.test_case} needs no re-mint")
    return diverged, classify(run, diverged), "rejected-live-" + ("pass" if diverged is None else "diverged")


def hand_off(run, result, diverged, bucket):
    """Decide what a finished replay leads to and record it in `result["overall"]`."""
    if diverged is None:
        if not FLOW_CALL:
            run.terminate_all()
        result["overall"] = "pass(replay)"
    elif os.environ.get("CL_NO_RESCUE") == "1":
        run.terminate_all()
        result["overall"] = "diverged(no-rescue)"
    elif run.phone2:
        # a resume cannot pick up two phones, so a two-phone test is minted again
        run.terminate_all()
        result["fallback"] = fallback_to_model(f"two-phone replay diverged: {diverged}", run.test_case)
        result["overall"] = "fell-back-to-model"
    else:
        run.b.close()    # leave the app where it is for the resumed model run
        prefix = run.actions[:max(0, len(run.executed) - 1)]
        # two phones rescuing the same flow would share its recording and logs, so a flow rescue takes a lock
        rescue_lock = None
        if FLOW_CALL:
            lock_path = REPO / "output" / f".flowrescue_{PLATFORM}_{run.test_case}.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            rescue_lock = open(lock_path, "a+")
            fcntl.flock(rescue_lock, fcntl.LOCK_EX)
        try:
            fallback = resume_handoff(diverged, prefix, run.test_case, bucket=bucket)
        finally:
            if rescue_lock:
                rescue_lock.close()
        result["fallback"] = fallback
        result["overall"] = "resumed-via-model" if fallback.get("model_overall") == "pass" else "fell-back-to-model"


def write_result(run, spec, result, diverged):
    result.setdefault("seconds", round(run.elapsed(), 1))
    result.setdefault("actions_executed", len(run.executed))
    result.setdefault("diverged", diverged)
    result.setdefault("executed", run.executed)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2))
    _log_divergence(run.test_case, result, run.executed, 1 if run.retap_at is not None else 0)
    if FLOW_CALL:
        return
    if result.get("overall") == "pass(replay)":
        _write_session_record(spec, run.test_case, result["seconds"], run.executed)
    elif result.get("overall") == "diverged(no-rescue)":
        _write_session_record(spec, run.test_case, result["seconds"], run.executed, overall="fail",
                              error=f"diverged (no rescue): {diverged}")


def write_early_result(result):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2))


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


def main():
    if not ensure_native_server():
        print("!! aborting replay: device server unavailable.")
        sys.exit(2)
    spec = json.loads(STEPS_FILE.read_text())
    test_case = spec.get("test_case", STEPS_FILE.stem)
    sha = runner.spec_sha(STEPS_FILE)
    if not FLOW_CALL:
        flows_ok, why = ensure_flows(spec)
        if not flows_ok:
            print(f"!! replay: {why}")
            write_early_result({"mode": "replay", "overall": "error", "error": why})
            _write_session_record(spec, test_case, 0, [], overall="fail", error=why)
            return
    phone2 = second_phone(spec)
    actions, info = load_journal(test_case, sha)
    if actions is None and FLOW_CALL and os.environ.get("CL_NO_RESCUE") == "1":
        print(f"replay: {info} — a flow called at mint must already be minted: qa execute-test {test_case}")
        write_early_result({"mode": "replay", "overall": "no-journal", "reason": info})
        return
    if actions is None:
        print(f"replay: {info} -> cold model run")
        write_early_result({"mode": "replay", "overall": "fell-back-to-model", "reason": info,
                            "fallback": fallback_to_model(info, test_case)})
        return

    candidate = info.get("_candidate") if isinstance(info, dict) else ""
    if candidate:
        print(f"replaying the candidate journal for '{test_case}' (a heal from an earlier run, proven on this run) ...")
    print(f"replaying {len(actions)} journaled actions for '{test_case}' [{PLATFORM}] (no model, $0) ...")
    backend = AndroidBackend if PLATFORM == "android" else IOSBackend
    run = ReplayRun(test_case, actions, make_subs(spec), backend())
    if phone2:
        with device_env(phone2):
            run.b2 = backend()
        run.phone2 = phone2
    log = run.b.server_log()
    log_offset = log.stat().st_size if log.exists() else 0
    result = {"mode": "replay", "test_case": test_case, "backend": "native", "actions_total": len(actions),
              "model_tokens": 0, "approx_cost_usd": 0.0}
    diverged = None
    try:
        diverged = play(run)
        bucket = classify(run, diverged)
        state = ""
        if candidate:
            diverged, bucket, state = prove_candidate(run, spec, sha, candidate, diverged, bucket)
        result.update({"bucket": bucket, **({"candidate": state} if state else {}), "seconds": round(run.elapsed(), 1),
                       "actions_total": len(run.actions), "actions_executed": len(run.executed),
                       "diverged": diverged, "executed": run.executed})
        if diverged is not None:
            result["evidence"] = _save_divergence_evidence(run.b, test_case, run.executed, diverged, log_offset)
            if result["evidence"]:
                print(f"   divergence evidence -> {result['evidence']}")
        hand_off(run, result, diverged, bucket)
    except Exception as e:
        # still leave a record and a terminated app
        result["overall"] = result.get("overall") or "error"
        result["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        print(f"!! replay error: {result['error']}")
        run.terminate_all()
    finally:
        write_result(run, spec, result, diverged)
    print(f"\n==== REPLAY {result.get('overall')} in {result.get('seconds')}s, $0 model -> {OUT}")


if __name__ == "__main__":
    main()
