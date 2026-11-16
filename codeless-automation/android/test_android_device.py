#!/usr/bin/env python3
"""Unit tests for the Android driver's pure logic — no phone, no server. Run: python3 android/test_android_device.py

Covers the covering bars, the visible-only index, the Appium-to-node conversion, the UiSelector quoting, the popup
sweeps, the never-resent touches, and when an Appium search hands the decision to the /source tree resolver.
"""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "base")]
import android_device as ad  # noqa: E402

APP = ad.APP_PACKAGE      # the trees are built for whatever app the driver points at (CL_BUNDLE_ID)
PKG = f'package="{APP}"'

# A neutral app profile for the tests: two covering bars and three popups, two of them closed by shared buttons.
BARS = ("bottom_bar", "status_strip")
BAR_PARTS = BARS + ("tab_", "strip_")
POPUPS = [("tip_overlay", "tap_element", "screen_title"), ("whats_new_title", "tap_element", "btn_ok"),
          ("location_prompt", "tap_element", "btn_no")]
SHARED = {"screen_title", "btn_no", "btn_ok"}
PRE_ACTION = [("whats_new_title", "btn_ok"), ("tip_overlay", "screen_title")]
_saved = {}


def setUpModule():
    _saved.update(bars=ad.COVERING_BAR_IDS, parts=ad.BAR_PART_PREFIXES)
    ad.COVERING_BAR_IDS, ad.BAR_PART_PREFIXES = BARS, BAR_PARTS


def tearDownModule():
    ad.COVERING_BAR_IDS, ad.BAR_PART_PREFIXES = _saved["bars"], _saved["parts"]


def use_popups(case, *modules):
    """Point overlays (and any module that imported its names) at the test popups for one test."""
    import overlays
    values = {"PLATFORM": "android", "INAPP_OVERLAYS": POPUPS, "SHARED_WITH_REQUIRED_TAPS": SHARED,
              "OVERLAY_OWN_TEXTS": set(), "OVERLAY_OWN_ID_PREFIXES": (), "PRE_ACTION_DISMISSES": PRE_ACTION}
    for module in (overlays, *modules):
        for name, value in values.items():
            if hasattr(module, name):
                case.addCleanup(setattr, module, name, getattr(module, name))
                setattr(module, name, value)


def node(cls, rid, bounds, kids="", extra=""):
    return (f'<node class="{cls}" resource-id="{APP}:id/{rid}" {PKG} bounds="{bounds}" '
            f'displayed="true" clickable="true" {extra}>{kids}</node>')


def screen_with_bars():
    """A list running under a status strip (1884-2040) and a bottom bar (2037-2340), plus a dialog window drawn
    over them."""
    rows = (node("android.widget.Button", "row_top", "[0,500][1080,600]")
            + node("android.widget.Button", "row_half", "[0,1800][1080,1950]")
            + node("android.widget.Button", "row_under", "[0,1900][1080,2000]")
            + node("android.widget.Button", "row_under", "[0,1700][1080,1800]"))
    window = node("android.widget.FrameLayout", "root", "[0,0][1080,2340]", kids=(
        node("androidx.recyclerview.widget.RecyclerView", "list", "[0,447][1080,2184]", rows, 'scrollable="true"')
        + node("android.view.ViewGroup", "status_strip", "[0,1884][1080,2040]",
               node("android.widget.ImageView", "strip_button", "[0,1884][120,2040]"))
        + node("android.view.ViewGroup", "bottom_bar", "[0,2037][1080,2340]",
               node("android.widget.FrameLayout", "tab_home", "[0,2040][216,2196]"))))
    dialog = node("android.widget.FrameLayout", "dialog_root", "[0,1500][1080,2340]",
                  node("android.widget.Button", "dialog_ok", "[100,1950][500,2030]"))
    return ad.Screen(f"<hierarchy>{window}{dialog}</hierarchy>", 1080, 2340)


def device():
    d = ad.AndroidDevice(base_url="http://localhost:1", serial="TEST")
    d._size = (1080, 2340)
    return d


def appium_node(rid, bounds, **attrs):
    x1, y1, x2, y2 = bounds
    value = {"text": attrs.pop("text", ""), "rect": {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1},
             "attribute/resource-id": f"{APP}:id/{rid}", "attribute/class": "android.widget.Button",
             "attribute/displayed": "true", "attribute/enabled": "true", "attribute/package": APP}
    value.update({f"attribute/{k}": v for k, v in attrs.items()})
    return ad.node_from_element(value, 0)


