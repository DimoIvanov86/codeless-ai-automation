"""Unit tests for the journal writers' failure reporting — no phone, no server.

    python3 base/test_journal.py

A failed bookkeeping write never passes silently: it reaches the report, a lost action or check keeps the recording
from being promoted, and a lost failed check keeps the verdict from passing.
"""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "base")]

import journal  # noqa: E402
import replay_ai  # noqa: E402
import report_ai  # noqa: E402
import run_ai  # noqa: E402


class FailedWritesAreReported(unittest.TestCase):
    """Each writer is pointed at a DIRECTORY, so its open() fails the way a full or vanished disk would."""

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.unwritable = tmp / "a-directory"
        self.unwritable.mkdir()
        self.step_log = tmp / "steps.jsonl"
        self.journal_path = tmp / "journal.jsonl"
        self.saved = journal.JOURNAL, journal.CL_STEP_LOG, journal.CL_ASSERT_LOG
        journal.JOURNAL = str(self.journal_path)
        journal.CL_STEP_LOG = str(self.step_log)
        journal.CL_ASSERT_LOG = str(tmp / "asserts.jsonl")

    def tearDown(self):
        journal.JOURNAL, journal.CL_STEP_LOG, journal.CL_ASSERT_LOG = self.saved

    def faults(self):
        return run_ai._lines(journal.mint_fault_marker(self.step_log))

    def unsure(self):
        return run_ai._lines(journal.unsure_touch_marker(self.journal_path))

    def quietly(self, call, *args):
        with contextlib.redirect_stderr(io.StringIO()):
            call(*args)

    def test_a_lost_journal_row_is_reported_and_blocks_promotion(self):
        self.journal_path = self.unwritable
        journal.JOURNAL = str(self.unwritable)
        self.quietly(journal.record_action, "tap_element", {"query": "Search"})
        self.assertIn("action not journaled: tap_element", self.faults()[0])
        self.assertEqual(self.unsure(), ["action not journaled: tap_element"])

    def test_a_lost_failed_check_is_named(self):
        journal.CL_ASSERT_LOG = str(self.unwritable)
        self.quietly(journal.log_assert, 4, "Title", True, False)
        self.assertTrue(self.faults()[0].startswith(journal.LOST_FAILED_CHECK + " (step 4)"))
        self.assertEqual(self.unsure(), [journal.LOST_FAILED_CHECK + " (step 4)"])

    def test_a_lost_failed_check_outside_any_step_does_not_decide_the_verdict(self):
        journal.CL_ASSERT_LOG = str(self.unwritable)
        self.quietly(journal.log_assert, 0, "Title", True, False)
        self.assertEqual(self.unsure(), ["check result not logged (step 0)"])

    def test_a_lost_indeterminate_check_is_reported_only(self):
        journal.CL_ASSERT_LOG = str(self.unwritable)
        self.quietly(journal.log_assert, 4, "Title", True, False, True)
        self.assertTrue(self.faults()[0].startswith("indeterminate check result not logged (step 4)"))
        self.assertEqual(self.unsure(), [])

    def test_a_lost_step_verdict_is_reported_only(self):
        self.step_log = self.unwritable   # the fault file sits beside it, as `<step log>.faults`
        journal.CL_STEP_LOG = str(self.unwritable)
        self.quietly(journal.log_step, 2, "pass")
        self.assertTrue(self.faults()[0].startswith(journal.LOST_STEP_VERDICT + " (step 2)"))
        self.assertEqual(self.unsure(), [])

    def test_a_fault_with_a_line_break_stays_one_line(self):
        self.quietly(journal.note_mint_fault, "first\n\nsecond")
        self.assertEqual(self.faults(), ["first  second"])

    def test_a_clean_run_writes_no_fault_file(self):
        journal.record_action("tap_element", {"query": "Search"})
        journal.log_step(1, "pass")
        journal.log_assert(1, "Search", True, True)
        self.assertEqual(self.faults(), [])
        self.assertEqual(self.unsure(), [])


