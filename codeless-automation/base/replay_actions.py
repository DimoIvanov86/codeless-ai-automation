"""What one journal row does at replay: a handler per journaled tool, the popup sweep before a touch, and the wait
and overlay helpers the handlers share.

replay_ai.py plays the rows. It calls everything here as replay_actions.<name>, never by a name imported from here,
so a test that patches a handler patches it where it is looked up. This module must not import replay_ai, which is
run as a script.
"""
import os
import time

from ai_config import BUNDLE_ID, DEVICE_ERRORS, PLATFORM
from accounts import resolve_account, resolve_second_account
from device_ops import run_flow
from ios_replay import unreadable
from journal import (parse_count, count_from, text_of, texts_of, pick_element, credential_subs, sub_text)
from mint_guards import toggle_state
from overlays import (INAPP_OVERLAYS as _INAPP_OVERLAYS, LATE_CONDITIONAL_DISMISSES as _LATE_DISMISSES,
                      PRE_ACTION_DISMISSES, SHARED_WITH_REQUIRED_TAPS, belongs_to_overlay,
                      is_conditional_dismiss as _is_conditional_dismiss)

_PRESWEPT = set()   # close buttons the pre-action sweep already tapped in this pass over the journal


def forget_swept_dismisses():
    """Called when a pass over a journal starts: a close the sweep tapped in an earlier pass must not excuse a
    missing tap in this one."""
    _PRESWEPT.clear()


def pre_action_sweep(b, a, subs):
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


def clear_overlays(b, rounds=3):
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
            if anchor in live and _dismiss_overlay(b, anchor, kind, arg):
                did += 1
        dismissed += did
        if did == 0:
            break
    return dismissed


def _dismiss_overlay(b, anchor, kind, arg):
    """Tap what closes one popup the sweep found up. True if it tapped."""
    try:
        if kind == "tap_element":
            if not b.tap_query(arg):
                return False
            print(f"    (overlay sweep: '{anchor}' was up — tapped '{arg}')")
        else:
            b.tap_recorded(arg[0], arg[1], space=arg[2] if len(arg) > 2 else "")
            print(f"    (overlay sweep: '{anchor}' was up — tapped {arg})")
        time.sleep(0.8)
        return True
    except Exception as e:  # noqa: BLE001 — one failed close must not stop the sweep
        print(f"    (overlay sweep: closing '{anchor}' failed — {type(e).__name__}: {str(e)[:120]})")
        return False


def wait_present(b, lookup, timeout=20, sweep_after=0.0):
    """Poll until the element is on screen, clearing an alert or a popup once along the way. `lookup` is
    (query, scope, target, field), the shape prewait_target returns; `field` resolves it the way type_text does.
    `sweep_after` delays that one sweep, so a merely late target does not pay for it."""
    query, scope, target, field = lookup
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
            clear_overlays(b, rounds=1)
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
    clear_overlays(b)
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
    clear_overlays(b, rounds=1)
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
    clear_overlays(b, rounds=1)      # nothing was touched (a touch that may have landed raised instead)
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
            clear_overlays(b, rounds=1)
        # Wait through the field resolver: a plain find does not match placeholders.
        fscope = {k: args[k] for k in ("type", "index", "container") if args.get(k)}
        if xtra.get("focused") or not wait_present(b, (q, fscope, "", True), timeout=8):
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
    clear_overlays(b, rounds=1)                 # a sheet may be eating the swipes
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
                clear_overlays(b, rounds=1)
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
        clear_overlays(b, rounds=1)
        present = b.present(q, visible_only=not should, target=tgt, scope=scope)
    if not present and should and not args.get("_prewaited"):
        present = wait_present(b, (q, scope, tgt, False), timeout=10)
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


# The server presses whatever the return key currently is, so there is nothing to wait for.
RETURN_KEY_QUERIES = ("return", "enter")


def prewait_target(a, subs):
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
