"""Popups the app shows only sometimes (rating prompts, coachmarks, what's-new dialogs).

A popup listed here is closed by the replay sweep when it gets in the way, and a recorded tap on its close button
is journaled as optional, so a run where the popup does not appear still replays. Empty lists are fine: add an
entry the first time a run trips over a popup. Every table is keyed by platform.
"""

# (anchor, kind, arg)
#   anchor: id or label text that identifies the popup
#   kind:   "tap_element" or "tap_coords"
#   arg:    the close button's label or id, or a point (x, y, "normalized") as fractions of the screen
POPUPS = {
    "ios": [
        # ("Enjoying the app?", "tap_element", "Not Now"),
    ],
    "android": [
        # ("rating_dialog_title", "tap_element", "btn_not_now"),
    ],
}

# Close buttons that are also required taps in some test (a generic "OK").
SHARED_WITH_REQUIRED_TAPS = {"ios": set(), "android": set()}

# Id prefixes of popups whose buttons are never a required step.
CONDITIONAL_DISMISS_ID_PREFIXES = {"ios": (), "android": ()}

# Close buttons of popups that appear a few seconds after the action that causes them: {button: seconds to wait}.
LATE_CONDITIONAL_DISMISSES = {"ios": {}, "android": {}}

# System sheets drawn by another process: (anchor, close label). Used at mint on iOS only.
SYSTEM_SHEET_DISMISSES = {"ios": [], "android": []}

# Texts and id prefixes that belong to a popup besides its anchor and close button.
OVERLAY_OWN_TEXTS = {"ios": set(), "android": set()}
OVERLAY_OWN_ID_PREFIXES = {"ios": (), "android": ()}

# Popups that cover the screen and swallow the next touch (an offer screen right after sign-in): (anchor, close button).
# Replay checks for them before every touch, so keep this list short.
PRE_ACTION_DISMISSES = {"ios": [], "android": []}