class TheVerdictAndTheRecord(unittest.TestCase):

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.journal_tmp, self.step_log = tmp / "t.jsonl", tmp / "steps.jsonl"

    def judged(self, faults="", unsure="", inherited_faults=0):
        journal.mint_fault_marker(self.step_log).write_text(faults)
        journal.unsure_touch_marker(self.journal_tmp).write_text(unsure)
        rec = {"overall": "pass"}
        with contextlib.redirect_stdout(io.StringIO()):
            run_ai.record_write_faults(rec, self.journal_tmp, self.step_log, inherited_faults)
        return rec

    def test_a_lost_failed_check_makes_a_pass_inconclusive(self):
        rec = self.judged(faults=journal.LOST_FAILED_CHECK + " (step 4) — OSError: disk full\n")
        self.assertEqual(rec["overall"], "inconclusive")

    def test_a_bookkeeping_fault_alone_keeps_the_pass(self):
        rec = self.judged(faults="captured values not saved — OSError: disk full\n")
        self.assertEqual(rec["overall"], "pass")
        self.assertNotIn("unsure_touches", rec)

    def test_a_step_verdict_lost_before_a_resume_blocks_promotion(self):
        rec = self.judged(faults=journal.LOST_STEP_VERDICT + " (step 2) — OSError: disk full\n", inherited_faults=1)
        self.assertEqual(len(rec["unsure_touches"]), 1)

    def test_blank_lines_are_skipped(self):
        rec = self.judged(faults="\nfirst\n\n")
        self.assertEqual(rec["mint_faults"], ["first"])


class TheReport(unittest.TestCase):

    def test_an_incomplete_recording_is_flagged(self):
        rec = {"test_case": "searchArticle", "overall": "pass", "steps": [],
               "unsure_touches": ["action not journaled: tap_element"],
               "mint_faults": ["action not journaled: tap_element — OSError: disk full"]}
        page = report_ai.render([rec])
        self.assertIn("recording incomplete", page)
        self.assertIn("the journal was not promoted", page)
        self.assertEqual(page.count("action not journaled"), 1)

    def test_a_bookkeeping_fault_alone_is_not_an_incomplete_recording(self):
        rec = {"test_case": "searchArticle", "overall": "pass", "steps": [],
               "mint_faults": [journal.LOST_STEP_VERDICT + " (step 2) — OSError: disk full"]}
        page = report_ai.render([rec])
        self.assertIn("bookkeeping fault", page)
        self.assertNotIn("recording incomplete", page)

    def test_a_downgraded_pass_no_longer_says_it_recorded_pass(self):
        rec = {"test_case": "searchArticle", "overall": "inconclusive", "steps": [], "timed_out_after_complete": True,
               "crash_out_of_flow": True, "app_crash": {"type": "EXC", "signal": "SIGSEGV", "file": "x.ips"},
               "unsure_touches": [journal.LOST_FAILED_CHECK + " (step 4)"]}
        page = report_ai.render([rec])
        self.assertNotIn("recorded PASS", page)
        self.assertNotIn("the scenario passed", page)
        self.assertIn("App crash: EXC/SIGSEGV", page)


class TheRescueGetsThePrefixCaptures(unittest.TestCase):
    """A rescue may check a count against a baseline the replayed prefix captured."""

    def test_only_the_prefix_captures_are_handed_over_and_an_older_file_is_replaced(self):
        step_log = Path(tempfile.mkdtemp()) / "searchArticle.jsonl"
        journal.captures_file(step_log, "searchArticle").write_text('{"captured": {"OLD": "9"}, "at": {}}')
        prefix = [{"tool": "capture", "args": {"query": "count", "attr": "count", "as": "COUNT"}},
                  {"tool": "tap_element", "args": {"query": "Search"}}]
        replay_ai._hand_over_captures(prefix, {"{{COUNT}}": "4", "{{OTHER}}": "x"}, step_log, "searchArticle")
        saved = json.loads(journal.captures_file(step_log, "searchArticle").read_text())
        self.assertEqual(saved["captured"], {"COUNT": "4"})


class ServerRestartFault(unittest.TestCase):

    def test_a_timeout_is_named_although_the_log_tail_comes_after_it(self):
        r = subprocess.CompletedProcess([], 1, stdout="  waiting for http://localhost:8200/status ......\n",
                                        stderr="!! TIMEOUT (120 s): the server never logged XCUI_SERVER_READY. "
                                               "Last log lines:\nt = 12.3s Find the app\n")
        self.assertEqual(journal.restart_fault(r), "the server could not be brought back: !! TIMEOUT (120 s): the "
                                                   "server never logged XCUI_SERVER_READY. Last log lines:")

    def test_without_any_output_the_exit_code_is_reported(self):
        self.assertEqual(journal.restart_fault(subprocess.CompletedProcess([], 3, stdout="", stderr="")),
                         "the server could not be brought back: exit 3")


if __name__ == "__main__":
    unittest.main()
