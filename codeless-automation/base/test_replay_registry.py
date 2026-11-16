"""Unit tests for the replay's per-tool handler registry (replay_actions) — no phone, no server: a fake backend
answers.

    python3 base/test_replay_registry.py
"""
import ast
import inspect
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "base"), str(REPO / "android"), str(REPO / "ios")]

import journal  # noqa: E402
import replay_actions  # noqa: E402
import replay_evidence  # noqa: E402
from android_replay import AndroidBackend  # noqa: E402
from ios_replay import IOSBackend  # noqa: E402

# Tools the replay loop prepares for. Kept here on purpose: a change to the flags must be a deliberate edit of both.
EXPECTED_SWEEP = {"tap_element", "tap_coords", "tap_anchored", "reveal_and_tap", "type_text", "scroll", "scroll_to",
                  "drag"}
EXPECTED_PREWAIT = {"tap_element", "type_text", "expect", "capture", "ensure_selected", "expect_delta"}


def journaled_tools(path):
    """Every tool name a mint backend writes to a journal: the literal first argument of each `record_action(...)` call."""
    return set(re.findall(r'record_action\(\s*"([a-z_]+)"', path.read_text()))


def backend_attrs_used():
    """Every attribute the replay reads on a backend: `b.x`, `b2.x`, `run.b.x`, `self.b.x` (and the b2 forms)."""
    nodes = [node for name in ("replay_ai.py", "replay_actions.py", "replay_evidence.py")
             for node in ast.walk(ast.parse((REPO / "base" / name).read_text()))]
    used = set()
    for node in nodes:
        if not isinstance(node, ast.Attribute):
            continue
        owner = node.value
        if isinstance(owner, ast.Name) and owner.id in ("b", "b2"):
            used.add(node.attr)
        elif isinstance(owner, ast.Attribute) and owner.attr in ("b", "b2") \
                and isinstance(owner.value, ast.Name) and owner.value.id in ("run", "self"):
            used.add(node.attr)
    return used


def backend_attrs(cls):
    """The class's attributes plus the instance attributes its __init__ sets."""
    attrs = set(dir(cls))
    for node in ast.walk(ast.parse(inspect.getsource(cls.__init__).strip())):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            attrs.add(node.attr)
    return attrs


