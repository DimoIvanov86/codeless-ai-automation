#!/usr/bin/env python3
"""MCP device tools for iOS, served over the resident XCUITest server (xcui-server, reached through iproxy).

Each tool returns [json_text, screenshot]. State-changing tools are journaled for $0 replay, and `expect`
records machine-checkable post-conditions. android_native_mcp.py serves the same tools on Android.

Coordinates: `tap_coords` takes points (what get_screen reports); `drag` takes screenshot pixels, converted to
fractions of the screen using the size of the screenshot last sent (CL_SHOT_PX on the long side).
"""
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "base"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import catalog  # noqa: E402
import mcp_common as common  # noqa: E402
import mint_guards as guards  # noqa: E402
import overlays  # noqa: E402
from ai_config import BUNDLE_ID, DEVICE_ERRORS, native_url  # noqa: E402
from device_ops import native_clean_install, run_flow as run_shared_flow  # noqa: E402
from ios_timeouts import client_timeout, note_status  # noqa: E402
from journal import (record_action, log_step, log_assert, parse_count, text_of, pick_element,  # noqa: E402
                     refuse_unchecked_pass, flows_already_run, is_touch, lost_touch, mint_touch_answer,
                     mark_unsure_touch, note_mint_fault, restart_fault)

BASE = native_url()
_UNREADABLE = ("timeout", "busy")


