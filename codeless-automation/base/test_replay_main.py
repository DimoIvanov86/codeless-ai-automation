"""Unit tests for replay_ai.main and the candidate journal's proving runs — no phone, no server, no model.

    python3 base/test_replay_main.py

What they pin: how many proving runs a parked candidate gets and what each outcome does to it; a candidate another
phone judged, replaced or removed first is left to that phone; a journal or a candidate that cannot be read; the
lock around judging and parking; a heal parked only on the journal it was built on; a tap the rescue repeated kept
once; a re-issued tap excusing only the divergence right after it; an error outside an action still leaving a
record.
"""
import contextlib
import fcntl
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "base"), str(REPO / "android"), str(REPO / "ios")]
os.environ.setdefault("CL_SERVER_URL", "http://127.0.0.1:9")   # a call that is not faked must fail at once

import replay_actions  # noqa: E402
import replay_ai  # noqa: E402
from test_replay_registry import FakeClock  # noqa: E402


def tap(query):
    return {"tool": "tap_element", "args": {"query": query}}


def expect(query):
    return {"tool": "expect", "args": {"query": query}}


def journal_text(rows):
    return "".join(json.dumps(line) + "\n" for line in [{"v": 2, "spec_sha": "sha"}, *rows])


class Phone:
    """A phone showing a fixed set of elements: a tap on a visible one lands, a check of a missing one fails.
    `busy` is what the server's busy check answers; `on_first_tap` runs once, while the journal is being played."""

    def __init__(self, on_screen=(), busy=False):
        self.on_screen, self.busy = set(on_screen), busy
        self.taps, self.terminated = [], False
        self.last_error, self.last_result = "", {}
        self.on_first_tap = None

    def _post(self, path, body):
        return {"found": False}

    def tap_query(self, query, extra=None):
        if self.on_first_tap:
            hook, self.on_first_tap = self.on_first_tap, None
            hook()
        self.taps.append(query)
        self.last_error = "" if query in self.on_screen else "NO_MATCH"
        return query in self.on_screen

    def present(self, query, visible_only=False, target="", scope=None):
        return query in self.on_screen

    def find_state(self, query, target="", scope=None):
        return {"found": query in self.on_screen}

    def scroll_to(self, query, center=False):
        return False

    def accept_alert(self, wait=None):
        return ""

    def probe(self, queries, scope="app"):
        return set()

    def main_busy(self):
        return self.busy

    def server_log(self):
        return Path("/nonexistent/server.log")

    def terminate(self):
        self.terminated = True

    def close(self):
        pass