class VisiblePart(unittest.TestCase):
    def setUp(self):
        self.s = screen_with_bars()

    def get(self, rid, i=0):
        return [n for n in self.s.nodes if n.id == rid][i]

    def test_row_above_the_bars_is_whole(self):
        self.assertEqual(self.s.visible_part(self.get("row_top")), (0, 500, 1080, 600))

    def test_row_half_under_a_bar_is_cut_at_it(self):
        self.assertEqual(self.s.visible_part(self.get("row_half")), (0, 1800, 1080, 1884))

    def test_row_wholly_under_a_bar_is_hidden_but_on_screen(self):
        self.assertIsNone(self.s.visible_part(self.get("row_under")))
        self.assertIsNotNone(self.s.visible_part(self.get("row_under"), behind_bars=True))

    def test_the_bars_own_controls_stay_visible(self):
        for rid in ("strip_button", "bottom_bar", "tab_home"):
            self.assertIsNotNone(self.s.visible_part(self.get(rid)), rid)

    def test_a_dialog_drawn_over_the_bars_is_not_covered(self):
        self.assertIsNotNone(self.s.visible_part(self.get("dialog_ok")))

    def test_index_counts_only_visible_rows(self):
        both = [self.get("row_under"), self.get("row_under", 1)]
        self.assertEqual(self.s.visible_outermost(both), [self.get("row_under", 1)])

    def test_an_index_past_the_visible_rows_counts_on_through_the_hidden_ones(self):
        d = device()
        self.assertIs(d.resolve(self.s, {"query": "row_under", "index": 0}), self.get("row_under", 1))
        self.assertIs(d.resolve(self.s, {"query": "row_under", "index": 1}), self.get("row_under"))


class NodeFromElement(unittest.TestCase):
    def test_a_missing_attribute_is_empty_not_the_text_none(self):
        n = ad.node_from_element({"attribute/content-desc": None, "attribute/resource-id": None, "text": None,
                                  "rect": {"x": 0, "y": 0, "width": 10, "height": 10}}, 0)
        self.assertEqual((n.desc, n.rid, n.text, n.label), ("", "", "", ""))

    def test_bounds_come_from_the_rect(self):
        self.assertEqual(appium_node("btn", (10, 20, 110, 220)).bounds, (10, 20, 110, 220))

    def test_a_boolean_attribute_reads_like_the_tree(self):
        n = ad.node_from_element({"attribute/displayed": True, "attribute/enabled": False,
                                  "rect": {"x": 0, "y": 0, "width": 10, "height": 10}}, 0)
        self.assertEqual((n.displayed, n.enabled), (True, False))

    def test_a_missing_displayed_attribute_does_not_hide_the_element(self):
        n = ad.node_from_element({"rect": {"x": 0, "y": 0, "width": 10, "height": 10}}, 0)
        self.assertTrue(n.displayed)

    def test_a_field_showing_its_hint_has_an_empty_value(self):
        n = ad.node_from_element({"text": "your password", "attribute/hint": "your password",
                                  "attribute/class": "android.widget.EditText",
                                  "rect": {"x": 0, "y": 0, "width": 10, "height": 10}}, 0)
        self.assertEqual((n.value, n.hint), ("", "your password"))


class IndexFollowsTheShownList(unittest.TestCase):
    def test_an_index_numbers_the_visible_contains_group_when_every_exact_match_is_hidden(self):
        rows = (node("android.widget.Button", "follow", "[0,2400][100,2500]")
                + node("android.widget.Button", "btn_a", "[0,500][100,600]", extra='text="Follow back"')
                + node("android.widget.Button", "btn_b", "[0,700][100,800]", extra='text="Follow now"'))
        s = ad.Screen(f"<hierarchy>{node('android.widget.FrameLayout', 'root', '[0,0][1080,2340]', rows)}</hierarchy>",
                      1080, 2340)
        self.assertEqual(device().resolve(s, {"query": "follow", "index": 0}).id, "btn_a")
        self.assertEqual(device().resolve(s, {"query": "follow", "index": 1}).id, "btn_b")