def _looks_like_id(text):
    """Dotted accessibility ids, catalog names and lowercase ids such as 'email-text-field'. No CamelCase rule:
    usernames carry internal capitals too."""
    return ("." in text or bool(catalog.lookup(text, limit=1))
            or (" " not in text and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", text) is not None))


def _unreadable(r):
    return r.get("error") in _UNREADABLE or r.get("determinate") is False


def _status():
    """The server's /status answer ({} when it does not answer)."""
    try:
        with urllib.request.urlopen(BASE + "/status", timeout=client_timeout("/status")) as r:
            body = json.loads(r.read().decode() or "{}")
    except DEVICE_ERRORS:
        return {}
    note_status(body)
    return body


def _wait_main_idle(max_wait=60, every=2.0):
    """Wait until the server's main thread is free again (/status mainBusy false), at most max_wait seconds."""
    end = time.time() + max_wait
    while time.time() < end:
        body = _status()
        if not body:
            return False
        if not body.get("mainBusy"):
            return True
        time.sleep(every)
    return False


def _recover_server():
    """Restart the resident server with ios_up.sh. Its `verify` step relaunches the app, so the screen the agent was
    on is gone: the recording is marked unsure and never promoted, because replay never relaunches there."""
    mark_unsure_touch("the server was brought back during the mint, which relaunched the app")
    try:
        r = subprocess.run(["bash", str(_REPO / "ios/ios_up.sh"), "up"],
                           cwd=str(_REPO), capture_output=True, text=True, errors="replace", timeout=200)
        if r.returncode:
            note_mint_fault(restart_fault(r))
    except (OSError, subprocess.TimeoutExpired) as e:
        note_mint_fault(f"the server could not be brought back — {type(e).__name__}: {e}")


def _describe_elements():
    """The capped element list, for geometry only (repeated ids, numbers on id-less children). Use /find to
    decide whether a control exists."""
    return _post("/describe", {"max": 250, "includeCells": True, "includeText": True}).get("elements") or []


def _post(path, obj=None, timeout=None, _retry=True):
    """POST JSON to the server. On a lost answer, restart a dead server (or wait briefly) and retry once, except for a
    touch, which may have landed: that is answered CLICK_FAILED and marked unsure instead of being sent again. A touch
    the server timed out on without saying whether it touched is treated the same way (journal.touch_outcome)."""
    obj = guards.subvars(obj)
    timeout = timeout or client_timeout(path)
    if _retry:
        guards.note_request(path)
    data = json.dumps(obj or {}).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read().decode() or "{}")
        # busy: nothing ran, because an earlier query still holds the main thread. Wait, then send once more.
        if body.get("error") == "busy" and _retry:
            _wait_main_idle()
            return _post(path, obj, timeout=timeout, _retry=False)
        return mint_touch_answer(path, obj, body)
    except (OSError, http.client.HTTPException) as e:
        if is_touch(path, obj):    # also on the resend after `busy`: the touch may have landed
            return mint_touch_answer(path, obj, lost_touch(path, e))
        if not _retry:
            raise
        if not _status():
            _recover_server()
        else:
            time.sleep(2)
        return _post(path, obj, timeout=timeout, _retry=False)


def _present(query, target=""):
    """Whether `query` is on screen (in `target`'s tree when given). An unreadable screen counts as absent, so a
    tap is never marked optional off a bad read. Skips the hit test, which a tap-anywhere overlay takes as a touch."""
    try:
        r = _post("/find", {"query": query, "hittable": False, **({"target": target} if target else {})})
    except DEVICE_ERRORS:
        return False
    return not _unreadable(r) and r.get("found") is True


def _overlay_dismiss_live(query):
    """True when this tap closes a known overlay that is on screen right now (checked before the tap), so the
    step is journaled optional. A tap on a shared label like 'OK' with no overlay up stays required."""
    for anchor, dismiss in overlays.SYSTEM_SHEET_DISMISSES:
        if dismiss == query and _present(anchor, target="com.apple.springboard"):
            return True
    anchors = overlays.ANCHORS_FOR_TARGET.get(query)
    if anchors:
        return any(_present(a) for a in anchors)
    if query.startswith(overlays.CONDITIONAL_DISMISS_ID_PREFIXES):
        return _present(query)                              # the id is part of the overlay itself
    return False


def _screenshot():
    with urllib.request.urlopen(BASE + "/screenshot", timeout=client_timeout("/screenshot")) as r:
        png = r.read()
    # A screenshot that could not be taken comes back as a JSON fault (usually a busy main thread); report it.
    if not png.startswith(b"\x89PNG"):
        fault = json.loads(png.decode(errors="replace") or "{}") if png[:1] == b"{" else {}
        raise RuntimeError("screenshot unavailable: " + (fault.get("detail") or fault.get("error")
                           or f"server returned {len(png)}B of non-image data"))
    return png


def _reply(msg):
    """A tool result with the current screenshot attached."""
    return common.result_with_screenshot(msg, _screenshot)


def _click_failed(what, r):
    """A touch that may have landed: never retried, never journaled; _post has already marked the recording."""
    return _reply({"result": f"CLICK_FAILED: {what} ({r.get('note', '')}); it may have landed. Call get_screen to "
                             f"see where you are before acting again.", **r})


def _not_touched(what, r):
    """A touch the server answered without touching anything (tapped false, or no touch reported): safe to try again."""
    return _reply({"result": f"{what} failed ({r.get('error') or 'unknown'}); nothing was touched.", **r})


def _refused(msg):
    return common.refused(msg, _screenshot)


def _tap_scope(index, container, contains, type_, target):
    """The arguments that say which element tap_element means, as sent to the device and journaled."""
    extra = {}
    if index:
        extra["index"] = index
    if container:
        extra["container"] = container
    if contains:
        extra["contains"] = True
    if type_:
        extra["type"] = type_
    if target:
        extra["target"] = target   # a system sheet's tree; journaled so replay looks there too
    return extra


def _journal_made_tap(query, extra, opt, r):
    """Journal a tap_element the server made (`r`)."""
    # A plain tap journals the resolved id; a disambiguated one keeps the query and its parameters,
    # because the resolved id is shared.
    rid = (r.get("id") or "").strip()
    jq = query if extra else (rid or query)
    # The server reads the control before touching it: the fingerprint lets replay fall back to the label
    # when an id drifts.
    fp = {k: r.get(k) for k in ("id", "label", "value", "selected", "elementType") if k in r}
    # Keep the label with the id when ids repeat (buttons, or a row tapped by its text), unless the
    # label holds a count that changes between runs.
    lab = (r.get("label") or "").strip()
    by_text = query.strip().lower() == lab.lower()
    if (not extra and rid and jq == rid and (r.get("elementType") == "button" or by_text)
            and lab and lab != rid and len(lab) <= 40 and parse_count(lab) is None):
        opt = {**opt, "withLabel": lab}
    record_action("tap_element", {"query": jq, **extra, **opt}, fp=fp or None)


def _tap_miss_answer(query, r):
    """tap_element's answer to a tap the device refused for a known reason, else None."""
    if r.get("error") == "COVERED":
        return _reply({"result": f"COVERED: '{query}' is on screen at ({r.get('x')}, {r.get('y')}) but something lies "
                                 f"over it (a header, the tab bar, the keyboard). Bring it into view with "
                                 f"scroll_to('{query}') and tap again; do not tap_coords it.", **r})
    return None


def _tap_catalog_ids(query, extra, opt):
    """A missed tap retried on each catalog id for `query` in turn: the answer of the first that tapped (journaled),
    crashed or may have landed, else None."""
    for cand in catalog.lookup(query):
        rc = _post("/tap", {"query": cand, **extra})
        if rc.get("crashed"):
            return common.crash_result(rc)
        if rc.get("error") == "CLICK_FAILED":
            return _click_failed(f"the tap on catalog id '{cand}'", rc)
        if rc.get("ok") is True:
            jq = cand if extra else ((rc.get("id") or "").strip() or cand)
            record_action("tap_element", {"query": jq, **extra, **opt})
            return _reply({"result": f"tapped '{query}' via catalog id '{cand}'", **rc})
    return None


def _tap_no_match(query, r):
    """tap_element's NO_MATCH answer: the on-screen elements (id + caption), so the agent picks by id."""
    els = []
    try:
        els = common.caption_all(_post("/describe", {"max": 40, "includeCells": True}).get("elements", []))
        els = [{"id": e.get("id"), "caption": e.get("caption"), "type": e.get("type")} for e in els]
    except DEVICE_ERRORS:
        pass      # the miss is reported either way
    return _reply({"result": f"NO_MATCH: '{query}' ({r.get('error','')}). Retry tap_element with one of "
                             f"the on-screen elements below by id/caption (not tap_coords).",
                   "no_match": True, "onscreen": els})


def _state_read_refusal(query, r, selected, value, pre_key):
    """Refuse a state check whose attribute cannot carry the state on the element that was read, else None."""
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


mcp = common.FastMCP("cl-device")
# launches: every launch after the first reinstalls, as replay does. flows: flow steps already run, after which
# `launch` is refused (a resumed run inherits them from the replayed prefix).
_session = {"launches": 0, "flows": 0}


@mcp.tool()
def launch():
    """Launch the app under test on a fresh, signed-out install. Call it once at the start; a later launch
    reinstalls too, as replay does. Returns a screenshot."""
    if _session["flows"]:
        return _refused("Refused: a flow step already launched the app and created the session; `launch` now "
                        "would reinstall and wipe it. Continue from the current screen.")
    try:
        if _session["launches"]:   # the first install was done before the session started
            native_clean_install()
        _session["launches"] += 1
        r = _post("/launch", {"bundleId": BUNDLE_ID,
                              "language": os.environ.get("CL_APP_LANGUAGE", "en"),
                              "locale": os.environ.get("CL_APP_LOCALE", "en_US")})
        if r.get("crashed"):
            return common.crash_result(r)
        if r.get("ok") is not True:
            return [json.dumps({"result": f"launch failed: {r.get('error') or r}", "ok": False, "fatal": True})]
        # A resumed recording already holds this route's one `launch`.
        if not (os.environ.get("CL_RESUME") == "1" and _session["launches"] == 1):
            record_action("launch", {})
        return _reply({"result": f"launched {BUNDLE_ID}"})
    except DEVICE_ERRORS as e:
        return [json.dumps({"result": f"launch failed: {e}", "ok": False, "fatal": True})]


@mcp.tool()
def run_flow(step: int):
    """Run the shared flow that spec step `step` names ({"flow": "login_email"}). It replays at $0 from its
    own journal: launches the app from a clean install, signs in or registers as the step's account and leaves the app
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
    """Bring another app to the front (e.g. Settings, `com.apple.Preferences`) for a precondition or teardown
    outside the app under test; later queries go to it. Not a substitute for `launch`: no reinstall. `reason` is
    required. Call `open_app('<the app's bundle id>', ...)` to come back."""
    r = _post("/launch", {"bundleId": bundle_id})
    if r.get("ok") is not True:
        return _reply({"result": f"open failed: {r.get('error') or r}", **r, "ok": False})
    record_action("open_app", {"bundle_id": bundle_id, "reason": reason})
    return _reply({"result": f"opened {bundle_id}", **r})


@mcp.tool()
def get_screen():
    """Observe the screen: a screenshot and the on-screen elements, each with `id`, `label`, `caption` (a guess
    for unlabeled icons), `value`, `selected`, `enabled` and centre `x`/`y` in points. Pick the control from this list
    and tap it by id, label or caption. Permission alerts are handled by the server."""
    # 250 leaves room for the server's 6-per-id dedupe; a small cap hides real ids behind repeated rows.
    r = _post("/describe", {"max": 250, "includeCells": True, "includeText": True})
    if r.get("crashed"):
        return common.crash_result(r)
    # A busy server answers with an empty list; that is not an empty screen.
    if _unreadable(r):
        return _reply({"result": "Screen not readable: the element listing timed out because the app's main "
                                 "thread is busy. This is not an empty screen; do not conclude a control is "
                                 "missing. Wait a moment, then observe again.",
                       "ok": False, "indeterminate": True})
    els = common.caption_all(r.get("elements", []))
    return _reply({"result": f"{len(els)} on-screen element(s)", "accessibility_elements": els})


@mcp.tool()
def describe_screen(max: int = 60, include_text: bool = False):
    """List on-screen elements, including id-bearing images, with `id`, `label`, `value`, centre `x`/`y` and
    `hittable`, without a screenshot. Use it to find the id of a control with no visible label, then tap that id
    instead of a point. include_text=true adds static text."""
    r = _post("/describe", {"max": max, "includeText": include_text})
    if r.get("crashed"):
        return common.crash_result(r)
    els = common.caption_all(r.get("elements", []))
    return [json.dumps({"result": f"{len(els)} interactable element(s)", "elements": els})]


@mcp.tool()
def tap_element(query: str, index: int = 0, container: str = "", contains: bool = False,
                target: str = "", type: str = ""):
    """Tap an element by a substring of its id, label or caption. To pick one of several elements that share
    an id, without tapping a point:
      index=N        the Nth match (0-based)
      contains=true  the cell whose subtree contains `query` ("the card titled X")
      container=...  only inside that container, by id or label (a navigation bar by its title)
      type=...       only elements of that type; with an empty `query` this is a structural tap, "the Nth <type> in
                     <container>", for a control with no id and no label. `container` is required then.
    An icon-font label (a private-use character) can be written as its escape text, e.g. '\\uXXXX'.
    On a miss the tool tries known catalog ids, then lists the on-screen elements. Returns a screenshot."""
    query = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), query)
    extra = _tap_scope(index, container, contains, type, target)
    # Checked before the tap, which closes the overlay.
    opt = {"optional": True} if _overlay_dismiss_live(query) else {}
    r = _post("/tap", {"query": query, **extra})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":      # before the catalog retry below, which could touch twice
        return _click_failed(f"the tap on '{query}'", r)
    if r.get("ok") is True:
        # the control's state before the tap: it lets a later `expect` spot a `selected` that never changes
        guards.pre_state[guards.pre_state_key(query, type, container, index, target)] = {
            "selected": r.get("selected"), "value": r.get("value"), "elementType": r.get("elementType")}
        _journal_made_tap(query, extra, opt, r)
        return _reply({"result": f"tapped '{query}'" + (f" {extra}" if extra else ""), **r})
    answer = _tap_miss_answer(query, r) or _tap_catalog_ids(query, extra, opt)
    if answer:
        return answer
    return _tap_no_match(query, r)


@mcp.tool()
def tap_coords(x: float, y: float, reason: str, anchor: str = "", anchor_scope: str = "app",
               space: str = "points"):
    """Tap a point. Last resort, only for a spot with no element (empty area, a point on an image or map) after
    `get_screen` shows the target has no id; `reason` is required.
    x/y are points, the space `get_screen` reports, so copy them from the element list; do not scale them.
    `anchor`: required when dismissing something that may not appear on every run (a sheet, an offer, a tip). A
    substring of its id or label; replay skips the tap when it is absent.
    `space="normalized"`: x/y as fractions of the screen (0..1), for a fixed screen position such as a tap-anywhere
    dismiss. Points depend on the phone's size; fractions replay on any phone.
    `anchor_scope="springboard"`: the thing being dismissed is a system sheet drawn by another process (it has no
    ids in `get_screen`). Returns a screenshot."""
    if not anchor:
        # The agent often leaves `anchor` out; anchor the tap to a known tap-to-dismiss overlay that is up now.
        anchor = next((a for (a, kind, _arg) in overlays.INAPP_OVERLAYS
                       if kind == "tap_coords" and _present(a)), "")
    if space == "normalized":
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            return _reply({"result": f"tap_coords refused: space='normalized' needs 0..1 fractions, got "
                                     f"({x}, {y}). Pass fractions, or drop space to use points.",
                           "ok": False})
        r = _post("/tap", {"nx": x, "ny": y})
    else:
        r = _post("/tap", {"ptX": x, "ptY": y})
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
    """Tap a control with no id or label of its own that sits next to identifying text, e.g. a '+' beside a
    'Lists (N)' header. `anchor` is a substring of that text, `target_type` the kind of control (default 'button').
    Prefer this to tap_coords. Returns a screenshot."""
    r = _post("/tapAnchored", {"anchor": anchor, "targetType": target_type})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the tap anchored on '{anchor}'", r)
    if r.get("ok") is True:
        record_action("tap_anchored", {"anchor": anchor, "target_type": target_type})
        return _reply({"result": f"tapped {target_type} anchored on '{anchor}'", **r})
    if r.get("error") == "ANCHOR_NOT_VISIBLE":
        return _reply({"result": f"ANCHOR_NOT_VISIBLE: '{anchor}' is in the element tree but not on screen; "
                                 f"tapping now would hit whatever is drawn there. Bring the section into "
                                 f"view (scroll_to, or a short drag) and retry.", **r})
    if r.get("error") in ("NO_ANCHOR_MATCH", None, ""):
        return _reply({"result": f"NO_ANCHOR_MATCH: no {target_type} near '{anchor}'", **r})
    return _not_touched(f"the tap anchored on '{anchor}'", r)


@mcp.tool()
def reveal_and_tap(query: str, reveal_x: float = 0.0, reveal_y: float = 0.0,
                   target_x: float = 0.0, target_y: float = 0.0):
    """Tap a control on an overlay that hides itself after a moment. Reveals the overlay and taps the target
    in one action, so it cannot fade first. `reveal_x`/`reveal_y`: a screenshot-pixel point that reveals the overlay
    without hitting a control (omit for the default). `target_x`/`target_y`: where the control is, in points, for a
    control that cannot be found before the overlay hides; work it out from an element found before revealing.
    Returns a screenshot."""
    body = {"query": query}
    if reveal_x or reveal_y:
        if not common.screen_size_known():
            return _reply({"result": common.NO_SCREENSHOT_YET, "ok": False, "refused": True})
        body["revealNx"] = min(1.0, max(0.0, reveal_x / common.shot_size["w"]))
        body["revealNy"] = min(1.0, max(0.0, reveal_y / common.shot_size["h"]))
    if target_x or target_y:                    # points: the server converts them
        body["targetX"], body["targetY"] = target_x, target_y
    r = _post("/revealAndTap", body)
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the reveal-and-tap on '{query}'", r)
    if r.get("ok") is True:
        jargs = {"query": query, "reveal_x": reveal_x, "reveal_y": reveal_y}
        if target_x or target_y:
            jargs["target_x"], jargs["target_y"] = target_x, target_y
        record_action("reveal_and_tap", jargs)
        return _reply({"result": f"revealed the overlay and tapped '{query}'", **r})
    if r.get("error") in ("TARGET_NOT_ON_HUD", None, ""):
        return _reply({"result": f"TARGET_NOT_ON_HUD: '{query}' did not appear on the revealed overlay", **r})
    return _not_touched(f"the reveal-and-tap on '{query}'", r)


@mcp.tool()
def type_text(query: str, text: str, target: str = "", focused: bool = False, type: str = "", container: str = ""):
    """Replace the text of a field. Call once per field. `query` names the field: placeholder, id or label.
    `type` + `container` find the field by structure instead (the field of that type inside that container, `query`
    empty) — for a field whose placeholder text changes.
    `target`: the bundle id whose tree holds the field ('com.apple.springboard' for a system sheet).
    `focused=true`: type into whatever already has focus, for a system sheet that exposes no field; tap the field
    first. Returns a screenshot."""
    r = _post("/type", {"query": query, "text": text,
                        **({"target": target} if target else {}),
                        **({"focused": True} if focused else {}),
                        **({"type": type} if type else {}),
                        **({"container": container} if container else {})})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed("typing into the focused field", r)
    ok = r.get("ok") is True
    if text:
        guards.typed.append(str(text))   # what we typed is not live content
    # Journal only what held, with the field's type: two fields can share one id (e-mail and password).
    if ok:
        record_action("type_text", {"query": query, "text": text,
                               **({"target": target} if target else {}),
                               **({"focused": True} if focused else {}),
                               **({"type": type or r["elementType"]} if (type or r.get("elementType")) and not focused else {}),
                               **({"container": container} if container else {})})
    return _reply({"result": f"typed into '{query}'" if ok else f"NO_FIELD for '{query}' ({r.get('error','')})", **r})


@mcp.tool()
def scroll(direction: str):
    """Swipe a full screen in `direction` (up|down|left|right). Directions are finger directions: 'up' moves
    further down the page. One swipe can jump past a section; use `scroll_to` when you know the target, or a short
    `drag` for the last bit. Returns a screenshot."""
    refusal = guards.blind_scroll_refusal()
    if refusal:
        return _refused(refusal)
    r = _post("/scroll", {"direction": direction})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the scroll {direction}", r)
    if r.get("ok") is not True:
        return _not_touched(f"the scroll {direction}", r)
    record_action("scroll", {"direction": direction})
    return _reply({"result": f"scrolled {direction}", **r})


@mcp.tool()
def wait(seconds: float, reason: str):
    """Let time pass, only when the app needs elapsed time that no element can show (a control that unlocks
    after a while). Not for "the screen might not be ready": the tools already wait. `reason` is required; capped at
    60 s; replay waits the same."""
    s = max(0.0, min(60.0, float(seconds)))
    record_action("wait", {"seconds": round(s, 1)})
    time.sleep(s)
    return _reply({"result": f"waited {s:.1f}s ({reason})"})


@mcp.tool()
def scroll_to(query: str):
    """Bring `query` onto the screen and stop there. Use it instead of a series of scrolls whenever you know
    the target: it moves in small steps, finds the direction itself, and records the intent, so it replays when the
    list has a different length. Returns a screenshot."""
    r = _post("/scrollTo", {"query": query})
    for _ in range(2):    # the server stopped at its time bound having seen the target: carry on
        if r.get("ok") is True or r.get("crashed") or not r.get("deadline") or not r.get("seen"):
            break
        r = _post("/scrollTo", {"query": query, "noLoadWait": True,
                                **{k: r[k] for k in ("goingDown", "reversed") if k in r}})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("ok") is True:
        record_action("scroll_to", {"query": query})
        return _reply({"result": f"'{query}' is on screen (took {r.get('steps')} step(s))", **r})
    return _reply({"result": f"NOT_REACHED: could not bring '{query}' into view "
                             f"({r.get('error','')} after {r.get('steps')} step(s)). It may not be on "
                             f"this screen at all; check with get_screen before retrying.", **r})


@mcp.tool()
def handle_alert():
    """Accept the system permission alert that is up. The server accepts known permission alerts before
    each action; call this only if one still blocks you. Returns a screenshot."""
    r = _post("/permission", {})
    record_action("handle_alert", {})
    return _reply({"result": f"permission allowed: {r.get('button') or 'none'}", **r})


@mcp.tool()
def expect_delta(query: str, step: int, baseline: str, delta: float = 1, near: str = ""):
    """Check that a count changed by an exact amount since `capture` read it. Use this for any number the app
    keeps changing: capture the control before the action, call this after it. The journal keeps the variable and the
    delta, never a number.
      delta=1 up by one, delta=0 unchanged, delta=-1 down by one
    `baseline`: the capture variable ('INITIAL_COUNT' or '{{INITIAL_COUNT}}').
    `near`: a captured title on the same row, when the count id repeats in every row of a list.
    A shortened value ('4.5K') cannot show a change of one, so the check is indeterminate; delta=0 still works.
    Returns a screenshot."""
    var = baseline.strip("{}").strip()
    refusal = guards.self_comparison_refusal(var, query)
    if refusal:
        return _refused(refusal)
    refusal = guards.unspecified_literal_refusal("near", near, _looks_like_id)
    if refusal:
        log_assert(step, f"{query} (change {delta:+g})", True, None, indeterminate=True)
        return _refused(refusal)
    # The on-screen list first: /find could read a stale copy from a screen behind this one. /find stays the
    # fallback for a control past the list's 250-element cap.
    els = _describe_elements()
    el = pick_element(query, els, near)
    if el is None and not near:          # with `near`, a miss means the anchored row is off screen
        r = _post("/find", {"query": query})
        if r.get("crashed"):
            return common.crash_result(r)
        if r.get("found") is True and r.get("determinate") is not False:
            el = r
    # Journaled even when this read fails: replay re-evaluates it live.
    record_action("expect_delta", {"query": query, "baseline": var, "delta": delta, **({"near": near} if near else {})})
    return _reply(guards.delta_result(query, step, var, delta, (el, els)))


@mcp.tool()
def ensure_selected(query: str, selected: bool = True):
    """Put a toggle, switch or checkbox into a state, tapping only if needed. Use it for a precondition
    ("make sure notifications are on"): `expect(selected=true)` cannot fix the other start state and a plain tap
    would flip an already-correct control next run. Returns a screenshot."""
    r = _post("/find", {"query": query})
    if r.get("crashed"):
        return common.crash_result(r)
    if _unreadable(r):
        return _reply({"result": f"ensure_selected '{query}': indeterminate, the screen is not readable",
                       "ok": False})
    if r.get("found") is not True:
        return _reply({"result": f"ensure_selected failed: '{query}' not found", "ok": False})
    was, want = guards.toggle_state(r), bool(selected)
    if was == want:
        record_action("ensure_selected", {"query": query, "selected": want})
        return _reply({"result": f"ensure_selected '{query}': already selected={want}, no tap",
                       "ok": True, "tapped": False, "selected": was})
    t = _post("/tap", {"query": query})
    if t.get("crashed"):
        return common.crash_result(t)
    if t.get("error") == "CLICK_FAILED":
        return _click_failed(f"the tap on '{query}'", t)
    now = guards.toggle_state(_post("/find", {"query": query}))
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


@mcp.tool()
def expect(query: str, step: int, should_exist: bool = True,
           selected: bool = None, value: str = "", label: str = "", target: str = "",
           type: str = "", container: str = "", index: int = 0):
    """Record a check for step `step`: an element is present (should_exist=true) or absent (false). It decides
    the step: a failed check fails it whatever you report. For an absence check, an element that is off screen counts
    as absent.
    State checks:
      selected=True/False  the control's on/off state (toggle, checkbox, tab)
      value="..."          the element's value contains this text (field contents, counts)
      label="..."          the element's label contains this text. Most static text has its words in `label` and an
                           empty `value`, so use `label` for text. `get_screen` prints both.
    Both accept `{{VAR}}` from `capture`. Never check a literal that changes between runs; capture it instead.
    This records a check into the test; to look at the screen, use `get_screen`. Returns a screenshot."""
    refusal = guards.assertion_refusal(_looks_like_id, query, value, label)
    if refusal:
        # Logged as indeterminate so the report shows a refused check; nothing is journaled.
        log_assert(step, query, should_exist, None, indeterminate=True)
        return _refused(refusal)
    scope = {k: v for k, v in (("target", target), ("type", type), ("container", container), ("index", index)) if v}
    # A state check reads the copy on screen, as replay does; presence takes the fast first match.
    state_check = selected is not None or bool(value) or bool(label)
    presence_only = should_exist and not state_check
    # Poll for up to 10 s, as replay does: an element may not have rendered yet.
    deadline = time.time() + 10
    while True:
        r = _post("/find", {"query": query, **scope, **({"hittable": False} if presence_only else {})})
        if r.get("crashed"):
            return common.crash_result(r)
        indeterminate = _unreadable(r)
        ok, found, detail = False, False, ""
        if not indeterminate:
            found = r.get("found") is True
            present = found if should_exist else (found and r.get("hittable", True) is True)
            ok = present == should_exist
            if ok and found and state_check:
                detail = guards.state_mismatch(r, selected, value, label)
                ok = not detail
                detail = detail or " state OK"
        if ok or time.time() >= deadline:
            break
        time.sleep(0.3)
    refusal = _state_read_refusal(query, r, selected, value,
                                  guards.pre_state_key(query, type, container, index, target))
    if refusal:
        log_assert(step, query, should_exist, None, indeterminate=True)
        return _refused(refusal)
    # An unreadable screen is neither present nor absent, and is not journaled.
    if indeterminate:
        log_assert(step, query, should_exist, None, indeterminate=True)
        return _reply({"result": f"expect '{query}': indeterminate, the screen is not readable; not counted.",
                       "indeterminate": True})
    # Journal only what held: replay judges each check alone, so a failed one would diverge every run.
    if ok:
        jargs = {"query": query, "should_exist": should_exist, **scope, **_expect_state_args(selected, value, label)}
        record_action("expect", jargs)   # placeholders stay; replay expands them
    log_assert(step, query, should_exist, ok)
    verb = "present" if should_exist else "absent"
    return _reply({"result": f"expect '{query}' {verb}: {'OK' if ok else 'FAIL'}{detail}",
                   "ok": ok, "found": found, "hittable": r.get("hittable"), "should_exist": should_exist,
                   "selected": r.get("selected"), "value": r.get("value")})


@mcp.tool()
def capture(query: str, as_var: str, attr: str = "label"):
    """Remember a value from the current screen as `{{as_var}}` for later steps of this test, e.g. note the
    first result's title and later open the row with that title: `capture("result_title", "TITLE")`, then
    `expect("{{TITLE}}", step=3)`. The placeholder expands to the live value now and on every replay.
    `attr`: "label" (the usual), "value", "id", or "count" — a number for `expect_delta`, read the way expect_delta
    reads it (label, else value, else a text inside the control). Do not use "count" for titles. Returns the value."""
    refusal = guards.assertion_refusal(_looks_like_id, query)
    if refusal:
        return _refused(refusal)
    if attr == "count":
        els = _describe_elements()
        el = pick_element(query, els)
        if el is None:
            r = _post("/find", {"query": query})
            if r.get("crashed"):
                return common.crash_result(r)
            el = r if r.get("found") is True else None
        val = text_of(el, els) if el else ""
        if not val:
            return _reply({"result": f"capture failed: no count text found at '{query}'; check the id "
                                     f"with get_screen", "ok": False})
        guards.bind_capture(as_var, val, query)
        record_action("capture", {"query": query, "attr": attr, "as": as_var})
        return _reply({"result": f"captured {{{{{as_var}}}}} = {val!r} (count at '{query}'). "
                                 f"Check it later with expect_delta(baseline='{as_var}').",
                       "ok": True, "value": val})
    r = _post("/find", {"query": query})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("found") is not True:
        return _reply({"result": f"capture failed: '{query}' not found, nothing to remember", "ok": False})
    val = str(r.get(attr) or "").strip()
    if not val:
        return _reply({"result": f"capture failed: '{query}' has an empty {attr}; try a different "
                                 f"element or attr", "ok": False})
    guards.bind_capture(as_var, val, query)
    record_action("capture", {"query": query, "attr": attr, "as": as_var})
    return _reply({"result": f"captured {{{{{as_var}}}}} = {val!r} (from {attr} of '{query}'). "
                             f"Use {{{{{as_var}}}}} in later steps, never the literal.",
                   "ok": True, "value": val})


@mcp.tool()
def set_picker(values: list):
    """Set picker wheels, one value per wheel from left to right, e.g. a date picker:
    set_picker(["January","1","2000"]). Returns a screenshot."""
    r = _post("/setPicker", {"values": [str(v) for v in values]})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed("setting the picker", r)
    if r.get("ok") is not True:
        return _not_touched("setting the picker", r)
    record_action("set_picker", {"values": values})
    return _reply({"result": f"set_picker {values}", **r})


@mcp.tool()
def drag(x1: float, y1: float, x2: float, y2: float, duration: float = 0.6):
    """Drag from (x1,y1) to (x2,y2) in screenshot pixels, for carousels and partial scrolls that `scroll` cannot
    do. Returns a screenshot."""
    if not common.screen_size_known():
        return _reply({"result": common.NO_SCREENSHOT_YET, "ok": False, "refused": True})
    w, h = common.shot_size["w"], common.shot_size["h"]
    # A point below the screenshot lands in the home-indicator strip, where an upward drag leaves the app.
    if not (0 <= x1 <= w and 0 <= x2 <= w and 0 <= y1 <= h and 0 <= y2 <= h):
        return _reply({"result": f"drag refused: ({x1},{y1})->({x2},{y2}) is outside the {w}x{h} "
                                 f"screenshot. Coordinates are screenshot pixels (x 0..{w}, y 0..{h}); "
                                 f"re-read get_screen and choose points inside it.", "ok": False})
    r = _post("/drag", {"nx1": x1 / w, "ny1": y1 / h, "nx2": x2 / w, "ny2": y2 / h, "duration": duration})
    if r.get("error") == "CLICK_FAILED":
        return _click_failed(f"the drag ({x1},{y1})->({x2},{y2})", r)
    if r.get("ok") is True:
        record_action("drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration": duration})
        return _reply({"result": f"dragged ({x1},{y1})->({x2},{y2})", **r})
    return _not_touched(f"the drag ({x1},{y1})->({x2},{y2})", r)


@mcp.tool()
def back():
    """Tap the navigation bar's back button. A screen without one answers NO_NAV_BACK and nothing happens; then
    tap that screen's own back or close control."""
    r = _post("/back", {"buttonOnly": True})
    if r.get("crashed"):
        return common.crash_result(r)
    if r.get("error") == "CLICK_FAILED":
        return _click_failed("the back tap", r)
    if r.get("ok") is not True and r.get("error") != "NO_NAV_BACK":
        return _not_touched("the back tap", r)
    if r.get("error") == "NO_NAV_BACK":
        return _reply({"result": "NO_NAV_BACK: this screen has no navigation-bar back button, nothing was tapped. Tap "
                                 "its own back or close control (get_screen shows its id / label) instead.", **r})
    record_action("back", {})
    return _reply({"result": "back (nav-bar back button)", **r})


def build_server():
    """The MCP server, with this test's captured values and flow count restored."""
    guards.load_captures()
    _session["flows"] = flows_already_run()
    return mcp


if __name__ == "__main__":
    build_server().run()
