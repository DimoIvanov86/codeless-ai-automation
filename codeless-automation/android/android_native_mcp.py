#!/usr/bin/env python3
"""MCP device tools for Android, over the UiAutomator2 server through android_device.py.

The same tools as ios_native_mcp.py, so the prompt, journals and replay work on both platforms; the shared checks
live in base/mint_guards.py. Coordinates are device pixels where iOS uses points."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "base"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog  # noqa: E402
import mcp_common as common  # noqa: E402
import mint_guards as guards  # noqa: E402
import overlays  # noqa: E402
from android_device import AndroidDevice, APP_PACKAGE, SHARED_COMPONENT_IDS  # noqa: E402
from ai_config import DEVICE_ERRORS  # noqa: E402
from device_ops import native_clean_install, run_flow as run_shared_flow  # noqa: E402
from journal import (record_action, log_step, log_assert, text_of, pick_element,  # noqa: E402
                     refuse_unchecked_pass, flows_already_run, is_touch, lost_touch, mint_touch_answer,
                     note_mint_fault, restart_fault)

_DEVICE = {}


def _device():
    if "d" not in _DEVICE:
        _DEVICE["d"] = AndroidDevice()
    return _DEVICE["d"]


def _recover_server():
    """Bring the UiAutomator2 server back up with android_up.sh. The app keeps running, so its session survives."""
    try:
        r = subprocess.run(["bash", str(_REPO / "android/android_up.sh"), "up"], cwd=str(_REPO),
                           capture_output=True, text=True, errors="replace", timeout=120)
        if r.returncode:
            note_mint_fault(restart_fault(r))
    except (OSError, subprocess.TimeoutExpired) as e:
        note_mint_fault(f"the server could not be brought back — {type(e).__name__}: {e}")


def _looks_like_id(text):
    """A full resource id, a catalog name, or an id on screen right now ('btn_next'). Usernames look like ids too,
    so only the live tree or the catalog tells them apart."""
    if ":id/" in text or catalog.lookup(text, limit=1):
        return True
    return " " not in text and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", text) is not None \
        and text in _live_resource_ids()


def _live_resource_ids():
    """The resource ids on screen now (short form); empty when the tree cannot be read, so the guard refuses."""
    try:
        return {n.id for n in _device().screen().nodes if n.id}
    except DEVICE_ERRORS:
        return set()


def _shared_field_refusal(query, container, type_):
    """Refuse a field named only by an id every text field shares (app.json android.shared_field_ids)."""
    if container or query not in SHARED_COMPONENT_IDS:
        return None
    who = _device().field_identity({"query": query, **({"type": type_} if type_ else {})}) or {}
    ways = []
    if who.get("container"):
        ways.append(f"container='{who['container']}' (keep query='{query}')")
    if who.get("hint"):
        ways.append(f"query='{who['hint']}'" + (", type='secureTextField'" if who.get("password") else ", type='textField'"))
    return (f"Refused: '{query}' is the id the app's shared input component gives every text field, so a replay "
            f"would type into whichever one is on screen. Name this field unambiguously: "
            + (" or ".join(ways) if ways else "by its hint and type") + ".")


def _ambiguous_refusal(tool, query, index, contains, container, type_):
    """Refuse a query that matches several visible elements unless index, contains or container picks one."""
    if index is not None or contains or container:
        return None               # the call already says which one — index=0 included
    hits = _device().matches({"query": query, **({"type": type_} if type_ else {})})
    if len(hits) < 2:
        return None
    listed = "; ".join(f"[{i}] label={h['label'][:30]!r} at ({h['x']},{h['y']})" for i, h in enumerate(hits[:8]))
    return (f"Refused: '{query}' matches {len(hits)} visible elements: {listed}. Say which one: `index=N` "
            f"(0-based, as listed), `contains=true` with a text inside the row you mean, or `container='<id>'` "
            f"of the section it sits in. A plain {tool} would take whichever comes first on the next run.")


def _overlay_anchor_refusal(ids):
    """Refuse a tap on a known overlay itself: it can pass through to the row beneath; use its dismiss."""
    for anchor, kind, dismiss in overlays.INAPP_OVERLAYS:
        if kind == "tap_element" and anchor in ids and dismiss != anchor:
            return (f"Refused: that tap lands on the '{anchor}' overlay, and a tap on it passes through to whatever "
                    f"lies beneath. Close it with tap_element('{dismiss}'), its known dismiss, then act on the screen.")
    return None


def _system_bar_refusal(x, y):
    """Refuse a coordinate tap on the status or navigation bar: it acts on the phone, not the app."""
    bar = _device().system_bar_at(x, y)
    if not bar:
        return None
    return (f"Refused: ({x:g},{y:g}) is on the {bar}; a tap there acts on the phone, not the app. Use `back` for "
            f"Back; otherwise tap a point inside the app, or better, an element by id.")


_ROUTES = {
    "/find": lambda d, b: d.find(b),
    "/tap": lambda d, b: d.tap(b),
    "/type": lambda d, b: d.type(b),
    "/describe": lambda d, b: d.describe(b),
    "/probe": lambda d, b: d.probe(b),
    "/scroll": lambda d, b: d.scroll(b),
    "/scrollTo": lambda d, b: d.scroll_to(b),
    "/drag": lambda d, b: d.drag(b),
    "/permission": lambda d, b: d.permission(wait=float(b.get("wait", 2.0))),
    "/launch": lambda d, b: d.launch(b),
    "/terminate": lambda d, b: d.terminate(),
    "/tapAnchored": lambda d, b: d.tap_anchored(b),
    "/revealAndTap": lambda d, b: d.reveal_and_tap(b),
    "/setPicker": lambda d, b: d.set_picker(b),
    "/back": lambda d, b: d.back(),
}


def _call(path, obj=None, _retry=True):
    """One device operation named like the iOS route it mirrors: expands {{VAR}}s, retries a read once after a
    fault, never re-sends a touch, and reports a miss on a dead app process as a crash."""
    obj = guards.subvars(obj or {})
    if _retry:
        guards.note_request(path)
    device = _device()
    try:
        r = _ROUTES[path](device, obj)
    except DEVICE_ERRORS as e:
        if not _retry:
            raise
        if not device.status_ok():
            _recover_server()
        else:
            time.sleep(2)
        if is_touch(path, obj):
            return mint_touch_answer(path, obj, lost_touch(path, e))
        return _call(path, obj, _retry=False)
    missed = r.get("ok") is False or r.get("found") is False
    targets_app = (obj.get("target") or device.package) == APP_PACKAGE
    if missed and targets_app and path not in ("/launch", "/terminate") and not device.app_running():
        return {"ok": False, "crashed": True, "exception": f"{APP_PACKAGE} is no longer running"}
    return mint_touch_answer(path, obj, r)


def _describe_elements():
    """The element list, capped — for picking among repeated ids and reading a number off a row. Never for
    deciding whether a control exists (use /find)."""
    return _call("/describe", {"max": 250, "includeText": True}).get("elements") or []


def _present(query, target=""):
    """Existence check that reports absent on any failure, so a tap is never marked optional off a bad read."""
    try:
        return _call("/find", {"query": query, **({"target": target} if target else {})}).get("found") is True
    except DEVICE_ERRORS:
        return False


def _pre_action_sweep(query=""):
    """Mint twin of replay's pre-action sweep: close a known popup that is already up before a touch not about it.
    The close is not journaled; replay's own sweep handles it on every run."""
    if not overlays.PRE_ACTION_DISMISSES or overlays.belongs_to_overlay(query):
        return
    anchors = [a for a, _d in overlays.PRE_ACTION_DISMISSES]
    for _ in overlays.PRE_ACTION_DISMISSES:      # the screen is read again after each close, as at replay
        try:
            present = set(_device().probe({"queries": anchors}).get("present") or ())
        except DEVICE_ERRORS:
            return            # an unreadable screen: the touch itself reports what is wrong
        # leave a popup whose close is the agent's own tap, so that tap is journaled optional
        up = [(a, d) for a, d in overlays.PRE_ACTION_DISMISSES if a in present and d != query]
        if not up:
            return
        try:
            closed = _device().tap({"query": up[0][1], "timeout": 1.5}).get("ok")
        except DEVICE_ERRORS:
            return
        if not closed:
            return
        time.sleep(0.8)


