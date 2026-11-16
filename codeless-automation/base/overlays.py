"""Known in-app popups: the lookups replay (sweep, skip) and the mint backends (optional marking) share.

The app's own list lives in app/popups.py. An entry is (anchor, kind, arg): `anchor` identifies the popup on
screen, `kind` is "tap_element" or "tap_coords", and `arg` is the dismiss target (a label or id) or a point —
(x, y) in screenshot pixels, or (x, y, "normalized") as fractions of the screen, which is portable across phones.
"""
import sys

from ai_config import APP_DIR, PLATFORM

sys.path.insert(0, str(APP_DIR))
import popups  # noqa: E402

_KEY = "android" if PLATFORM == "android" else "ios"

POPUPS_BY_PLATFORM = {p: list(popups.POPUPS.get(p) or []) for p in ("ios", "android")}
INAPP_OVERLAYS = POPUPS_BY_PLATFORM[_KEY]

# Labels that are also required taps elsewhere are never skipped by the label-only check below; a tap on one is
# optional only when the mint saw its popup live (the per-step `optional` flag).
SHARED_TAPS_BY_PLATFORM = {p: set(popups.SHARED_WITH_REQUIRED_TAPS.get(p) or ()) for p in ("ios", "android")}
SHARED_WITH_REQUIRED_TAPS = SHARED_TAPS_BY_PLATFORM[_KEY]

CONDITIONAL_DISMISSES = {arg for (_a, kind, arg) in INAPP_OVERLAYS if kind == "tap_element"} - SHARED_WITH_REQUIRED_TAPS
CONDITIONAL_DISMISS_ID_PREFIXES = tuple(popups.CONDITIONAL_DISMISS_ID_PREFIXES.get(_KEY) or ())
LATE_CONDITIONAL_DISMISSES = dict(popups.LATE_CONDITIONAL_DISMISSES.get(_KEY) or {})

# Sheets drawn by another process: their anchor is looked for in SpringBoard's tree, not the app's.
SYSTEM_SHEET_DISMISSES = list(popups.SYSTEM_SHEET_DISMISSES.get(_KEY) or [])

# dismiss target -> the anchors of the popups it closes; a tap is journaled optional when one of them is live.
ANCHORS_FOR_TARGET = {}
for (_anchor, _kind, _arg) in INAPP_OVERLAYS:
    if _kind == "tap_element":
        ANCHORS_FOR_TARGET.setdefault(_arg, []).append(_anchor)

OVERLAY_OWN_TEXTS = set(popups.OVERLAY_OWN_TEXTS.get(_KEY) or ())
OVERLAY_OWN_ID_PREFIXES = tuple(popups.OVERLAY_OWN_ID_PREFIXES.get(_KEY) or ())

PRE_ACTION_BY_PLATFORM = {p: list(popups.PRE_ACTION_DISMISSES.get(p) or []) for p in ("ios", "android")}
PRE_ACTION_DISMISSES = PRE_ACTION_BY_PLATFORM[_KEY]


def is_conditional_dismiss(q):
    return q in CONDITIONAL_DISMISSES or q.startswith(CONDITIONAL_DISMISS_ID_PREFIXES)


def belongs_to_overlay(q):
    """True when a step's query or anchor is part of a known popup, so the pre-action sweep must leave it alone."""
    if not q:
        return False
    # On Android a button other dialogs share may be for a different popup, so it does not count as this one's.
    shared = SHARED_WITH_REQUIRED_TAPS if PLATFORM == "android" else set()
    if q in OVERLAY_OWN_TEXTS or q.startswith(OVERLAY_OWN_ID_PREFIXES):
        return True
    for anchor, _kind, arg in INAPP_OVERLAYS:
        if isinstance(arg, str) and (q == anchor or (q == arg and q not in shared)):
            return True
    return False
