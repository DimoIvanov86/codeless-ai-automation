"""Unit tests for run_suite's session paths — no phone, no server, no child process: every device call and child run
is faked.

    python3 base/test_run_suite.py

What they pin: a pool cut to one phone still gets its report; a phone that fails at the end of a session neither
spares the other phones nor skips the teardown; a test the usage limit stopped is not escalated further; a replay
record with no steps shows no model trace in the report.
"""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "base"), str(REPO / "android"), str(REPO / "ios")]
os.environ.setdefault("CL_SERVER_URL", "http://127.0.0.1:9")   # a call that is not faked must fail at once

import report_ai  # noqa: E402
import run_suite  # noqa: E402

A = "00008030-000A11111111001E"
B = "00008110-000B22222222002E"


def quietly(fn, *args):
    """Run fn(*args) and return what it printed."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args)
    return out.getvalue()


class APoolCutToOnePhone(unittest.TestCase):

    def test_its_children_write_the_report(self):
        dev = run_suite.Device(A, 8200, inject=True)       # one of several phones: its env tells children to skip it
        child_envs = []
        with mock.patch.dict(os.environ, {"CL_NATIVE_REBUILD": "0"}), \
                mock.patch.multiple(run_suite, _load_spec=lambda steps: {}, finish_session=lambda tests: None,
                                    run_test=lambda steps, d, i, opts: child_envs.append(dict(d.env)),
                                    _terminate_app_everywhere=lambda devices: None,
                                    _teardown_servers=lambda udid: None,
                                    _uninstall_everywhere=lambda devices: None):
            quietly(run_suite.run_single, ["a.steps.json"], dev, run_suite.Options())
        self.assertEqual(len(child_envs), 1)
        self.assertNotIn("CL_SKIP_REPORT", child_envs[0])
        self.assertEqual(child_envs[0]["CL_UDID"], A)


class TheEndOfASession(unittest.TestCase):

    def test_a_phone_that_raises_neither_spares_the_others_nor_skips_the_teardown(self):
        devices = [run_suite.Device(A, 8200, inject=True), run_suite.Device(B, 8201, inject=True)]
        calls = []

        def terminate(phones):
            calls.append(("terminate", phones[0].udid))
            if phones[0].udid == A:
                raise ConnectionResetError("phone unplugged")
        with mock.patch.multiple(run_suite, _terminate_app_everywhere=terminate,
                                 _teardown_servers=lambda udid, force=False: calls.append(("stop-all", udid, force)),
                                 _uninstall_everywhere=lambda phones, force=False: calls.append(("uninstall", phones[0].udid, force))):
            printed = quietly(run_suite.stop_everything, devices)
        self.assertEqual(calls, [("terminate", A), ("terminate", B), ("stop-all", A, True),
                                 ("uninstall", A, True), ("uninstall", B, True)])
        self.assertIn("terminate failed: phone unplugged", printed)


class ATestTheUsageLimitStopped(unittest.TestCase):

    def escalate(self, limited_after):
        """The model runs _escalate started, when the usage limit hits after run number `limited_after`."""
        runs = []
        with mock.patch.multiple(run_suite, _run=lambda env: runs.append(env.get("CL_RESUME", "fresh")),
                                 _app_is_midflow=lambda env: True, test_overall=lambda tc: "fail",
                                 _usage_limited=lambda tc: "limit reached" if len(runs) >= limited_after else "",
                                 pin_model=mock.Mock(side_effect=AssertionError("pinned"))):
            printed = quietly(run_suite._escalate, "t", {}, {})
        return runs, printed

    def test_it_gets_no_fresh_run_and_is_not_called_a_real_failure(self):
        runs, printed = self.escalate(limited_after=1)
        self.assertEqual(runs, ["1"])                     # the resume, then nothing
        self.assertNotIn("real failure", printed)

    def test_the_limit_hit_by_the_fresh_run_is_not_a_real_failure_either(self):
        runs, printed = self.escalate(limited_after=2)
        self.assertEqual(runs, ["1", "fresh"])
        self.assertNotIn("real failure", printed)

    def test_without_the_limit_the_fresh_run_follows_and_the_failure_is_real(self):
        runs, printed = self.escalate(limited_after=99)
        self.assertEqual(runs, ["1", "fresh"])
        self.assertIn("real failure", printed)


class AReplayRecordWithNoSteps(unittest.TestCase):

    def test_it_shows_no_model_trace(self):
        with mock.patch.object(report_ai, "actions_html", side_effect=AssertionError("the trace was read")):
            html = report_ai.detail_html({"test_case": "t", "mode": "replay", "overall": "fail", "steps": [],
                                          "error": "the shared flow could not be minted", "is_error": True})
        self.assertNotIn("raw device action trace", html)
        self.assertIn("the shared flow could not be minted", html)

    def test_a_model_run_with_no_steps_still_falls_back_to_its_trace(self):
        with mock.patch.object(report_ai, "actions_html", lambda test_case: "<ol>trace</ol>"):
            html = report_ai.detail_html({"test_case": "t", "overall": "fail", "steps": []})
        self.assertIn("raw device action trace", html)


if __name__ == "__main__":
    unittest.main()