class McpNeverResendsATouch(unittest.TestCase):
    """android_native_mcp._call retries a call that faulted — except a touch, which may already have landed."""

    def setUp(self):
        import android_native_mcp as mcp
        self.mcp = mcp
        self.calls = []
        fake = device()
        fake.status_ok = lambda: True
        fake.app_running = lambda: True
        mcp._DEVICE["d"] = fake
        self.addCleanup(mcp._DEVICE.clear)
        self.real_sleep, mcp.time.sleep = mcp.time.sleep, lambda s: None
        self.addCleanup(setattr, mcp.time, "sleep", self.real_sleep)
        self.addCleanup(mcp.guards.counters.update, dict(mcp.guards.counters))

    def route(self, path):
        def faulted(d, body):
            self.calls.append(path)
            raise OSError("connection reset")
        self.mcp._ROUTES[path], real = faulted, self.mcp._ROUTES[path]
        self.addCleanup(self.mcp._ROUTES.__setitem__, path, real)

    def test_a_touch_that_faulted_is_answered_click_failed_not_sent_again(self):
        for path, body in (("/back", {}), ("/tap", {"query": "nav_back"}), ("/type", {"text": "a", "focused": True})):
            self.calls.clear()
            self.route(path)
            self.assertEqual(self.mcp._call(path, body)["error"], "CLICK_FAILED", path)
            self.assertEqual(self.calls, [path])

    def test_typing_into_a_named_field_is_retried_once(self):
        self.route("/type")
        with self.assertRaises(OSError):
            self.mcp._call("/type", {"query": "your password", "text": "a"})
        self.assertEqual(self.calls, ["/type", "/type"])

    def test_a_read_that_faulted_is_retried_once(self):
        self.route("/find")
        with self.assertRaises(OSError):
            self.mcp._call("/find", {"query": "btn_next"})
        self.assertEqual(self.calls, ["/find", "/find"])


class ReplaySweepBeforeASharedButton(unittest.TestCase):
    """replay_actions.pre_action_sweep on Android: an optional row on a shared button (btn_ok, btn_no) still gets
    the sweep, so a popup on top is closed before a row meant for another dialog."""

    def setUp(self):
        import replay_actions
        self.r = replay_actions
        use_popups(self, replay_actions)
        self.addCleanup(setattr, replay_actions.time, "sleep", replay_actions.time.sleep)
        replay_actions.time.sleep = lambda s: None
        self.addCleanup(replay_actions.forget_swept_dismisses)

    def sweep(self, up, row):
        taps = []

        waits = self.waits = []

        class Backend:
            last_error = ""
            probe = staticmethod(lambda queries: {q for q in queries if q in up})

            @staticmethod
            def tap_query(q, extra=None):
                taps.append(q)
                up.difference_update({a for a, d in self_r.PRE_ACTION_DISMISSES if d == q})   # the popup closes
                return True
            find_state = staticmethod(lambda q, target="", scope=None: waits.append((q, scope)) or {})
        self_r = self.r
        self.r.pre_action_sweep(Backend(), {"tool": "tap_element", "args": row}, {})
        return taps

    def test_an_optional_shared_button_row_is_swept_first_then_waits_for_its_own_dialog(self):
        self.assertEqual(self.sweep({"whats_new_title"}, {"query": "btn_no", "optional": True}), ["btn_ok"])
        self.assertEqual(self.waits, [("btn_no", {"timeout": 3.0})])

    def test_each_close_is_decided_on_a_fresh_read(self):
        self.assertEqual(self.sweep({"whats_new_title", "tip_overlay"}, {"query": "tab_home"}),
                         ["btn_ok", "screen_title"])
        self.assertEqual(self.waits, [])

    def test_an_optional_yes_button_row_is_swept_first_too(self):
        self.assertEqual(self.sweep({"whats_new_title"}, {"query": "btn_ok", "optional": True}), ["btn_ok"])

    def test_a_sweep_close_that_may_have_landed_does_not_end_the_step(self):
        class Backend:
            last_error = "NO_MATCH"
            probe = staticmethod(lambda queries: {"whats_new_title"})

            @staticmethod
            def tap_query(q, extra=None):
                raise RuntimeError("CLICK_FAILED on tap 'btn_ok'")
        b = Backend()
        self.r.pre_action_sweep(b, {"tool": "tap_element", "args": {"query": "tab_home"}}, {})
        self.assertEqual(b.last_error, "NO_MATCH")     # the step's own error is kept

    def test_nothing_is_tapped_when_no_popup_is_up(self):
        self.assertEqual(self.sweep(set(), {"query": "btn_ok", "optional": True}), [])

    def test_any_other_optional_row_still_skips_the_sweep(self):
        self.assertEqual(self.sweep({"tip_overlay"}, {"query": "btn_cta", "optional": True}), [])