def _overlay_dismiss_live(query):
    """True when this tap closes a known overlay that is on screen right now (checked before the tap), so the
    step is journaled optional."""
    anchors = overlays.ANCHORS_FOR_TARGET.get(query)
    if anchors:
        return any(_present(a) for a in anchors)
    if query.startswith(overlays.CONDITIONAL_DISMISS_ID_PREFIXES):
        return _present(query)
    return False


def _screenshot():
    png = _device().screenshot_png()
    if not png.startswith(b"\x89PNG"):
        raise RuntimeError(f"screenshot unavailable: the server returned {len(png)}B of non-image data")
    return png


def _reply(msg):
    """A tool result with the current screenshot attached."""
    return common.result_with_screenshot(msg, _screenshot)


def _refused(msg):
    return common.refused(msg, _screenshot)


def _not_touched(what, r):
    """A touch the device answered without touching anything (a miss, a refusal before touching): safe to retry."""
    return _reply({"result": f"{what} failed ({r.get('error') or 'unknown'}); nothing was touched.", **r})


def _click_failed(what, r):
    """A touch that may have landed (no answer, or a click the server refused): never retried, never journaled;
    _call has already marked the recording so run_ai does not promote a journal that may be missing it."""
    return _reply({"result": f"CLICK_FAILED: {what} ({r.get('note', '')}); it may have landed. Call get_screen to "
                             f"see where you are before acting again.", **r})


mcp = common.FastMCP("cl-device")
# launches: every launch after the first reinstalls, as replay does. flows: flow steps already run, after which
# `launch` is refused (a resumed run inherits them from the replayed prefix).
_session = {"launches": 0, "flows": 0}