class MainTest(unittest.TestCase):
    """Runs replay_ai.main for the spec `t` on `self.phone`, with its journals in a temporary folder.
    `self.records` gets the session records main writes, as (test, failure fields)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.journals = self.tmp / "journals"
        self.parked = self.journals / ".candidates"
        self.phone = Phone()
        self.records = []
        clock = FakeClock()
        for owner, name, fake in (
                (replay_ai, "time", clock),
                (replay_actions, "time", clock),
                (replay_ai, "PLATFORM", "ios"),
                (replay_actions, "PLATFORM", "ios"),
                (replay_ai, "STEPS_FILE", self.tmp / "t.steps.json"),
                (replay_ai, "OUT", self.tmp / "replay_run.json"),
                (replay_ai, "JOURNALS_DIR", self.journals),
                (replay_ai, "journal_path", lambda test_case, steps=None: self.journals / f"{test_case}.jsonl"),
                (replay_ai, "ensure_native_server", lambda: True),
                (replay_ai, "ensure_flows", lambda spec: (True, "")),
                (replay_ai, "IOSBackend", lambda: self.phone),
                (replay_ai, "test_overall", lambda test_case: None),
                (replay_ai, "log_divergence", lambda *row: None),
                (replay_ai, "save_divergence_evidence", lambda *args: "divergences/folder"),
                (replay_ai, "write_session_record", self.write_session_record),
                (replay_ai, "_model_run", self.no_model_run),
                (replay_ai.runner, "spec_sha", lambda path: "sha"),
                (replay_actions, "make_subs", lambda spec: {})):
            patcher = mock.patch.object(owner, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def no_model_run(self, tier, resume, flows_done=0):
        raise AssertionError("a unit test must never start a model run")

    def write_session_record(self, spec, test_case, dt, executed, failure=None):
        self.records.append((test_case, failure or {}))

    def run_main(self, live, candidate=None, no_rescue=True):
        """Write the spec and its live journal (and parked candidate), then run main. `live` / `candidate` are rows;
        None leaves that file as the test wrote it."""
        replay_ai.STEPS_FILE.write_text(json.dumps({"test_case": "t", "title": "T", "steps": []}))
        for rows, path in ((live, self.journals / "t.jsonl"), (candidate, self.parked / "t.jsonl")):
            if rows is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(journal_text(rows))
        env = {"CL_NO_RESCUE": "1" if no_rescue else "0", "SESSION_TAG": "", "CL_TRACE_AFTER": ""}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
            replay_ai.main()

    def result(self):
        return json.loads(replay_ai.OUT.read_text())


class AParkedCandidatesProvingRuns(MainTest):
    """A parked candidate survives a transient proving run, but the MAX_KEPT_RUNS-th in a row rejects it; a clean run
    promotes it and a drift rejects it at once. One of another spec version is deleted, one that cannot be read is
    set aside unplayed, and one that another phone judged, replaced or removed while it was played is left to that
    phone."""

    ROWS = [tap("Send"), expect("Sent")]                 # the candidate
    LIVE = ROWS + [expect("Sent")]                       # the live journal: another route to the same end
    NEWER = [tap("Send"), tap("Send"), expect("Sent")]   # what another phone's rescue parks meanwhile

    def prove(self, busy=True, sent=False, meanwhile=None, candidate=None):
        """One proving run on a phone of its own. 'Sent' never shows unless `sent`; a miss while the phone is `busy`
        is a transient divergence, on an idle phone a drift. `meanwhile` is what another phone's replay did to the
        parked files while this one was playing the candidate."""
        self.phone = Phone({"Send", "Sent"} if sent else {"Send"}, busy=busy)
        self.phone.on_first_tap = meanwhile
        self.run_main(self.LIVE, candidate=candidate or self.ROWS)
        return self.result().get("candidate")

    def kept_runs(self):
        marker = self.parked / "t.kept"
        return marker.read_text().strip() if marker.exists() else None

    def test_the_third_transient_proving_run_in_a_row_rejects_it_and_flags_a_re_mint(self):
        self.assertEqual((self.prove(), self.kept_runs()), ("kept", "1"))
        self.assertEqual((self.prove(), self.kept_runs()), ("kept", "2"))
        self.assertTrue((self.parked / "t.jsonl").exists())
        self.assertEqual(self.prove(), "rejected-live-diverged")     # rejected, then the live journal was played
        self.assertEqual((self.kept_runs(), (self.parked / "t.jsonl").exists()), (None, False))
        self.assertIn(f"{replay_ai.MAX_KEPT_RUNS} proving runs in a row ended on a transient divergence",
                      (self.parked / "t.remint_needed").read_text())

    def test_a_clean_proving_run_promotes_it_and_forgets_the_earlier_ones(self):
        self.assertEqual(self.prove(), "kept")
        self.assertEqual(self.prove(busy=False, sent=True), "promoted")
        self.assertIsNone(self.kept_runs())
        self.assertEqual((self.journals / "t.jsonl").read_text(), journal_text(self.ROWS))

    def test_a_drift_rejects_it_at_once_and_forgets_the_earlier_runs(self):
        self.assertEqual((self.prove(), self.kept_runs()), ("kept", "1"))
        self.assertEqual(self.prove(busy=False), "rejected-live-diverged")
        self.assertEqual((self.kept_runs(), (self.parked / "t.jsonl").exists()), (None, False))

    def test_a_live_journal_that_passes_after_a_rejection_clears_the_re_mint_flag(self):
        self.phone = Phone({"Send", "Sent"})
        self.run_main([tap("Send")], candidate=[tap("Gone")])         # the candidate drifts, the live journal passes
        self.assertEqual((self.result()["candidate"], self.result()["overall"]), ("rejected-live-pass", "pass(replay)"))
        self.assertFalse((self.parked / "t.remint_needed").exists())

    def test_a_candidate_of_another_spec_version_is_deleted_with_its_count(self):
        self.assertEqual(self.prove(), "kept")
        with mock.patch.object(replay_ai.runner, "spec_sha", lambda path: "edited"), \
                mock.patch.object(replay_ai, "fallback_to_model", lambda why, test_case: {}):
            self.assertIsNone(self.prove())          # nothing to play: the live journal is of the old version too
        self.assertEqual((self.kept_runs(), (self.parked / "t.jsonl").exists()), (None, False))

    def test_a_candidate_that_cannot_be_read_is_set_aside_and_the_live_journal_is_played(self):
        good_header = json.dumps({"v": 2, "spec_sha": "sha"})
        for unreadable in (good_header + "\n<<<<<<< HEAD\n", "<<<<<<< HEAD\n" + good_header + "\n", "3\n", ""):
            with self.subTest(candidate=unreadable):
                self.parked.mkdir(parents=True, exist_ok=True)
                (self.parked / "t.jsonl").write_text(unreadable)
                (self.parked / "t.kept").write_text("1\n")
                self.phone = Phone({"Send", "Sent"})
                self.run_main(self.LIVE)
                self.assertEqual((self.result()["overall"], self.result().get("candidate")), ("pass(replay)", None))
                self.assertEqual(list(self.parked.iterdir()), [])
                self.assertIn("cannot be read", (self.journals / ".rejected" / "t.why.txt").read_text())

    def test_a_candidate_that_cannot_be_removed_does_not_stop_the_replay(self):
        self.parked.mkdir(parents=True)
        (self.parked / "t.jsonl").write_text(journal_text(self.ROWS).replace("sha", "another version"))
        self.phone = Phone({"Send", "Sent"})
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("read-only folder")):
            self.run_main(self.LIVE)
        self.assertEqual(self.result()["overall"], "pass(replay)")

    # Two phones prove the candidate of a shared flow in the same minute. `meanwhile` is what the other phone's run
    # did while this one was still playing the candidate; this run's result then says nothing about what is parked.

    def promoted_elsewhere(self):
        (self.parked / "t.jsonl").replace(self.journals / "t.jsonl")

    def rejected_elsewhere(self):
        (self.parked / "t.jsonl").unlink()

    def replaced_elsewhere(self):
        (self.parked / "t.jsonl").write_text(journal_text(self.NEWER))

    def test_a_clean_run_of_a_candidate_promoted_elsewhere_stays_a_pass(self):
        self.assertEqual(self.prove(busy=False, sent=True, meanwhile=self.promoted_elsewhere), "promoted-elsewhere")
        self.assertEqual(self.result()["overall"], "pass(replay)")

    def test_a_clean_run_of_a_candidate_rejected_elsewhere_stays_a_pass(self):
        self.assertEqual(self.prove(busy=False, sent=True, meanwhile=self.rejected_elsewhere), "rejected-elsewhere")
        self.assertEqual(self.result()["overall"], "pass(replay)")

    def test_a_divergence_on_a_candidate_rejected_elsewhere_plays_the_live_journal(self):
        self.assertEqual(self.prove(busy=False, meanwhile=self.rejected_elsewhere), "rejected-elsewhere-live-diverged")
        self.assertFalse((self.parked / "t.remint_needed").exists())  # this run rejected nothing

    def test_a_newer_candidate_parked_meanwhile_is_neither_promoted_nor_played(self):
        self.assertEqual(self.prove(busy=False, sent=True, meanwhile=self.replaced_elsewhere), "replaced-elsewhere")
        self.assertEqual((self.parked / "t.jsonl").read_text(), journal_text(self.NEWER))
        self.assertEqual((self.journals / "t.jsonl").read_text(), journal_text(self.LIVE))
        self.assertEqual(self.prove(meanwhile=self.replaced_elsewhere, candidate=self.ROWS),
                         "replaced-elsewhere-live-diverged")
        # the live journal's rows up to the miss; the newer candidate would have tapped twice first
        self.assertEqual([row["tool"] for row in self.result()["executed"]], ["tap_element", "expect"])

    def test_a_candidate_the_loader_removed_after_the_check_is_left_to_that_phone(self):
        judge = replay_ai._judge_own_candidate

        def removed_first(run, cpath, bucket):                        # another phone's load_journal, without the lock
            cpath.unlink()
            return judge(run, cpath, bucket)
        with mock.patch.object(replay_ai, "_judge_own_candidate", removed_first):
            self.assertEqual(self.prove(busy=False, sent=True), "rejected-elsewhere")
        self.assertEqual(self.result()["overall"], "pass(replay)")

    def test_the_judgement_holds_the_parked_folder(self):
        def judged_while_locked(run, cpath, bucket):
            second = os.open(self.parked, os.O_RDONLY)
            self.addCleanup(os.close, second)
            with self.assertRaises(BlockingIOError):                  # another phone's judgement would wait here
                fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "kept"
        with mock.patch.object(replay_ai, "_judge_own_candidate", judged_while_locked):
            self.assertEqual(self.prove(), "kept")
        free = os.open(self.parked, os.O_RDONLY)
        self.addCleanup(os.close, free)
        fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)              # and it is free again afterwards


class AJournalThatCannotBeRead(MainTest):
    """A line that is no JSON object (a merge conflict left in the file): the journal counts as missing, and the
    result file says why."""

    def replay(self, bad_line):
        self.journals.mkdir(parents=True)
        (self.journals / "t.jsonl").write_text(json.dumps({"v": 2, "spec_sha": "sha"}) + "\n" + bad_line + "\n")
        with mock.patch.object(replay_ai, "fallback_to_model", lambda why, test_case: {"why": why}):
            self.run_main(None)
        return self.result()

    def test_a_line_that_is_not_json(self):
        result = self.replay("<<<<<<< HEAD")
        self.assertEqual(result["overall"], "fell-back-to-model")
        self.assertIn("cannot be read", result["fallback"]["why"])

    def test_a_line_that_is_json_but_no_object(self):
        self.assertIn("cannot be read", self.replay("3")["reason"])


class AHealIsParkedOnlyOnTheJournalItWasBuiltOn(MainTest):
    """The rescue runs for minutes; a mint, a re-mint or another phone's promotion may replace the journal meanwhile."""

    LIVE = [tap("A"), tap("B"), expect("Done")]

    def setUp(self):
        super().setUp()
        self.live = self.journals / "t.jsonl"
        self.live.parent.mkdir(parents=True)
        self.live.write_text(journal_text(self.LIVE))
        self.staging = self.journals / ".t.merged.jsonl"
        self.staging.write_text("{}\n")
        self.built_on = replay_ai._sha(self.live.read_text())

    def park(self, prefix):
        return replay_ai._park_candidate(self.staging, self.live, prefix, self.built_on)

    def test_a_heal_of_the_journal_that_is_still_live_is_parked(self):
        self.assertEqual(self.park(self.LIVE[:2]), self.parked / "t.jsonl")
        self.assertEqual((self.parked / "t.jsonl").read_text(), "{}\n")

    def test_a_journal_replaced_during_the_rescue_gets_no_heal(self):
        self.live.write_text(journal_text(self.LIVE[:2]))
        self.assertIsNone(self.park(self.LIVE[:2]))
        self.assertTrue(self.staging.exists() and not (self.parked / "t.jsonl").exists())

    def test_a_journal_that_does_not_begin_with_the_played_rows_gets_no_heal(self):
        self.assertIsNone(self.park([tap("Other")]))

    def test_the_mark_of_a_swallowed_tap_is_not_part_of_the_comparison(self):
        self.assertIsNotNone(self.park([self.LIVE[0], dict(self.LIVE[1], swallowed=True)]))

    def test_a_newly_parked_candidate_starts_its_proving_runs_afresh(self):
        self.parked.mkdir()
        (self.parked / "t.kept").write_text("2\n")
        self.park(self.LIVE[:1])
        self.assertFalse((self.parked / "t.kept").exists())

    def test_parking_waits_for_a_judgement_in_progress(self):
        self.parked.mkdir()
        held = os.open(self.parked, os.O_RDONLY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)                              # another phone is judging
        parker = threading.Thread(target=self.park, args=(self.LIVE[:1],))
        parker.start()
        parker.join(0.3)
        self.assertTrue(parker.is_alive() and self.staging.exists())
        fcntl.flock(held, fcntl.LOCK_UN)
        parker.join(5)
        self.assertEqual((self.parked / "t.jsonl").read_text(), "{}\n")