class MintSweep(unittest.TestCase):
    """android_native_mcp._pre_action_sweep: the mint twin of the replay sweep, with the same Android popup list."""

    def setUp(self):
        import android_native_mcp as mcp
        import overlays
        use_popups(self)
        self.addCleanup(setattr, mcp.time, "sleep", mcp.time.sleep)
        mcp.time.sleep = lambda s: None
        self.mcp, self.up, self.taps, self.reads = mcp, set(), [], []
        fake = device()

        def probe(p):
            self.reads.append(1)
            return {"present": [q for q in p["queries"] if q in self.up]}

        def tap(p):
            self.taps.append(p["query"])
            self.up.difference_update({a for a, d in overlays.PRE_ACTION_DISMISSES if d == p["query"]})
            return {"ok": True}
        fake.probe, fake.tap = probe, tap
        mcp._DEVICE["d"] = fake
        self.addCleanup(mcp._DEVICE.clear)

    def test_each_close_is_decided_on_a_fresh_read(self):
        self.up = {"whats_new_title", "tip_overlay"}
        self.mcp._pre_action_sweep("tab_home")
        self.assertEqual(self.taps, ["btn_ok", "screen_title"])
        self.assertEqual(len(self.reads), 2)

    def test_a_popup_whose_close_is_the_agents_own_tap_is_left_to_it(self):
        self.up = {"tip_overlay"}
        self.mcp._pre_action_sweep("screen_title")
        self.assertEqual(self.taps, [])


class ReplayNeverRetriesADoubtfulTouch(unittest.TestCase):
    """android_replay raises when a touch answers CLICK_FAILED or UNEXPECTED_ALERT, so replay_ai records a transient
    divergence instead of trying the recorded label or an overlay-sweep retry — a second touch."""

    def setUp(self):
        import android_replay
        self.backend = android_replay.AndroidBackend.__new__(android_replay.AndroidBackend)
        self.backend.d = device()
        self.backend.last_error, self.backend.last_result = "", {}

    def test_a_click_that_may_have_landed_raises(self):
        self.backend.d.tap = lambda p: {"ok": False, "error": "CLICK_FAILED", "note": "HTTP 500"}
        with self.assertRaises(RuntimeError):
            self.backend.tap_query("nav_back")

    def test_a_tap_blocked_by_an_unknown_dialog_raises(self):
        self.backend.d.tap = lambda p: {"ok": False, "error": "UNEXPECTED_ALERT", "unexpectedAlert": "Update?"}
        with self.assertRaises(RuntimeError):
            self.backend.tap_query("btn_next")

    def test_a_plain_miss_is_still_a_miss(self):
        self.backend.d.tap = lambda p: {"ok": False, "error": "NO_MATCH"}
        self.assertFalse(self.backend.tap_query("btn_next"))

    def test_every_other_replay_touch_the_server_refused_raises(self):
        self.backend._wh = (400, 800)
        self.backend.d.tap = lambda p: ad.touch_answer(False, mode="coord")
        self.backend.d.scroll = lambda p: ad.touch_answer(False)
        self.backend.d.drag = lambda p: ad.touch_answer(False)
        self.backend.d.back = lambda: ad.touch_answer(False)
        for call in (lambda: self.backend.tap_recorded(10, 10), lambda: self.backend.scroll("up"),
                     lambda: self.backend.drag(1, 1, 2, 2, 0.3), lambda: self.backend.back()):
            with self.assertRaises(RuntimeError):
                call()

    def test_a_touch_whose_answer_was_lost_raises(self):
        def lost(p):
            raise OSError("connection reset")
        self.backend.d.scroll = lost
        with self.assertRaises(OSError):
            self.backend.scroll("up")

    def test_a_scroll_that_did_not_happen_is_a_named_miss(self):
        self.backend.d.scroll = lambda p: {"ok": False, "error": "NO_APP"}
        self.assertFalse(self.backend.scroll("up"))
        self.assertEqual(self.backend.last_error, "NO_APP")

    def test_an_anchored_touch_the_server_refused_raises(self):
        self.backend.d.tap_anchored = lambda p: ad.touch_answer(False, x=1, y=1)
        with self.assertRaises(RuntimeError):
            self.backend.tap_anchored("Groups")