@mcp.tool()
def launch():
    """Launch the app under test from a cleared, signed-out state. Call it once at the start; a later launch
    clears the app's data again, as replay does. Returns a screenshot."""
    if _session["flows"]:
        return _refused("Refused: a flow step already launched the app and created the session; `launch` now "
                        "would clear its data. Continue from the current screen.")
    try:
        if _session["launches"]:
            native_clean_install()
        _session["launches"] += 1
        r = _call("/launch", {"bundleId": APP_PACKAGE, "locale": os.environ.get("CL_APP_LOCALE", "en_US")})
        if r.get("ok") is not True:
            return [json.dumps({"result": f"launch failed: {r.get('error')}", "ok": False, "fatal": True})]
        if not (os.environ.get("CL_RESUME") == "1" and _session["launches"] == 1):
            record_action("launch", {})
        time.sleep(1.5)       # the first window paints ~0.4 s after `am start`; the splash follows
        return _reply({"result": f"launched {APP_PACKAGE}"})
    except DEVICE_ERRORS as e:
        return [json.dumps({"result": f"launch failed: {e}", "ok": False, "fatal": True})]


@mcp.tool()
def run_flow(step: int):
    """Run the shared flow that spec step `step` names ({"flow": "login_email"}). It replays at $0 from its
    own journal (app/flows/android/): launches the app, signs in or registers as the step's account and leaves the app
    on the screen its last step checks. Use it for every flow step instead of doing those actions yourself."""
    spec = json.loads(Path(os.environ["CL_SPEC_FILE"]).read_text())
    steps = spec.get("steps") or []
    st = steps[step - 1] if 0 < step <= len(steps) else {}
    if not st.get("flow"):
        return _refused(f"Refused: spec step {step} is not a flow step")
    flow_steps = [i for i, s in enumerate(steps, 1) if s.get("flow")]
    if os.environ.get("CL_RESUME") == "1" and step in flow_steps[:flows_already_run()]:
        return _refused(f"Refused: flow step {step} already ran in the replay before this handoff, so the session "
                        f"exists. Report step {step} `pass` and continue from the current screen.")
    account = st.get("account") or spec.get("account") or {}
    ok, note = run_shared_flow(st["flow"], account, rescue=False)
    if not ok:
        return _reply({"result": f"Flow failed: {note}. Report step {step} `fail` and stop; never sign in or "
                                 f"register by hand.", "ok": False})
    _session["launches"] += 1
    _session["flows"] += 1
    record_action("flow", {"name": st["flow"], "account": account})
    # the flow's own journal checks where it landed, so this step counts as verified
    log_assert(step, f"flow:{st['flow']}", True, True)
    return _reply({"result": note, "ok": True})


@mcp.tool()
def open_app(bundle_id: str, reason: str):
    """Bring another app to the front (Settings, a browser) for a precondition or teardown outside the app
    under test; later queries go to it. No reset, not a substitute for `launch`. `reason` is required. Call
    `open_app('<the app's package>', ...)` to come back."""
    r = _call("/launch", {"bundleId": bundle_id})
    if r.get("ok") is not True:
        return _reply({"result": f"open failed: {r.get('error') or r}", **r, "ok": False})
    record_action("open_app", {"bundle_id": bundle_id, "reason": reason})
    return _reply({"result": f"opened {bundle_id}", **r})


@mcp.tool()
def get_screen():
    """Observe the screen: a screenshot and the on-screen elements, each with `id` (resource id without the
    '<package>:id/' prefix), `label` (text, else content-description), `caption`, `value` (what a field holds), `hint`
    (a field's placeholder), `selected` (on/off; `checked` for switches), `enabled` and centre `x`/`y` in device pixels.
    Known permission dialogs are accepted automatically; an unknown one is reported here and left up."""
    r = _call("/describe", {"max": 250, "includeText": True})
    if r.get("crashed"):
        return common.crash_result(r)
    els = common.caption_all(r.get("elements", []))
    msg = {"result": f"{len(els)} on-screen element(s)", "accessibility_elements": els}
    stuck = _device().unexpected_alert
    if stuck:
        msg["unexpected_system_dialog"] = (f"{stuck!r} is up and was not accepted (not a recognised "
                                           f"permission prompt); report it, do not tap it blindly")
    return _reply(msg)


@mcp.tool()
def describe_screen(max: int = 60, include_text: bool = False):
    """List on-screen elements with `id`, `label`, `value`, centre `x`/`y` (pixels) and `clickable`,
    without a screenshot: use it to find the id of a control with no visible label."""
    r = _call("/describe", {"max": max, "includeText": include_text})
    if r.get("crashed"):
        return common.crash_result(r)
    els = common.caption_all(r.get("elements", []))
    return [json.dumps({"result": f"{len(els)} interactable element(s)", "elements": els})]


def _tap_scope(index, container, contains, type_, target):
    """The arguments that say which element tap_element means, as sent to the device and journaled."""
    extra = {}
    if index is not None:     # index=0 is the first match, not "no index"
        extra["index"] = index
    if container:
        extra["container"] = container
    if contains:
        extra["contains"] = True
    if type_:
        extra["type"] = type_
    if target:
        extra["target"] = target
    return extra