class ARescueThatPassed(MainTest):
    """_self_heal merges the rows the replay played with the rescue's own and parks the route as a candidate."""

    LIVE = [tap("A"), tap("Old"), expect("Done")]
    RESCUE = [tap("New"), expect("Done")]

    def heal(self, built_on=None):
        live = self.journals / "t.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(journal_text(self.LIVE))
        recording = self.journals / ".tmp" / "t.jsonl"
        recording.parent.mkdir(exist_ok=True)
        recording.write_text("".join(json.dumps(row) + "\n" for row in self.RESCUE))
        replay_ai.STEPS_FILE.write_text(json.dumps({"test_case": "t", "title": "T", "steps": []}))
        with mock.patch.object(replay_ai, "journal_is_clean", lambda path: True), \
                mock.patch.object(replay_ai.runner, "route_self_containment_error", lambda path, spec: ""), \
                contextlib.redirect_stdout(io.StringIO()):
            return replay_ai._self_heal("t", self.LIVE[:1], built_on or replay_ai._sha(live.read_text()))

    def test_the_merged_route_is_parked_beside_the_untouched_journal(self):
        self.assertTrue(self.heal())
        rows = [json.loads(line) for line in (self.parked / "t.jsonl").read_text().splitlines()]
        self.assertEqual([row.get("tool") for row in rows], [None, "tap_element", "tap_element", "expect"])
        self.assertEqual((self.journals / "t.jsonl").read_text(), journal_text(self.LIVE))

    def test_a_heal_built_on_another_journal_goes_to_the_rejected_folder(self):
        self.assertFalse(self.heal(built_on="the journal as it was before a re-mint"))
        self.assertFalse((self.parked / "t.jsonl").exists())
        self.assertIn("the live journal changed", (self.journals / ".rejected" / "t.why.txt").read_text())