class MintMarksAnUnsureTouch(unittest.TestCase):
    """A touch the mint answered CLICK_FAILED is written beside the draft journal, which run_ai reads to refuse the
    promotion (the journal may be missing a touch that landed), and the tool journals nothing."""

    def setUp(self):
        import tempfile
        import journal
        import android_native_mcp as mcp
        self.mcp, self.journal = mcp, journal
        fake = device()
        fake.status_ok = lambda: True
        fake.app_running = lambda: True
        fake.screenshot_png = lambda: (_ for _ in ()).throw(OSError("no screenshot in a test"))
        mcp._DEVICE["d"] = fake
        self.addCleanup(mcp._DEVICE.clear)
        self.addCleanup(mcp.guards.counters.update, dict(mcp.guards.counters))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.draft = Path(tmp.name) / "test.jsonl"
        self.addCleanup(setattr, journal, "JOURNAL", journal.JOURNAL)
        journal.JOURNAL = str(self.draft)

    def route(self, path, answer):
        self.mcp._ROUTES[path], real = (lambda d, body: answer), self.mcp._ROUTES[path]
        self.addCleanup(self.mcp._ROUTES.__setitem__, path, real)

    def test_click_failed_is_marked_beside_the_journal(self):
        self.route("/tap", {"ok": False, "error": "CLICK_FAILED", "note": "HTTP 500"})
        self.mcp._call("/tap", {"query": "nav_back"})
        lines = self.journal.unsure_touch_marker(self.draft).read_text().splitlines()
        self.assertEqual(lines, ["/tap: HTTP 500"])

    def test_a_tool_journals_nothing_after_click_failed(self):
        self.route("/scroll", {"ok": False, "error": "CLICK_FAILED", "note": "HTTP 500"})
        out = json.loads(self.mcp.scroll("up")[0])
        self.assertIn("CLICK_FAILED", out["result"])
        self.assertFalse(self.draft.exists())


class SelfHealRefusesAnUnsureRescue(unittest.TestCase):
    def test_a_rescue_with_an_unanswered_touch_is_not_merged(self):
        import tempfile
        import replay_ai
        with tempfile.TemporaryDirectory() as tmp:
            self.addCleanup(setattr, replay_ai, "JOURNALS_DIR", replay_ai.JOURNALS_DIR)
            replay_ai.JOURNALS_DIR = Path(tmp)
            draft = Path(tmp) / ".tmp" / "zzTest.jsonl"
            draft.parent.mkdir()
            draft.write_text('{"seq": 1, "tool": "tap_element", "args": {"query": "btn_next"}}\n')
            replay_ai.unsure_touch_marker(draft).write_text("the tap on 'nav_back': HTTP 500\n")
            self.assertFalse(replay_ai._self_heal("zzTest", [], ""))


class UiLiteral(unittest.TestCase):
    def test_text_is_quoted_literally(self):
        self.assertEqual(ad._ui_literal("a.b*c"), "\\Qa.b*c\\E")

    def test_a_double_quote_is_escaped_for_the_selector_string(self):
        self.assertEqual(ad._ui_literal('a"b'), '\\Qa\\"b\\E')