def _resolve_before_tap(query, extra):
    """(unique_id, opt): the id `query` lands on when no other element here has it (else ''), and the `optional` mark
    of a tap that dismisses a live overlay."""
    # resolved before the tap: optional marking may need the id, and the journal keeps it only when unique
    pre_id = (_call("/find", {"query": query, **extra}).get("id") or "").strip()
    unique = bool(pre_id) and len(_device().matches({"query": pre_id})) < 2
    live = _overlay_dismiss_live(query) or _overlay_dismiss_live(pre_id)
    return (pre_id if unique else ""), ({"optional": True} if live else {})


def _journal_made_tap(query, extra, opt, r, unique_id):
    """Journal a tap_element the server made (`r`)."""
    rid = (r.get("id") or "").strip()
    # A shared resolved id would replay onto a sibling; the query itself passed the ambiguity guard.
    jq = query if extra else (rid if rid and rid == unique_id else query)
    fp = {k: r.get(k) for k in ("id", "label", "value", "selected", "elementType", "changed") if k in r}
    record_action("tap_element", {"query": jq, **extra, **opt}, fp=fp or None)


def _tap_miss_answer(query, r):
    """tap_element's answer to a tap the device refused for a known reason, else None."""
    if r.get("error") == "OFF_SCREEN":
        return _reply({"result": f"OFF_SCREEN: '{query}' exists but is not on screen; call "
                                 f"scroll_to('{query}') first, then tap it.", **r})
    if r.get("error") == "COVERED":
        return _reply({"result": f"COVERED: '{query}' is on screen at ({r.get('x')}, {r.get('y')}) but a bar "
                                 f"or the keyboard lies over it. Bring it into view with "
                                 f"scroll_to('{query}') and tap again; do not tap_coords it.", **r})
    if r.get("error") == "UNEXPECTED_ALERT":
        return _reply({"result": f"UNEXPECTED_ALERT: a system dialog the driver could not answer is in front; "
                                 f"'{query}' was not tapped. Report it in this step's note; never tap the dialog "
                                 f"yourself.", **r})
    if r.get("error") == "CLICK_FAILED":      # before the catalog retry, which could act twice
        return _click_failed(f"the tap on '{query}'", r)
    return None


def _tap_catalog_ids(query, extra, opt):
    """A missed tap retried on each id the catalog knows for `query`, in turn: the answer of the first that tapped
    (journaled), crashed or may have landed, else None."""
    for cand in catalog.lookup(query):
        rc = _call("/tap", {"query": cand, **extra})
        if rc.get("crashed"):
            return common.crash_result(rc)
        if rc.get("error") == "CLICK_FAILED":      # it may have landed: no next candidate
            return _click_failed(f"the tap on '{query}' (catalog id '{cand}')", rc)
        if rc.get("ok") is True:
            jq = cand if extra else ((rc.get("id") or "").strip() or cand)
            record_action("tap_element", {"query": jq, **extra, **opt})
            return _reply({"result": f"tapped '{query}' via catalog id '{cand}'", **rc})
    return None


def _tap_no_match(query, r):
    """tap_element's NO_MATCH answer: the on-screen elements, so the agent can pick one by id."""
    els = []
    try:
        els = [{"id": e.get("id"), "caption": e.get("caption"), "type": e.get("type")}
               for e in common.caption_all(_call("/describe", {"max": 40}).get("elements", []))]
    except DEVICE_ERRORS:
        pass      # the miss is reported either way
    return _reply({"result": f"NO_MATCH: '{query}' ({r.get('error','')}). Retry tap_element with one of "
                             f"the on-screen elements below by id/label (not tap_coords).",
                   "no_match": True, "onscreen": els})


@mcp.tool()
def tap_element(query: str, index: int = None, container: str = "", contains: bool = False,
                target: str = "", type: str = ""):
    """Tap an element by resource id, visible text or content-description, exact match first. To pick one of
    several elements that share an id, without tapping a point:
      index=N        the Nth match (0-based)
      contains=true  the row whose subtree contains `query` ("the card titled X")
      container=...  only inside that container (its id, text or content-description)
      type=...       only that element type (button, text, textField, switch, image, cell); with an empty `query`
                     this is a structural tap, "the Nth <type> in <container>", and `container` is required.
    `target` = another app's package, to tap inside its window (a system dialog, a share sheet).
    On a miss the tool tries known catalog ids, then lists the on-screen elements. Returns a screenshot."""
    _pre_action_sweep(query)
    extra = _tap_scope(index, container, contains, type, target)
    refusal = (_ambiguous_refusal("tap", query, index, contains, container, type)
               or _overlay_anchor_refusal({query}))
    if refusal:
        return _refused(refusal)
    unique_id, opt = _resolve_before_tap(query, extra)
    # `confirm` reports whether the screen changed; not for a `target` tap (another app never changes ours).
    r = _call("/tap", {"query": query, **extra, **({} if target else {"confirm": True})})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("ok") is True:
        # the control's state before the tap: it lets a later `expect` spot a `selected` that never changes
        guards.pre_state[guards.pre_state_key(query, type, container, index, target)] = {
            "selected": r.get("selected"), "value": r.get("value"), "elementType": r.get("elementType")}
        _journal_made_tap(query, extra, opt, r, unique_id)
        return _reply({"result": f"tapped '{query}'" + (f" {extra}" if extra else ""), **r})
    answer = _tap_miss_answer(query, r) or _tap_catalog_ids(query, extra, opt)
    if answer:
        return answer
    return _tap_no_match(query, r)