class ATapTheRescueRepeated(unittest.TestCase):
    """The replay saw its last tap swallowed and handed over; the model made the same tap again."""

    def kept(self, prefix, suffix):
        with contextlib.redirect_stdout(io.StringIO()):
            return replay_ai._without_repeated_tap(prefix, suffix)

    def test_it_is_kept_once(self):
        self.assertEqual(self.kept([dict(tap("Next"), swallowed=True)], [tap("Next"), expect("Done")]), [expect("Done")])

    def test_a_tap_the_replay_did_not_see_swallowed_stays(self):
        suffix = [tap("Next"), expect("Done")]
        self.assertEqual(self.kept([tap("Next")], suffix), suffix)

    def test_an_optional_close_is_never_dropped(self):
        close = {"tool": "tap_element", "args": {"query": "Close", "optional": True}}
        self.assertEqual(self.kept([dict(close, swallowed=True)], [close]), [close])


class ATapTheAppSwallowed(MainTest):
    """The first tap on 'Next' changes nothing; 'Done' shows only after `lands_on` taps."""

    def phone_where_next_lands_on(self, lands_on):
        phone = Phone({"Next"})
        tap_query = phone.tap_query

        def tap(query, extra=None):
            landed = tap_query(query, extra)
            if phone.taps.count("Next") >= lands_on:
                phone.on_screen.add("Done")
            return landed
        phone.tap_query = tap
        return phone

    def test_it_is_tapped_again_and_only_the_next_miss_is_excused(self):
        self.phone = self.phone_where_next_lands_on(2)
        self.run_main([tap("Next"), expect("Done"), expect("Gone")])
        self.assertIn("after re-issuing the swallowed tap", self.result()["executed"][1]["note"])
        self.assertEqual(self.result()["bucket"], "transient")        # an idle phone: only the re-tap excuses it

    def test_a_miss_further_on_is_a_drift(self):
        self.phone = self.phone_where_next_lands_on(2)
        self.run_main([tap("Next"), expect("Done"), expect("Done"), expect("Gone")])
        self.assertEqual(self.result()["bucket"], "drift")

    def test_a_tap_that_stays_swallowed_is_marked_for_the_heal(self):
        self.phone = self.phone_where_next_lands_on(99)
        handed = []

        def resume_handoff(reason, prefix, test_case, bucket="drift", subs=None):
            handed.extend(prefix)
            return {"model_overall": "fail"}
        with mock.patch.object(replay_ai, "resume_handoff", resume_handoff):
            self.run_main([tap("Next"), expect("Done")], no_rescue=False)
        self.assertEqual(handed, [dict(tap("Next"), swallowed=True)])


