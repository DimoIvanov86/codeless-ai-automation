"""Unit tests for run_ai's decisions before and after a model run, and for what qa execute-remint and
verify_journals do around them — no phone, no server, no model.

    python3 base/test_run_ai.py

What they pin: a malformed spec stops before anything is spent, and a two-phone spec with no second phone before a
flow is minted; a promoted journal is put in place in one rename, under the lock, together with the parked heal it
supersedes; a pass that is not promoted says why; the referee is asked only when its verdict could cache the route;
the under-verified report never suggests copying a route by hand, and a route that only drops a repeated check is
not refused; qa execute-remint puts an archived
journal back under that lock unless another journal arrived; verify_journals survives a file removed while it reads
and fails a journal line that is no object.
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO), str(REPO / "base")]
os.environ.setdefault("CL_SERVER_URL", "http://127.0.0.1:9")   # a call that is not faked must fail at once

import qa  # noqa: E402
import run_ai  # noqa: E402
import verify_journals  # noqa: E402

KEY = "unitTestNoSuchCase"
ROUTE = [{"tool": "launch"}, {"tool": "tap_element", "args": {"query": "search_button"}},
         {"tool": "expect", "args": {"query": "page_title"}}]


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def printed(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args)
    return out.getvalue()


def parked_folder_is_locked(live):
    """Whether some process holds the lock a replay's judgement of `live`'s parked candidate takes."""
    probe = os.open(live.parent / ".candidates", os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(probe)
    return False


class TmpProject(unittest.TestCase):
    """A run whose journal and recording live in a temporary folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.live = self.tmp / "journals/ios/examples" / f"{KEY}.jsonl"
        self.run_ = run_ai.ModelRun(
            spec={}, phone2=None, resume=False, test_case=KEY, title="", order=0, journal_key=KEY, sha="abc",
            journal_tmp=self.tmp / "journals/ios/.tmp" / f"{KEY}.jsonl",
            step_log=self.tmp / "session/.steps" / f"{KEY}.jsonl",
            assert_log=self.tmp / "session/.asserts" / f"{KEY}.jsonl")
        for name, value in (("journal_path", lambda *_a, **_k: self.live), ("journal_is_clean", lambda _p: True),
                            ("rel_to_repo", str)):
            patcher = mock.patch.object(run_ai, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class AMalformedSpec(unittest.TestCase):

    def test_what_build_prompt_would_trip_over_is_named(self):
        step = {"action": "a", "expected": "e"}
        for spec, named in (([step], "not an object"),
                            ({"steps": [step]}, "`title`"),
                            ({"title": "t"}, "`steps`"),
                            ({"title": "t", "steps": ["tap Search"]}, "step 1 is not an object"),
                            ({"title": "t", "steps": [{"flow": "login_email"}, {"expected": "e"}]}, "step 2 has no `action`"),
                            ({"title": "t", "steps": [{"action": "a"}]}, "step 1 has no `expected`"),
                            ({"title": "t", "steps": [{"action": None, "expected": "e"}]}, "step 1's `action`"),
                            ({"title": "t", "steps": [{"action": "a", "expected": ["e"]}]}, "step 1's `expected`")):
            with self.subTest(spec=spec):
                self.assertIn(named, run_ai._spec_defect(spec))

    def test_a_spec_that_can_be_read_has_no_defect(self):
        for spec in ({"title": "t", "steps": []},                      # no steps: minted from the title alone
                     {"title": "t", "steps": [{"flow": "login_email"}, {"action": "a", "expected": "e"}]}):
            with self.subTest(spec=spec):
                self.assertEqual(run_ai._spec_defect(spec), "")

    def stopped(self, spec, **patches):
        """check_spec's exit code and output; minting a flow would raise."""
        def no_flow_mint(_spec):
            raise AssertionError("a flow was minted")
        out = io.StringIO()
        with mock.patch.multiple(run_ai, ensure_flows=no_flow_mint, required_flow=lambda _spec: None, **patches), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            run_ai.check_spec(spec)
        return stop.exception.code, out.getvalue()

    def test_it_stops_the_run_before_a_flow_is_minted(self):
        code, out = self.stopped({"title": "t", "steps": [3]})
        self.assertEqual(code, 2)
        self.assertIn("malformed", out)

    def test_a_two_phone_spec_without_a_second_phone_stops_before_a_flow_is_minted(self):
        spec = {"title": "t", "second_device": {"role": "guest"}, "steps": [{"action": "a", "expected": "e"}]}
        code, out = self.stopped(spec, PLATFORM="ios", second_device_env=lambda: None)
        self.assertEqual(code, 2)
        self.assertIn("no second phone", out)


class AFreshMintReplacesTheJournal(TmpProject):
    """A replay on another phone reads the journal without the lock: it gets the old journal or the new one, whole."""

    def promote(self):
        with mock.patch.object(run_ai, "route_self_containment_error", lambda *_a: ""):
            return printed(run_ai.promote_journal, self.run_, {"overall": "pass"}, False, set())

    def test_a_reader_of_the_old_journal_still_reads_all_of_it(self):
        write_rows(self.live, ROUTE)                          # no header: stale, so the new recording replaces it
        write_rows(self.run_.journal_tmp, ROUTE[:2])
        old = self.live.read_text()
        with open(self.live) as reader:
            self.assertIn("journal promoted", self.promote())
            self.assertEqual(reader.read(), old)              # replaced by a rename, never written over
        self.assertEqual(self.live.read_text(), self.run_.journal_tmp.read_text())

    def test_the_parked_heal_it_supersedes_goes_with_it_under_the_lock(self):
        write_rows(self.run_.journal_tmp, ROUTE)
        parked = self.live.parent / ".candidates"
        for leftover in (f"{KEY}.jsonl", f"{KEY}.kept", f"{KEY}.remint_needed", "anotherTest.kept"):
            write_rows(parked / leftover, [])
        locked, forget = [], run_ai.forget_parked_heal
        with mock.patch.object(run_ai, "forget_parked_heal",
                               lambda live: locked.append(parked_folder_is_locked(live)) or forget(live)):
            self.promote()
        self.assertEqual(locked, [True])
        self.assertEqual([p.name for p in parked.iterdir()], ["anotherTest.kept"])    # another test's count stays


class AnUnderVerifiedRun(TmpProject):
    """The run made one check; the cached journal of the same spec makes three."""

    OTHER_CHECK = {"tool": "expect", "args": {"query": "article_body"}}

    def verified(self, cached_checks):
        """check_verification's (output, missing checks) against a cached journal that makes `cached_checks`."""
        spec_file = self.tmp / f"{KEY}.steps.json"
        spec_file.write_text(json.dumps({"title": "t", "steps": []}))
        header = {"v": 2, "spec_sha": "sha"}
        write_rows(self.live, [header, *ROUTE[:2], *cached_checks])
        write_rows(self.run_.journal_tmp, [header, *ROUTE])
        write_rows(self.run_.assert_log, [{"step": 1, "query": "page_title", "ok": True}])
        rec = {"overall": "pass", "steps": [{"n": 1, "verdict": "pass"}]}
        out = io.StringIO()
        with mock.patch.multiple(run_ai, STEPS_FILE=spec_file, spec_sha=lambda _p: "sha",
                                 referee_verdict=mock.Mock(side_effect=AssertionError("the referee was asked"))), \
                contextlib.redirect_stdout(out):
            _same_spec, missing = run_ai.check_verification(rec, {"steps": []}, KEY, self.run_.journal_tmp,
                                                            self.run_.assert_log)
        return out.getvalue(), missing

    def test_the_report_shows_both_routes_and_never_a_copy_command(self):
        report, missing = self.verified([ROUTE[2], self.OTHER_CHECK, self.OTHER_CHECK])
        self.assertEqual(len(missing), 1)
        self.assertIn("under-verified", report)
        self.assertIn(str(self.run_.journal_tmp), report)
        self.assertNotIn("cp ", report)
        self.assertIn("never copy it over the journal by hand", report)

    def test_a_route_that_only_drops_a_repeated_check_is_not_refused(self):
        report, missing = self.verified([ROUTE[2], ROUTE[2], ROUTE[2]])
        self.assertEqual(missing, set())
        self.assertNotIn("under-verified", report)
        self.assertIn("no reason to refuse it", report)

    def test_such_a_route_is_promoted_when_it_is_leaner(self):
        header = {"v": 2, "spec_sha": "abc"}
        write_rows(self.live, [header, *ROUTE, ROUTE[2]])
        write_rows(self.run_.journal_tmp, [header, *ROUTE])
        with mock.patch.object(run_ai, "route_self_containment_error", lambda *_a: ""):
            said = printed(run_ai.promote_journal, self.run_, {"overall": "pass", "under_verified": "1/2 checks ran"},
                           True, set())
        self.assertIn("journal promoted", said)


class APassThatIsNotPromotedSaysWhy(TmpProject):

    def promote(self, rec, self_contained=""):
        with mock.patch.object(run_ai, "route_self_containment_error", lambda *_a: self_contained):
            return printed(run_ai.promote_journal, self.run_, rec, False, set())

    def test_each_reason_is_printed_and_nothing_is_promoted(self):
        write_rows(self.run_.journal_tmp, ROUTE)
        for rec, self_contained, named in (
                ({"overall": "pass", "app_crash": {"type": "crash"}}, "", "the app crashed"),
                ({"overall": "pass", "timed_out_after_complete": True}, "", "timed out after finishing"),
                ({"overall": "pass", "reconciled_from_steps": True}, "", "rebuilt from the step verdicts"),
                ({"overall": "pass"}, "it launches twice", "cannot replay on its own: it launches twice")):
            with self.subTest(named=named):
                said = self.promote(rec, self_contained)
                self.assertIn("journal not promoted: ", said)
                self.assertIn(named, said)
                self.assertFalse(self.live.exists())

    def test_a_run_without_a_recording(self):
        self.assertIn("the run wrote no recording", self.promote({"overall": "pass"}))

    def test_a_failed_run_says_nothing_and_promotes_nothing(self):
        write_rows(self.run_.journal_tmp, ROUTE)
        self.assertEqual(self.promote({"overall": "fail"}), "")
        self.assertFalse(self.live.exists())


class TheRefereeAtTheCheckGate(TmpProject):
    """The referee is a paid call whose only power is to lift the check gate: it is asked only when that would cache
    the route."""

    def asked(self, rec, same_spec=False, missing=frozenset()):
        write_rows(self.run_.journal_tmp, ROUTE)
        referee = mock.Mock(return_value=None)
        with mock.patch.multiple(run_ai, referee_verdict=referee, route_self_containment_error=lambda *_a: ""), \
                contextlib.redirect_stdout(io.StringIO()):
            run_ai.promote_journal(self.run_, rec, same_spec, set(missing))
        return referee.called

    def test_a_route_that_swaps_one_check_for_another_is_put_to_it_too(self):
        self.assertTrue(self.asked({"overall": "pass"}, same_spec=True, missing={"expect article_body"}))

    def test_its_verdict_lifts_the_gate_when_the_referee_decides(self):
        write_rows(self.run_.journal_tmp, ROUTE)
        with mock.patch.multiple(run_ai, route_self_containment_error=lambda *_a: "",
                                 _referee_overrides={KEY: {"promote": True}}, referee_verdict=lambda *_a: None):
            said = printed(run_ai.promote_journal, self.run_, {"overall": "pass"}, True, {"expect article_body"})
        self.assertIn("journal promoted", said)

    def test_a_passing_run_refused_only_for_its_checks_is_put_to_the_referee(self):
        self.assertTrue(self.asked({"overall": "pass", "under_verified": "1/3 checks ran"}))

    def test_a_run_that_would_not_be_cached_anyway_is_not(self):
        for rec in ({"overall": "fail", "under_verified": "1/3 checks ran"},
                    {"overall": "pass", "under_verified": "1/3 checks ran", "app_crash": {"type": "crash"}}):
            with self.subTest(rec=rec):
                self.assertFalse(self.asked(rec))

    def test_a_run_the_gate_does_not_refuse_is_not(self):
        self.assertFalse(self.asked({"overall": "pass"}))


class AFailedReMintGetsItsArchivedJournalBack(unittest.TestCase):
    """qa execute-remint puts the archived journal back when the re-mint promoted nothing — under the lock, and never
    over a journal a run on another phone promoted in the meantime."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.live = self.tmp / "journals/ios/examples" / f"{KEY}.jsonl"
        self.archived = self.tmp / "archive" / f"{KEY}.jsonl"
        write_rows(self.archived, ROUTE)

    def test_it_goes_back_while_the_parked_folder_is_held(self):
        locked, put = [], qa.put_journal
        with mock.patch.object(qa, "put_journal", lambda source, live: locked.append(parked_folder_is_locked(live)) or put(source, live)):
            self.assertTrue(qa._restore_archived(self.archived, self.live))
        self.assertEqual(locked, [True])
        self.assertEqual(self.live.read_text(), self.archived.read_text())

    def test_a_journal_promoted_meanwhile_is_left_alone(self):
        @contextlib.contextmanager
        def locked_after_another_phones_mint(live):
            write_rows(live, [{"tool": "launch"}])
            yield
        with mock.patch.object(qa, "parked_files_locked", locked_after_another_phones_mint):
            self.assertFalse(qa._restore_archived(self.archived, self.live))
        self.assertEqual(self.live.read_text(), json.dumps({"tool": "launch"}) + "\n")


class TheVerifierAndFilesItCannotRead(unittest.TestCase):
    """A replay or a re-mint on another phone removes a marker or a journal between the listing and the read: that is
    no finding. A journal line that is no JSON object is one."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_a_journal_deleted_meanwhile_has_no_recording_issues(self):
        self.assertEqual(verify_journals._recording_issues(self.tmp / "gone.jsonl"), ([], []))

    def test_a_marker_removed_meanwhile_reads_as_not_there(self):
        self.assertIsNone(verify_journals._marker_text(self.tmp / "gone.kept"))

    def test_a_line_that_is_json_but_no_object_is_a_recording_bug_not_a_crash(self):
        journal = self.tmp / "t.jsonl"
        journal.write_text('{"v": 2}\n3\n')
        with mock.patch.object(verify_journals, "JOURNALS", self.tmp):
            fails, _notes = verify_journals._recording_issues(journal)
        self.assertIn("not valid JSON lines", fails[0])

    def test_a_kept_candidate_is_listed_with_its_count(self):
        parked = self.tmp / "ios" / ".candidates"
        write_rows(parked / "t.jsonl", [])
        (parked / "t.kept").write_text("2\n")
        with mock.patch.object(verify_journals, "JOURNALS", self.tmp), \
                mock.patch.object(verify_journals, "_flow_required_notes", lambda: []):
            (note,) = verify_journals._stale_and_flagged([])
        self.assertIn("CANDIDATE t", note)
        self.assertIn("2 proving run(s)", note)


if __name__ == "__main__":
    unittest.main()