@mcp.tool()
def tap_coords(x: float, y: float, reason: str, anchor: str = "", anchor_scope: str = "app",
               space: str = "points"):
    """Tap a point. Last resort, only for a spot with no element after `get_screen` shows the target has no
    id; `reason` is required. x/y are device pixels, as `get_screen` reports them.
    `anchor`: required when dismissing something that may not appear on every run (a tip, an offer); a substring
    of its id or label, so replay skips the tap when it is absent. `anchor_scope="system"` when it is outside the app.
    `space="normalized"`: x/y as fractions of the screen (0..1) for a fixed screen position; pixels depend on the
    phone, fractions replay on any phone. Returns a screenshot."""
    _pre_action_sweep(anchor)
    if space == "normalized":
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return _reply({"result": f"tap_coords refused: space='normalized' needs 0..1 fractions, got "
                                     f"({x}, {y}). Pass fractions, or drop space to use pixels.", "ok": False})
    w, h = _device().size()
    px, py = (x * w, y * h) if space == "normalized" else (x, y)
    refusal = _system_bar_refusal(px, py) or (
        None if anchor else _overlay_anchor_refusal(set(_device().visible_ids_at(px, py))))
    if refusal:
        return _refused(refusal)
    if space == "normalized":
        r = _call("/tap", {"nx": x, "ny": y})
    else:
        r = _call("/tap", {"ptX": x, "ptY": y})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the tap at ({x},{y})", r)
    args = {"x": x, "y": y, "reason": reason, "space": space}
    if anchor:
        args["anchor"] = anchor
        if anchor_scope != "app":
            args["anchor_scope"] = anchor_scope
    if r.get("ok") is not True:
        return _not_touched(f"the tap at ({x},{y})", r)
    record_action("tap_coords", args)
    return _reply({"result": f"tap_coords ({x},{y}) [{reason}]"
                             + (f" anchor='{anchor}' (conditional)" if anchor else ""), **r})


@mcp.tool()
def tap_anchored(anchor: str, target_type: str = "button"):
    """Tap a control with no id or text of its own that sits next to identifying text, e.g. a '+' beside a
    'Lists (N)' header. `anchor` is a substring of that text, `target_type` the kind of control. Prefer this to
    tap_coords. Returns a screenshot."""
    _pre_action_sweep(anchor)
    r = _call("/tapAnchored", {"anchor": anchor, "targetType": target_type})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the tap anchored on '{anchor}'", r)
    if r.get("ok") is True:
        record_action("tap_anchored", {"anchor": anchor, "target_type": target_type})
        return _reply({"result": f"tapped {target_type} anchored on '{anchor}'", **r})
    if r.get("error") == "ANCHOR_NOT_VISIBLE":
        return _reply({"result": f"ANCHOR_NOT_VISIBLE: '{anchor}' is not on screen; scroll_to it first, "
                                 f"then retry.", **r})
    if r.get("error") in ("NO_ANCHOR_MATCH", None, ""):
        return _reply({"result": f"NO_ANCHOR_MATCH: no {target_type} near '{anchor}'", **r})
    return _not_touched(f"the tap anchored on '{anchor}'", r)


@mcp.tool()
def reveal_and_tap(query: str, reveal_x: float = 0.0, reveal_y: float = 0.0,
                   target_x: float = 0.0, target_y: float = 0.0):
    """Tap a control on an overlay that hides itself after a moment. Reveals the overlay and taps the target
    in one action. `reveal_x`/`reveal_y`: a screenshot-pixel point that reveals the overlay without hitting a control
    (omit for the default). `target_x`/`target_y`: where the control is, in device pixels, for a control that cannot be
    found before the overlay hides. Returns a screenshot."""
    _pre_action_sweep(query)
    body = {"query": query}
    if reveal_x or reveal_y:
        if not common.screen_size_known():
            return _reply({"result": common.NO_SCREENSHOT_YET, "ok": False, "refused": True})
        body["revealNx"] = min(1.0, max(0.0, reveal_x / common.shot_size["w"]))
        body["revealNy"] = min(1.0, max(0.0, reveal_y / common.shot_size["h"]))
    if target_x or target_y:
        body["targetX"], body["targetY"] = target_x, target_y
    r = _call("/revealAndTap", body)
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the reveal-and-tap of '{query}'", r)
    if r.get("ok") is True:
        jargs = {"query": query, "reveal_x": reveal_x, "reveal_y": reveal_y}
        if target_x or target_y:
            jargs["target_x"], jargs["target_y"] = target_x, target_y
        record_action("reveal_and_tap", jargs)
        return _reply({"result": f"revealed the overlay and tapped '{query}'", **r})
    if r.get("error") in ("TARGET_NOT_ON_HUD", None, ""):
        return _reply({"result": f"TARGET_NOT_ON_HUD: '{query}' did not appear on the revealed overlay", **r})
    return _not_touched(f"the reveal-and-tap of '{query}'", r)