class AReissuedTap(unittest.TestCase):
    """A tap that had to be re-issued excuses only a divergence on the action right after the one it rescued."""

    def excuses(self, retap_at, executed):
        run = replay_ai.ReplayRun({}, "t", [], {}, None, diverged="missed", retap_at=retap_at, executed=[{}] * executed)
        return replay_ai._retap_excuses(run)

    def test_the_divergence_right_after_it_is_transient(self):
        self.assertEqual(self.excuses(retap_at=3, executed=5), 1)     # tap 3 re-issued for action 4, action 5 diverged

    def test_a_divergence_later_in_the_run_is_judged_on_its_own(self):
        self.assertEqual(self.excuses(retap_at=3, executed=9), 0)

    def test_a_run_without_a_re_tap(self):
        self.assertEqual(self.excuses(retap_at=None, executed=5), 0)


class AnErrorOutsideAnAction(MainTest):

    def test_it_leaves_a_failed_session_record_that_names_the_error(self):
        self.phone = Phone({"A"})

        def broken_hand_off(run, result):
            raise RuntimeError("the hand-over broke")
        with mock.patch.object(replay_ai, "hand_off", broken_hand_off):
            self.run_main([tap("A")])
        self.assertEqual(self.result()["overall"], "error")
        self.assertEqual(self.records, [("t", {"error": "replay error: RuntimeError: the hand-over broke",
                                               "is_error": True})])
        self.assertTrue(self.phone.terminated)

    def test_an_unrescued_divergence_is_a_failed_record_without_the_error_flag(self):
        self.phone = Phone({"A"})
        self.run_main([tap("A"), tap("Gone")])
        self.assertEqual(self.result()["overall"], "diverged(no-rescue)")
        (test, failure), = self.records
        self.assertEqual(test, "t")
        self.assertNotIn("is_error", failure)


class ARowWithoutArgs(MainTest):

    def test_the_miss_after_it_is_an_ordinary_divergence(self):
        self.run_main([{"tool": "handle_alert", "args": None}, expect("Gone")])
        self.assertEqual(self.result()["bucket"], "drift")
        self.assertNotIn("exception", self.result()["diverged"])

    def test_its_fingerprint_does_not_break_it(self):
        self.run_main([{"tool": "handle_alert", "args": None, "fp": {"label": "Allow"}}])
        self.assertEqual(self.result()["overall"], "pass(replay)")


class ANewPassOverAJournal(MainTest):

    def test_it_forgets_what_the_sweep_closed_in_the_pass_before(self):
        replay_actions._PRESWEPT.add("btn_close")
        self.phone = Phone({"A"})
        self.run_main([tap("A")])
        self.assertEqual(replay_actions._PRESWEPT, set())


if __name__ == "__main__":
    unittest.main()