class FakeClock:
    """Stands in for the replay modules' `time` so the handlers' polling windows pass instantly."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    monotonic = time

    def sleep(self, seconds):
        self.now += seconds

    def strftime(self, fmt):
        return "00-00-00"


class FakeBackend:
    """The replay primitives the handlers under test call, answering from a fixed screen."""

    def __init__(self, elements=None, tap_ok=True, tap_error=""):
        self.elements = elements or {}      # query -> /find answer
        self.tap_ok, self.tap_error = tap_ok, tap_error
        self.taps, self.present_queries = [], []
        self.last_error, self.last_result = "", {}

    def tap_query(self, query, extra=None):
        self.taps.append(query)
        self.last_error = "" if self.tap_ok else (self.tap_error or "NO_MATCH")
        return self.tap_ok

    def find_state(self, query, target="", scope=None):
        return self.elements.get(query, {"found": False})

    def present(self, query, visible_only=False, target="", scope=None):
        self.present_queries.append(query)
        return self.elements.get(query, {}).get("found") is True

    def scroll_to(self, query, center=False):
        return False

    def accept_alert(self, wait=None):
        return ""

    def probe(self, queries, scope="app"):
        return set()


class AndroidLikeBackend(FakeBackend):
    """A tap the server refused the way android_device does (CLICK_FAILED): AndroidBackend's own rule raises it."""

    def tap_query(self, query, extra=None):
        self.taps.append(query)
        r = {"ok": False, "error": "CLICK_FAILED", "note": "the server refused the touch"}
        self.last_error = r["error"]
        AndroidBackend._never_retried(r, f"tap '{query}'")
        return False


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self._time = replay_actions.time
        replay_actions.time = FakeClock()
        replay_actions._PRESWEPT.clear()

    def tearDown(self):
        replay_actions.time = self._time

    def test_every_journaled_tool_has_a_handler(self):
        for backend in (REPO / "ios" / "ios_native_mcp.py", REPO / "android" / "android_native_mcp.py"):
            tools = journaled_tools(backend)
            self.assertTrue(tools, f"no record_action calls parsed from {backend.name}")
            self.assertEqual(set(), tools - set(replay_actions._ACTIONS), f"{backend.name} journals tools replay cannot run")

    def test_backends_have_every_attribute_replay_uses(self):
        used = backend_attrs_used()
        self.assertIn("base", used)
        for cls in (IOSBackend, AndroidBackend):
            self.assertEqual(set(), used - backend_attrs(cls), f"{cls.__name__} lacks attributes the replay uses")

    def test_unknown_tool_diverges(self):
        ok, note = replay_actions.replay_action(FakeBackend(), "no_such_tool", {}, {})
        self.assertFalse(ok)
        self.assertIn("unknown tool no_such_tool", note)

    def test_loop_flags_come_from_the_registry(self):
        self.assertEqual(EXPECTED_SWEEP, set(replay_actions.PRE_SWEEP_TOOLS))
        self.assertEqual(EXPECTED_PREWAIT, set(replay_actions.PREWAIT_TOOLS))

    def test_tap_element_success(self):
        b = FakeBackend()
        ok, note = replay_actions.replay_action(b, "tap_element", {"query": "search_button"}, {})
        self.assertTrue(ok, note)
        self.assertEqual(["search_button"], b.taps)

    def test_tap_element_failure_is_a_divergence(self):
        b = FakeBackend(tap_ok=False)
        ok, note = replay_actions.replay_action(b, "tap_element", {"query": "search_button"}, {})
        self.assertFalse(ok)
        self.assertIn("NO_MATCH", note)

    def test_expect_label_passes_on_the_label(self):
        b = FakeBackend({"page_title": {"found": True, "label": "Appium (software)", "value": ""}})
        ok, note = replay_actions.replay_action(b, "expect", {"query": "page_title", "label": "Appium"}, {})
        self.assertTrue(ok, note)

    def test_expect_value_fails_on_a_label_element(self):
        b = FakeBackend({"page_title": {"found": True, "label": "Appium (software)", "value": ""}})
        ok, note = replay_actions.replay_action(b, "expect", {"query": "page_title", "value": "Appium"}, {})
        self.assertFalse(ok)
        self.assertIn("expect failed", note)

    def test_capture_then_placeholder_is_substituted(self):
        b = FakeBackend({"result_title": {"found": True, "label": "Appium"}, "Appium": {"found": True}})
        subs = {}
        ok, note = replay_actions.replay_action(b, "capture", {"query": "result_title", "attr": "label", "as": "TITLE"}, subs)
        self.assertTrue(ok, note)
        self.assertEqual("Appium", subs["{{TITLE}}"])
        ok, note = replay_actions.replay_action(b, "expect", {"query": "{{TITLE}}"}, subs)
        self.assertTrue(ok, note)
        self.assertEqual("Appium", b.present_queries[0])

    def test_android_click_failed_is_never_retried(self):
        b = AndroidLikeBackend()
        with self.assertRaises(RuntimeError) as caught:
            replay_actions.replay_action(b, "tap_element", {"query": "search_button"}, {})
        self.assertEqual(["search_button"], b.taps)          # one touch, no fallback re-tap
        # the replay loop records a raised action as this note, and the divergence must count as transient
        note = f"exception during tap_element: RuntimeError: {caught.exception}"
        self.assertIn("CLICK_FAILED", note)
        self.assertEqual("transient", replay_evidence.bucket_of(note))


class PickerRedactionTest(unittest.TestCase):
    def test_date_of_birth_is_redacted(self):
        self.assertEqual("{{BIRTHDAY}}", journal._redact_args("set_picker", {"values": ["June", "15", "1990"]})["values"])

    def test_other_pickers_keep_their_values(self):
        self.assertEqual(["Large", "Blue"], journal._redact_args("set_picker", {"values": ["Large", "Blue"]})["values"])


if __name__ == "__main__":
    unittest.main()