@mcp.tool()
def type_text(query: str, text: str, target: str = "", focused: bool = False, type: str = "",
              container: str = ""):
    """Replace a field's text (read back and verified). Call once per field. `query` names the
    field by its hint ('Email', 'Password'), resource id or label. `type='secureTextField'` limits it to a password
    field, `type='textField'` to a plain one; use it whenever two fields could match. `container='<id>'` scopes the
    field to the section that owns it (`input` inside `email_container`). `focused=true` types into whatever has focus.
    Returns a screenshot."""
    _pre_action_sweep(query)
    refusal = None if focused else _shared_field_refusal(query, container, type)
    if refusal:
        return _refused(refusal)
    r = _call("/type", {"query": query, "text": text, **({"target": target} if target else {}),
                        **({"focused": True} if focused else {}), **({"type": type} if type else {}),
                        **({"container": container} if container else {})})
    if r.get("error") == "CLICK_FAILED":        # focused typing appends: a second try would type it twice
        return _click_failed(f"typing into '{query}'", r)
    ok = r.get("ok") is True
    if text:
        guards.typed.append(str(text))
    if ok:
        record_action("type_text", {"query": query, "text": text,
                               **({"target": target} if target else {}),
                               **({"focused": True} if focused else {}),
                               **({"container": container} if container else {}),
                               **({"type": r["elementType"]} if r.get("elementType") and not focused else {})})
    return _reply({"result": f"typed into '{query}'" if ok else f"NO_FIELD for '{query}' ({r.get('error','')})", **r})


@mcp.tool()
def scroll(direction: str):
    """Swipe most of a screen in `direction` (up|down|left|right). Directions are finger directions: 'up' moves
    further down the page. Use `scroll_to` when you know the target. Returns a screenshot."""
    _pre_action_sweep()
    refusal = guards.blind_scroll_refusal()
    if refusal:
        return _refused(refusal)
    r = _call("/scroll", {"direction": direction})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the scroll {direction}", r)
    if r.get("ok") is not True:
        return _not_touched(f"the scroll {direction}", r)
    record_action("scroll", {"direction": direction})
    return _reply({"result": f"scrolled {direction}", **r})


@mcp.tool()
def wait(seconds: float, reason: str):
    """Let time pass, only when the app needs elapsed time that no element can show. Not for "the screen might
    not be ready": the tools already wait. `reason` is required; capped at 60 s; replay waits the same."""
    s = max(0.0, min(60.0, float(seconds)))
    record_action("wait", {"seconds": round(s, 1)})
    time.sleep(s)
    return _reply({"result": f"waited {s:.1f}s ({reason})"})


@mcp.tool()
def scroll_to(query: str):
    """Bring `query` onto the screen and stop there. Use it instead of a series of scrolls whenever you know
    the target: it moves in small steps, reverses once at the end of the list, and records the intent, so it replays
    when the list has a different length. Returns a screenshot."""
    _pre_action_sweep(query)
    r = _call("/scrollTo", {"query": query})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("ok") is True:
        record_action("scroll_to", {"query": query})
        return _reply({"result": f"'{query}' is on screen (took {r.get('steps')} step(s))", **r})
    return _reply({"result": f"NOT_REACHED: could not bring '{query}' into view ({r.get('error','')} after "
                             f"{r.get('steps')} step(s)). It may not be on this screen at all; check with "
                             f"get_screen before retrying.", **r})


@mcp.tool()
def handle_alert():
    """Accept the Android permission dialog that is up. Only a recognised permission prompt is accepted;
    anything else is reported and left up. Tools already accept known prompts before acting, so call this only if one
    still blocks you. Returns a screenshot."""
    r = _call("/permission", {})
    record_action("handle_alert", {})
    return _reply({"result": f"permission allowed: {r.get('button') or 'none'}", **r})


@mcp.tool()
def expect_delta(query: str, step: int, baseline: str, delta: float = 1, near: str = ""):
    """Check that a count changed by an exact amount since `capture` read it: capture the control before the
    action, call this after it. delta=1 up by one, 0 unchanged, -1 down by one. `near` = a captured title on the same
    row, when the count id repeats in every row of a list. Returns a screenshot."""
    var = baseline.strip("{}").strip()
    refusal = guards.self_comparison_refusal(var, query)
    if refusal:
        return _refused(refusal)
    refusal = guards.unspecified_literal_refusal("near", near, _looks_like_id)
    if refusal:
        log_assert(step, f"{query} (change {delta:+g})", True, None, indeterminate=True)
        return _refused(refusal)
    els = _describe_elements()
    el = pick_element(query, els, near)
    if el is None and not near:
        r = _call("/find", {"query": query})
        if r.get("crashed"):
            return common.crash_result(r)
        if r.get("found") is True:
            el = r
    record_action("expect_delta", {"query": query, "baseline": var, "delta": delta, **({"near": near} if near else {})})
    return _reply(guards.delta_result(query, step, var, delta, (el, els)))