class AppiumHandsOverToTheTree(unittest.TestCase):
    def setUp(self):
        self.d = device()

    def test_queries_appium_cannot_express(self):
        for p in ({"query": "x", "container": "card_view"}, {"query": "x", "contains": True},
                  {"query": "x", "index": 0}, {"query": "x", "index": 2},
                  {"query": "x", "target": "com.android.settings"}):
            self.assertIsNone(self.d._appium_matches(p), p)

    def test_a_server_error_is_not_no_match(self):
        self.d._elements = lambda strategy, selector: None
        self.assertIsNone(self.d._appium_matches({"query": "btn_next"}))

    def test_pattern_searches_past_the_deadline_go_to_the_tree(self):
        strategies = []
        self.d._elements = lambda strategy, selector: strategies.append(strategy) or []
        for query in ("Trending", "btn_next", "Trending Now"):
            self.assertIsNone(self.d._appium_matches({"query": query}, deadline=time.monotonic() - 1))
        self.assertEqual(strategies, ["id", "id"])      # only the id-shaped ones' direct id search ran

    def test_the_bars_search_past_the_deadline_goes_to_the_tree(self):
        low = appium_node("row", (0, 1900, 1080, 2000))
        self.d._appium_matches = lambda p, deadline=None: [(low, "el-1")]
        self.d._bars = lambda: self.fail("searched for the bars past the deadline")
        self.assertEqual(self.d._appium_pick({"query": "row"}, deadline=time.monotonic() - 1), "tree")

    def test_an_unreadable_screen_is_a_runtime_error(self):
        with self.assertRaises(RuntimeError):
            ad.Screen("<hierarchy><node", 1080, 2340)

    def test_a_row_overlapping_a_bar_goes_to_the_tree(self):
        bar = appium_node("status_strip", (0, 1884, 1080, 2040))
        self.assertEqual(self.d._reachable(appium_node("row", (0, 1900, 1080, 2000)), [bar]), "tree")

    def test_the_bars_own_controls_are_reachable(self):
        bar = appium_node("bottom_bar", (0, 2037, 1080, 2340))
        self.assertEqual(self.d._reachable(appium_node("tab_home", (0, 2040, 216, 2196)), [bar]),
                         (0, 2040, 216, 2196))

    def test_no_visible_match_goes_to_the_tree(self):
        off = appium_node("btn_cta", (0, 2400, 100, 2500))
        self.d._appium_matches = lambda p, deadline=None: [(off, "el-1")]
        self.d._bars = lambda: []
        self.assertEqual(self.d._appium_pick({"query": "btn_cta"}), "tree")

    def test_a_failed_click_decides_again_from_the_screen_never_taps_blind(self):
        on = appium_node("btn_cta", (0, 500, 100, 600))
        self.d._appium_pick = lambda p, deadline=None: (on, "el-1", (0, 500, 100, 600))
        self.d._accept_permission_in_front = lambda: None
        self.d._session_call = lambda method, path, body=None: (404, {"value": {"error": "stale element reference"}})
        self.d.tap_point = lambda x, y: self.fail("tapped the old point blind")
        self.d._tap_tree = lambda p, deadline: {"ok": True, "via": "tree"}
        self.assertEqual(self.d.tap({"query": "btn_cta"}), {"ok": True, "via": "tree"})

    def test_a_click_that_failed_otherwise_is_not_repeated(self):
        on = appium_node("nav_back", (0, 500, 100, 600))
        self.d._appium_pick = lambda p, deadline=None: (on, "el-1", (0, 500, 100, 600))
        self.d._accept_permission_in_front = lambda: None
        self.d._session_call = lambda method, path, body=None: (500, {"value": {"error": "unknown error"}})
        self.d._tap_tree = lambda p, deadline: self.fail("tapped a second time")
        self.assertEqual(self.d.tap({"query": "nav_back"})["error"], "CLICK_FAILED")

    def test_a_target_that_goes_away_while_settling_is_not_tapped(self):
        s = screen_with_bars()
        row = [n for n in s.nodes if n.id == "row_top"][0]
        answers = iter([row, None, None])        # end has passed: the second look finds nothing either
        self.d.screen = lambda: s
        self.d.drain_permissions = lambda screen: screen
        self.d.resolve = lambda screen, p: next(answers)
        self.d.tap_point = lambda x, y: self.fail("tapped where it was")
        self.assertEqual(self.d._tap_tree({"query": "row_top"}, time.monotonic() - 1)["error"], "NO_MATCH")

    def test_an_unrecognised_dialog_in_front_blocks_the_tap(self):
        self.d._accept_permission_in_front = lambda: True
        self.d._appium_pick = lambda p, deadline=None: self.fail("searched behind the dialog")
        self.assertEqual(self.d.tap({"query": "btn_next"})["error"], "UNEXPECTED_ALERT")

    def test_the_keyboard_top_is_read_from_a_region_of_several_rectangles(self):
        self.d.keyboard_shown = lambda: True
        self.d.adb = lambda *a: "touchable region=SkRegion((0,1446,1080,2340)(0,1300,200,1446))"
        self.assertEqual(self.d.keyboard_top(), 1300)
        self.d.adb = lambda *a: "touchable region=SkRegion((0,1446,1080,2340))"
        self.assertEqual(self.d.keyboard_top(), 1446)

    def test_a_target_that_keeps_disappearing_is_given_up_after_three_looks(self):
        s = screen_with_bars()
        row = [n for n in s.nodes if n.id == "row_top"][0]
        answers = iter([row, None] * 3)
        self.d.screen = lambda: s
        self.d.drain_permissions = lambda screen: screen
        self.d.resolve = lambda screen, p: next(answers)
        self.d.tap_point = lambda x, y: self.fail("tapped where it was")
        self.assertEqual(self.d._tap_tree({"query": "row_top"}, time.monotonic() - 1)["note"],
                         "kept disappearing while settling")

    def test_an_unreadable_screen_after_the_click_does_not_fail_the_tap(self):
        on = appium_node("nav_back", (0, 500, 100, 600))
        reads = iter([ad.Screen("<hierarchy/>", 1080, 2340)])
        self.d._appium_pick = lambda p, deadline=None: (on, "el-1", (0, 500, 100, 600))
        self.d._accept_permission_in_front = lambda: False
        self.d._session_call = lambda method, path, body=None: (200, {})

        def screen():
            try:
                return next(reads)
            except StopIteration:
                raise RuntimeError("/source failed: HTTP 500")
        self.d.screen = screen
        r = self.d.tap({"query": "nav_back", "confirm": True})
        self.assertEqual((r["ok"], r["changed"]), (True, None))

    def test_a_touch_that_got_no_answer_reaches_the_caller(self):
        s = screen_with_bars()
        row = [n for n in s.nodes if n.id == "row_top"][0]
        self.d.screen = lambda: s
        self.d.drain_permissions = lambda screen: screen
        self.d.resolve = lambda screen, p: row
        self.d.keyboard_shown = lambda: False

        def no_answer(method, path, body=None):
            raise OSError("connection reset")
        self.d._session_call = no_answer
        # raised, never a quiet False: the MCP backend answers CLICK_FAILED for it, the replay a transient divergence
        with self.assertRaises(OSError):
            self.d._tap_tree({"query": "row_top"}, time.monotonic() + 1)
        with self.assertRaises(OSError):
            self.d.tap({"ptX": 10, "ptY": 10})

    def test_a_click_that_got_no_answer_reaches_the_caller(self):
        on = appium_node("nav_back", (0, 500, 100, 600))
        self.d._appium_pick = lambda p, deadline=None: (on, "el-1", (0, 500, 100, 600))
        self.d._accept_permission_in_front = lambda: False

        def no_answer(method, path, body=None):
            raise OSError("connection reset")
        self.d._session_call = no_answer
        self.d._tap_tree = lambda p, deadline: self.fail("tapped a second time")
        with self.assertRaises(OSError):
            self.d.tap({"query": "nav_back"})

    def test_an_enter_press_the_server_refused_is_a_click_failed(self):
        self.d._accept_permission_in_front = lambda: False
        self.d._appium_pick = lambda p, deadline=None: None
        self.d.keyboard_shown = lambda: True

        self.d._session_call = lambda method, path, body=None: (500, {})
        self.assertEqual(self.d.tap({"query": "enter", "timeout": 0})["error"], "CLICK_FAILED")

    def test_an_adb_timeout_is_a_runtime_error(self):
        def slow(*a, **k):
            raise ad.subprocess.TimeoutExpired("adb", 1)
        real = ad.subprocess.run
        ad.subprocess.run = slow
        try:
            with self.assertRaises(RuntimeError):
                self.d.adb("shell", "true", timeout=1)
        finally:
            ad.subprocess.run = real

    def test_a_tap_meant_for_the_dialog_itself_is_not_blocked(self):
        self.d._accept_permission_in_front = lambda: True
        self.d._tap_tree = lambda p, deadline: {"ok": True, "via": "tree"}
        r = self.d.tap({"query": "Allow", "target": "com.android.permissioncontroller"})
        self.assertEqual(r, {"ok": True, "via": "tree"})      # another package: the tree path, never refused

    def test_the_first_visible_match_wins(self):
        off = appium_node("btn_cta", (0, -300, 100, -200))
        on = appium_node("btn_cta", (0, 500, 100, 600))
        self.d._appium_matches = lambda p, deadline=None: [(off, "el-1"), (on, "el-2")]
        self.d._bars = lambda: []
        node_, element, box = self.d._appium_pick({"query": "btn_cta"})
        self.assertEqual((element, box), ("el-2", (0, 500, 100, 600)))


if __name__ == "__main__":
    unittest.main(verbosity=1)
