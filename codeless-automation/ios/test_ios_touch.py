"""iOS touches that may have landed are never sent again, and the client always outwaits the server. No phone and no
server: a fake transport answers.

    python3 -m unittest discover -s ios -p 'test_*.py'
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "ios"), str(REPO / "base")]

import ios_native_mcp  # noqa: E402
import ios_replay  # noqa: E402
import ios_timeouts  # noqa: E402
import journal  # noqa: E402

import replay_ai  # noqa: E402

# Every route the iOS client calls. /status is answered off the main thread, so it is not listed.
ROUTES = ("/tap", "/tapAnchored", "/revealAndTap", "/scroll", "/scrollTo", "/drag", "/setPicker", "/back", "/find",
          "/describe", "/probe", "/permission", "/terminate", "/launch", "/screenshot", "/type")


def server_holds(route, bound):
    """The longest the server may hold a route: /tap can run a lean pass and then a full pass, each within the
    bound; /type has its own typing bound, which grows with the text up to 150 s (xcui-server README)."""
    if route == "/tap":
        return 2 * bound
    if route == "/type":
        return 150
    return bound


class FakeResponse:
    def __init__(self, body):
        self.body = json.dumps(body).encode()
        self.status = 200

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeTransport:
    """Answers /status; for `path`, the first request raises a read timeout when `lost`, else answers `first`; every
    later request answers `body`."""

    def __init__(self, path, body, first=None, lost=False):
        self.path, self.body, self.first, self.lost, self.sent = path, body, first, lost, []

    def urlopen(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        route = "/" + url.split("/", 3)[-1]
        if route == "/status":
            return FakeResponse({"ready": True})
        if route == "/screenshot":
            raise OSError("no screenshot in a test")
        self.sent.append(route)
        if route == self.path and self.sent.count(route) == 1:
            if self.lost:
                raise TimeoutError("read timed out")
            if self.first is not None:
                return FakeResponse(self.first)
        return FakeResponse(self.body)


class SequenceTransport(FakeTransport):
    """Answers `path` from `answers` in order; an answer that is an exception is raised instead."""

    def __init__(self, path, answers):
        super().__init__(path, {})
        self.answers = list(answers)

    def urlopen(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        route = "/" + url.split("/", 3)[-1]
        if route == "/status":
            return FakeResponse({"ready": True, "mainBusy": False})
        if route == "/screenshot":
            raise OSError("no screenshot in a test")
        self.sent.append(route)
        answer = self.answers.pop(0) if route == self.path and self.answers else {"ok": True}
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(answer)


class Draft(unittest.TestCase):
    """A temporary draft journal, so the unsure marker and journaled rows can be checked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.draft = Path(tmp.name) / "draft.jsonl"
        for patch in (mock.patch.object(journal, "JOURNAL", str(self.draft)),
                      mock.patch.object(ios_native_mcp.time, "sleep", lambda s: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def unsure(self):
        marker = journal.unsure_touch_marker(self.draft)
        return marker.read_text() if marker.exists() else ""

    def post(self, transport, path, obj):
        with mock.patch.object(ios_native_mcp.urllib.request, "urlopen", transport.urlopen):
            return ios_native_mcp._post(path, obj)


class MintTouch(Draft):
    def test_a_lost_tap_is_not_resent_and_marked_unsure(self):
        transport = FakeTransport("/tap", {"ok": True}, lost=True)
        r = self.post(transport, "/tap", {"query": "search_button"})
        self.assertEqual(["/tap"], transport.sent)
        self.assertEqual("CLICK_FAILED", r["error"])
        self.assertIn("/tap", self.unsure())

    def test_a_lost_find_is_retried(self):
        transport = FakeTransport("/find", {"ok": True, "found": True}, lost=True)
        r = self.post(transport, "/find", {"query": "search_button"})
        self.assertEqual(["/find", "/find"], transport.sent)
        self.assertTrue(r["found"])
        self.assertEqual("", self.unsure())

    def test_a_server_timeout_on_a_touch_is_click_failed(self):
        transport = FakeTransport("/scroll", {"ok": False, "error": "timeout"})
        r = self.post(transport, "/scroll", {"direction": "up"})
        self.assertEqual("CLICK_FAILED", r["error"])
        self.assertIn("/scroll", self.unsure())

    def test_a_timeout_that_says_nothing_was_touched_is_a_plain_miss(self):
        transport = FakeTransport("/tap", {"ok": False, "error": "timeout", "tapped": False})
        r = self.post(transport, "/tap", {"query": "search_button"})
        self.assertEqual("timeout", r["error"])
        self.assertEqual("", self.unsure())

    def test_a_timeout_after_the_action_started_counts_as_made(self):
        transport = FakeTransport("/tap", {"ok": False, "error": "timeout", "tapped": True, "done": True})
        self.assertTrue(self.post(transport, "/tap", {"query": "search_button"})["ok"])
        self.assertEqual("", self.unsure())

    def test_a_reveal_then_a_stall_is_click_failed(self):
        transport = FakeTransport("/revealAndTap", {"ok": False, "error": "timeout", "tapped": True, "done": False})
        r = self.post(transport, "/revealAndTap", {"query": "play"})
        self.assertEqual("CLICK_FAILED", r["error"])
        self.assertIn("/revealAndTap", self.unsure())

    def test_too_late_after_a_preparatory_touch_is_unsure_and_not_retried(self):
        transport = FakeTransport("/tap", {"ok": False, "error": "TOO_LATE", "tapped": True})
        with mock.patch.object(ios_native_mcp.catalog, "lookup", lambda query, limit=6: ["search_button_alt"]), \
                mock.patch.object(ios_native_mcp.urllib.request, "urlopen", transport.urlopen):
            out = json.loads(ios_native_mcp.tap_element("search_button")[0])
        self.assertIn("CLICK_FAILED", out["result"])
        self.assertEqual(["/tap"], transport.sent)          # no catalog retry
        self.assertIn("TOO_LATE", self.unsure())
        self.assertFalse(self.draft.exists())

    def test_a_tool_journals_nothing_after_click_failed(self):
        transport = FakeTransport("/drag", {"ok": True}, lost=True)
        with mock.patch.dict(ios_native_mcp.common.shot_size, {"w": 400, "h": 800}), \
                mock.patch.object(ios_native_mcp.urllib.request, "urlopen", transport.urlopen):
            out = json.loads(ios_native_mcp.drag(10, 10, 10, 300)[0])
        self.assertIn("CLICK_FAILED", out["result"])
        self.assertFalse(self.draft.exists())

    def test_a_success_without_done_is_accepted_and_journaled(self):
        for tool, route, answer, call in (
                ("set_picker", "/setPicker", {"ok": True, "done": False}, lambda: ios_native_mcp.set_picker(["A"])),
                ("scroll_to", "/scrollTo", {"ok": True, "done": False, "steps": 0},
                 lambda: ios_native_mcp.scroll_to("Footer"))):
            transport = FakeTransport(route, answer)
            with mock.patch.object(ios_native_mcp.urllib.request, "urlopen", transport.urlopen):
                call()
            self.assertIn(f'"tool": "{tool}"', self.draft.read_text())
        self.assertEqual("", self.unsure())

    def test_tap_element_journals_a_tap_that_timed_out_after_its_action(self):
        transport = FakeTransport("/tap", {"ok": False, "error": "timeout", "tapped": True, "done": True,
                                           "id": "search_button"})
        with mock.patch.object(ios_native_mcp.urllib.request, "urlopen", transport.urlopen):
            ios_native_mcp.tap_element("search_button")
        self.assertIn('"tool": "tap_element"', self.draft.read_text())
        self.assertEqual("", self.unsure())

    def test_focused_typing_is_never_resent_but_field_typing_is(self):
        transport = FakeTransport("/type", {"ok": True}, lost=True)
        r = self.post(transport, "/type", {"query": "", "text": "abc", "focused": True})
        self.assertEqual("CLICK_FAILED", r["error"])
        self.assertEqual(["/type"], transport.sent)
        transport = FakeTransport("/type", {"ok": True}, lost=True)
        self.assertTrue(self.post(transport, "/type", {"query": "Search", "text": "abc"})["ok"])
        self.assertEqual(["/type", "/type"], transport.sent)

    def test_scroll_to_and_permission_are_resent_after_a_lost_answer(self):
        for route in ("/scrollTo", "/permission"):
            transport = FakeTransport(route, {"ok": True}, lost=True)
            self.assertTrue(self.post(transport, route, {})["ok"])
            self.assertEqual([route, route], transport.sent)
        self.assertEqual("", self.unsure())

    def test_busy_then_a_lost_answer_is_click_failed(self):
        transport = SequenceTransport("/tap", [{"ok": False, "error": "busy"}, TimeoutError("read timed out")])
        r = self.post(transport, "/tap", {"query": "search_button"})
        self.assertEqual("CLICK_FAILED", r["error"])
        self.assertEqual(["/tap", "/tap"], transport.sent)
        self.assertIn("/tap", self.unsure())


class ReplayTouch(unittest.TestCase):
    def replay(self, transport, call):
        with mock.patch.object(ios_replay.urllib.request, "urlopen", transport.urlopen):
            return call(ios_replay.IOSBackend())

    def test_a_lost_tap_raises_and_is_not_resent(self):
        transport = FakeTransport("/tap", {"ok": True}, lost=True)
        with self.assertRaises(RuntimeError) as caught:
            self.replay(transport, lambda b: b.tap_query("search_button"))
        self.assertIn("CLICK_FAILED", str(caught.exception))
        self.assertEqual(["/tap"], transport.sent)

    def test_a_server_timeout_on_a_touch_raises(self):
        transport = FakeTransport("/tapAnchored", {"ok": False, "error": "timeout"})
        with self.assertRaises(RuntimeError) as caught:
            self.replay(transport, lambda b: b.tap_anchored("Lists ("))
        self.assertIn("CLICK_FAILED", str(caught.exception))

    def test_a_touch_that_did_not_happen_keeps_its_code(self):
        transport = FakeTransport("/scroll", {"ok": False, "error": "TOO_LATE"})
        backend = ios_replay.IOSBackend()
        with mock.patch.object(ios_replay.urllib.request, "urlopen", transport.urlopen):
            self.assertFalse(backend.scroll("up"))
        self.assertEqual("TOO_LATE", backend.last_error)

    def test_a_crash_after_a_touch_raises_without_a_fallback_tap(self):
        transport = FakeTransport("/tap", {"ok": False, "crashed": True, "exception": "NSInternalInconsistency",
                                           "tapped": True})
        with mock.patch.object(ios_replay.urllib.request, "urlopen", transport.urlopen):
            with self.assertRaises(RuntimeError) as caught:
                replay_ai.replay_action(ios_replay.IOSBackend(), "tap_element", {"query": "search_button"}, {})
        self.assertIn("CLICK_FAILED", str(caught.exception))
        self.assertEqual(["/tap"], transport.sent)

    def test_a_timeout_after_the_action_started_counts_as_made(self):
        transport = FakeTransport("/tap", {"ok": False, "error": "timeout", "tapped": True, "done": True})
        self.assertTrue(self.replay(transport, lambda b: b.tap_query("search_button")))
        self.assertEqual(["/tap"], transport.sent)


class ClientOutwaitsTheServer(unittest.TestCase):
    def test_every_route_at_every_bound(self):
        for seconds in range(5, 61):
            with mock.patch.dict(os.environ, {"CL_MAIN_TIMEOUT": str(seconds)}):
                bound = ios_timeouts.main_timeout()
                self.assertEqual(seconds, bound)
                for route in ROUTES:
                    self.assertGreater(ios_timeouts.client_timeout(route), server_holds(route, bound), (route, seconds))

    def test_out_of_range_values_are_clamped(self):
        for raw, want in (("2", 5), ("500", 60), ("abc", 25)):
            with mock.patch.dict(os.environ, {"CL_MAIN_TIMEOUT": raw}):
                self.assertEqual(want, ios_timeouts.main_timeout(), raw)


if __name__ == "__main__":
    unittest.main()