@mcp.tool()
def ensure_selected(query: str, selected: bool = True):
    """Put a toggle, switch, checkbox or tab into a state, tapping only if needed. Use it for a
    precondition ("make sure notifications are on"); replay then works from either start state. Returns a screenshot."""
    r = _call("/find", {"query": query})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("found") is not True:
        return _reply({"result": f"ensure_selected failed: '{query}' not found", "ok": False})
    was, want = guards.toggle_state(r), bool(selected)
    if was == want:
        record_action("ensure_selected", {"query": query, "selected": want})
        return _reply({"result": f"ensure_selected '{query}': already selected={want}, no tap",
                       "ok": True, "tapped": False, "selected": was})
    t = _call("/tap", {"query": query})
    if t.get("crashed"):
        return common.crash_result(t)
    if t.get("error") == "CLICK_FAILED":
        return _click_failed(f"the tap on '{query}'", t)
    time.sleep(0.3)
    now = guards.toggle_state(_call("/find", {"query": query}))
    record_action("ensure_selected", {"query": query, "selected": want})
    return _reply({"result": f"ensure_selected '{query}': tapped, selected {was} -> {now}"
                             f"{'' if now == want else ' (still wrong)'}",
                   "ok": now == want, "tapped": True, "selected": now})


@mcp.tool()
def report_step(n: int, verdict: str, note: str = ""):
    """Record your verdict for step `n` (pass, fail or inconclusive) as soon as you finish the step, so it is
    kept even if the run is cut short. Call it for every step."""
    refusal = refuse_unchecked_pass(n, verdict)
    if refusal:
        return [json.dumps({"result": refusal})]
    log_step(n, verdict, note)
    return [json.dumps({"result": f"recorded step {n}: {verdict}"})]


def _judge_presence(r, should_exist, state):
    """One /find answer: (found, ok, detail). An absence counts an element that is off screen as absent; the asserted
    `state` (selected, value, label) is judged on the element found."""
    selected, value, label = state
    found = r.get("found") is True
    present = found if should_exist else (found and r.get("hittable", True) is True)
    ok, detail = present == should_exist, ""
    if ok and found and (selected is not None or value or label):
        detail = guards.state_mismatch(r, selected, value, label)
        ok = not detail
        detail = detail or " state OK"
    return found, ok, detail


def _state_read_refusal(query, r, selected, value, pre_key):
    """A refusal of what expect read: a `selected` that reads as it did before its tap, or a `value` whose text is in
    the label. None when neither applies."""
    if selected is not None and r.get("found") is True:
        refusal = guards.unchanged_state_refusal(query, guards.pre_state.get(pre_key), r, selected)
        if refusal:
            return refusal
    if value and r.get("found") is True:
        return guards.value_on_label_refusal(query, r, value)
    return None


def _expect_state_args(selected, value, label):
    """The state part of a journaled `expect`."""
    args = {}
    if selected is not None:
        args["selected"] = bool(selected)
    if value:
        args["value"] = value
    if label:
        args["label"] = label
    return args


@mcp.tool()
def expect(query: str, step: int, should_exist: bool = True,
           selected: bool = None, value: str = "", label: str = "", target: str = "",
           type: str = "", container: str = "", index: int = None):
    """Record a check for step `step`: an element is on screen (should_exist=true) or not (false). It decides the
    step: a failed check fails it whatever you report. For an absence check, an element that is off screen counts as
    absent.
    State checks:
      selected=True/False  the control's on/off state (switch, checkbox, tab)
      value="..."          what a field holds (or a SeekBar's position); contains-match
      label="..."          the visible text (or content-description); contains-match. Most text is a label with an
                           empty value: label for text, value for field contents.
    Both accept `{{VAR}}` from `capture`. Never check a literal that changes between runs.
    This records a check into the test; to look at the screen, use `get_screen`. Returns a screenshot."""
    refusal = guards.assertion_refusal(_looks_like_id, query, value, label)
    state_check = selected is not None or bool(value) or bool(label)
    if not refusal and state_check:
        # any copy satisfies a presence check; a state or text check is about one of them
        refusal = _ambiguous_refusal("expect", query, index, False, container, type)
    if refusal:
        log_assert(step, query, should_exist, None, indeterminate=True)
        return _refused(refusal)
    scope = {k: v for k, v in (("target", target), ("type", type), ("container", container)) if v}
    if index is not None:
        scope["index"] = index
    # Poll for up to 10 s: a check that is merely early must not be judged (and journaled) as failed.
    deadline = time.time() + 10
    while True:
        r = _call("/find", {"query": query, **scope})
        if r.get("crashed"):
            return common.crash_result(r)
        found, ok, detail = _judge_presence(r, should_exist, (selected, value, label))
        if ok or time.time() >= deadline:
            break
        time.sleep(0.3)
    pre_key = guards.pre_state_key(query, type, container, index, target)
    refusal = _state_read_refusal(query, r, selected, value, pre_key)
    if refusal:
        log_assert(step, query, should_exist, None, indeterminate=True)
        return _refused(refusal)
    if ok:     # a check that failed at mint would diverge every replay
        record_action("expect", {"query": query, "should_exist": should_exist, **scope,
                                 **_expect_state_args(selected, value, label)})
    log_assert(step, query, should_exist, ok)
    verb = "present" if should_exist else "absent"
    return _reply({"result": f"expect '{query}' {verb}: {'OK' if ok else 'FAIL'}{detail}",
                   "ok": ok, "found": found, "hittable": r.get("hittable"), "should_exist": should_exist,
                   "selected": r.get("selected"), "value": r.get("value")})


