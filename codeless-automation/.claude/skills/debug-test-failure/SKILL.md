---
name: debug-test-failure
description: Find the root cause of a failing codeless test on iOS or Android — a replay that diverged or a model run that failed. Use when handed a failing run, its records or logs, and asked why.
---

# Debug a failing test

## Where the evidence is

- `output/results/divergences/<time>_<test>_step<n>/`: `divergence.txt` (the step and why), `screen.jpg`,
  `describe.json` (the element tree at that moment) and `server.log` (this test's part of the server log).
- `output/results/divergences.csv`: one row per finished replay with `udid` (the phone the diverged action ran
  on), `seq`, `tool`, `note`, `code`, `bucket` and `outcome`. After a candidate's proving run the outcome ends in
  `+candidate-<state>`: `promoted`, `kept`, `rejected`, or `promoted-elsewhere` / `rejected-elsewhere` /
  `replaced-elsewhere` when another phone's run promoted it, removed it, or parked a newer one while this run was
  playing it. `rejected`, `rejected-elsewhere` and `replaced-elsewhere` end in `-live-pass` or `-live-diverged` when
  the live journal was then played.
  `transient` = the server could not read or answer, the target was off screen or covered, a tap was swallowed and
  re-issued, a touch that got no answer or was refused (`CLICK_FAILED`, both platforms), or on Android an unknown
  system dialog (`UNEXPECTED_ALERT`).
  `drift` = the journal no longer matches the app. `none` = a clean replay.
- `output/results/session/<test>.json`: the session record with step verdicts and notes, `mode`, `device`, `error`.
  `output/results/emailable-report.html` renders these plus the replay stability table.
- `output/results/ai/replay_run.json`: the last replay's actions and the answer to each.
- The journal: `journals/<platform>/<folder>/<test>.jsonl`. A healed route waiting to be proven is in
  `.candidates/<test>.jsonl`, with `.candidates/<test>.kept` counting its transient proving runs in a row (the
  third rejects it); a rejected one leaves `.candidates/<test>.remint_needed`. `.rejected/<test>.jsonl` with its
  `.why.txt` holds the last route that was refused: a heal that failed a gate or was built on a journal replaced
  meanwhile, or a candidate that could not be read.
- Server logs: `$TMPDIR/cl_resident_server_<port>.log` (iOS) and `$TMPDIR/cl_android_server_<port>.log` (Android).

## Checklist, in order

1. Which bucket? For `transient`, reproduce once before changing anything:
   `python3 qa.py execute-test <test> --replay replay` replays at $0 and reports the divergence.
   For `drift`, the app or the journal changed.
2. Stale journal? `python3 base/verify_journals.py` lists `STALE` journals (the spec was edited, so the test re-mints
   on its next run) and pending or rejected candidates.
3. A popup on top? Look at `screen.jpg`. A popup that is not in `app/popups.py` takes the touch meant for the screen
   under it, and its close was recorded as a required step. Add it to `app/popups.py` (and to
   `PRE_ACTION_DISMISSES` if it covers the first screen), then re-mint.
4. Content still loading? The target appears a moment after the check gave up: a slow screen or a slow network.
   Repeated runs pass and fail at the same step.
5. Locator drift? Compare the journal's query with `describe.json`. A changed id on a new app build is drift; the
   replay already tries the label recorded at mint, so a miss means both changed.
6. Per-phone difference? A journal minted on one phone that diverges only on another: compare the label text and the
   coordinates (a control past the smaller screen's edge) before blaming timing.
7. A dead check? `expect(value=...)` on an element whose text is in `label`, a `selected` check on a control that
   never flips, a literal that changes per run. Fix the spec, then re-mint once.
8. Test data? A shared account in an unexpected state (already following, a leftover item, an empty list). Fix the
   data, not the test.
9. Server or phone? `busy` or `timeout` cascades, an install that fails on storage, an `unexpectedAlert` in `/status`
   (an OS update prompt), a phone that dropped off USB (`python3 qa.py devices`).
10. `CLICK_FAILED` (both platforms) means a touch got no answer, timed out before its action started, was refused,
    or failed after a preparatory touch (iOS: the note names the original error, such as `TOO_LATE`). It may have
    landed; check `screen.jpg` before calling the journal wrong. `COVERED` means a bar from `covering_bar_ids` or the keyboard was over the target.
11. A real app regression is what is left: the same divergence on every phone, reproducible by hand, on the build
    under test only. Report it.

## Fixing

- Journal drift: `python3 qa.py execute-remint <test>` (archives the old journal first). Never hand-edit a journal.
- Spec problem: edit the spec (a definition edit re-mints once; `_note` edits are free) and run it again.
- Framework problem: judge the fix by the divergence rate in `divergences.csv` on the next runs, not by one pass.