@mcp.tool()
def capture(query: str, as_var: str, attr: str = "label", index: int = None, container: str = "",
            contains: bool = False):
    """Remember a value from the current screen as `{{as_var}}` for later steps of this test (note a title, then
    find the row with that title). `attr`: "label" (the usual), "value", "id", or "count" (a number for
    `expect_delta`). `index`/`container`/`contains` pick one of several matches, as in tap_element. Returns the value."""
    scope = {**({"index": index} if index is not None else {}), **({"container": container} if container else {}),
             **({"contains": True} if contains else {})}
    refusal = guards.assertion_refusal(_looks_like_id, query)
    if not refusal and attr != "count":
        refusal = _ambiguous_refusal("capture", query, index, contains, container, "")
    if refusal:
        return _refused(refusal)
    if attr == "count":
        els = _describe_elements()
        el = pick_element(query, els)
        if el is None:
            r = _call("/find", {"query": query})
            if r.get("crashed"):
                return common.crash_result(r)
            el = r if r.get("found") is True else None
        val = text_of(el, els) if el else ""
        if not val:
            return _reply({"result": f"capture failed: no count text found at '{query}'; check the id "
                                     f"with get_screen", "ok": False})
    else:
        r = _call("/find", {"query": query, **scope})
        if r.get("crashed"):
            return common.crash_result(r)
        if r.get("found") is not True:
            return _reply({"result": f"capture failed: '{query}' not found, nothing to remember", "ok": False})
        val = str(r.get(attr) or "").strip()
        if not val:
            return _reply({"result": f"capture failed: '{query}' has an empty {attr}; try a different "
                                     f"element or attr", "ok": False})
    guards.bind_capture(as_var, val, query)
    record_action("capture", {"query": query, "attr": attr, "as": as_var, **scope})
    return _reply({"result": f"captured {{{{{as_var}}}}} = {val!r} (from {attr} of '{query}'). "
                             f"Use {{{{{as_var}}}}} in later steps, never the literal.", "ok": True, "value": val})


@mcp.tool()
def set_picker(values: list):
    """Set NumberPicker wheels, one value per wheel from left to right, e.g. a date picker:
    set_picker(["January","1","2000"]). Returns a screenshot."""
    r = _call("/setPicker", {"values": [str(v) for v in values]})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"set_picker {values}", r)
    if r.get("ok") is not True:
        return _not_touched(f"set_picker {values}", r)
    record_action("set_picker", {"values": values})
    return _reply({"result": f"set_picker {values}", **r})


@mcp.tool()
def drag(x1: float, y1: float, x2: float, y2: float, duration: float = 0.6):
    """Drag from (x1,y1) to (x2,y2) in screenshot pixels, for carousels, sliders and partial scrolls.
    Returns a screenshot."""
    _pre_action_sweep()
    if not common.screen_size_known():
        return _reply({"result": common.NO_SCREENSHOT_YET, "ok": False, "refused": True})
    w, h = common.shot_size["w"], common.shot_size["h"]
    if not (0 <= x1 <= w and 0 <= x2 <= w and 0 <= y1 <= h and 0 <= y2 <= h):
        return _reply({"result": f"drag refused: ({x1},{y1})->({x2},{y2}) is outside the {w}x{h} "
                                 f"screenshot. Coordinates are screenshot pixels (x 0..{w}, y 0..{h}); "
                                 f"re-read get_screen and choose points inside it.", "ok": False})
    r = _call("/drag", {"nx1": x1 / w, "ny1": y1 / h, "nx2": x2 / w, "ny2": y2 / h, "duration": duration})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the drag ({x1},{y1})->({x2},{y2})", r)
    if r.get("ok") is not True:
        return _not_touched(f"the drag ({x1},{y1})->({x2},{y2})", r)
    record_action("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": duration})
    return _reply({"result": f"dragged ({x1},{y1})->({x2},{y2})", **r})


@mcp.tool()
def back():
    """Press the system Back button. Returns a screenshot."""
    r = _call("/back", {})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed("the system Back", r)
    if r.get("ok") is not True:
        return _not_touched("the system Back", r)
    record_action("back", {})
    return _reply({"result": "back (system Back)", **r})


def build_server():
    """The MCP server, with this test's captured values and flow count restored."""
    guards.load_captures()
    _session["flows"] = flows_already_run()
    return mcp


if __name__ == "__main__":
    build_server().run()
