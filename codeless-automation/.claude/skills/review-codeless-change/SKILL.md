---
name: review-codeless-change
description: >-
  Review a change to this framework (base/, ios/, android/, app/, specs, journals, skills, docs) the same way every
  time — the automatic checks, two code-reviewer agents on the final state, a third that verifies their findings, for
  at most three rounds. Use before committing framework work or when asked to review it.
---

# Review a framework change

## 1. Automatic checks

All of them must pass:

```bash
sh hooks/unit_tests.sh
python3 hooks/lint_gate.py
python3 rules.py --check
python3 skills_index.py --check
python3 base/verify_journals.py
```

`verify_journals.py` fails on a plaintext credential or a recording bug and prints notes per journal (stale journals,
flows without a journal, candidates waiting to be proven). Answer every note on a journal this change created or
re-minted.

## 2. What the reviewer reads

- `git diff HEAD` and every untracked file the commit adds (`git status --short`), not a summary of them.
- Files outside the diff that state the same facts: `docs/`, the skills, comments, `qa.py`, the other platform's
  code. Grep the changed name, setting or number across the repo.
- The journals the change touches, action by action.

Give the reviewer what to check, not the author's description of what was done.

## 3. Checklist

Launch two `code-reviewer` agents (`.claude/agents/code-reviewer.md`) in parallel: one on correctness (bugs, edge
cases, error paths, timing), one on consistency (docs and skills versus code, iOS versus Android, mint versus replay).
Each answers, with file:line:

1. Shared code (`base/`, overlays, journal, replay): does iOS or Android behave differently after the change?
2. Mint versus replay: do the mint tools and the replay handlers apply the same rules (popup closes and `optional`,
   index numbering, visibility and covering)? A new journaled tool needs a handler in `base/replay_actions.py`;
   `base/test_replay_registry.py` checks that.
3. Changed facts: does the old version of anything the change alters still appear in code, docs, skills, messages
   or `qa.py doctor`?
4. Journals: which journals call a changed tool or reach a changed server route? List them all
   (`grep -rl '"tool": "<name>"' journals`) and replay each at $0 on every platform it runs on.
5. New or re-minted journals: duplicate taps, required taps on a popup, checks that cannot fail, run-varying literals,
   taps by position without a container, fixed coordinates.
6. Were the fixes made after the previous round reviewed too?
7. The rules in CLAUDE.md: dead code, comments that narrate, a hand-edited journal, a guessed id.
8. Potential bugs and bad architectural decisions, looked for thoroughly, not only in the changed lines.
9. Before a bug is reported: was the assumption checked against infrastructure that changes default behaviour
   (base classes, wrappers, decorators, retries, config defaults, hooks), and was the path read end to end?

Each finding is a blocker, should-fix or nit, with file:line, the concrete failure, a fix and the evidence.

## 4. Verify the findings

Merge the two reviews, then launch one more `code-reviewer` on a clean context. Give it only the merged findings
(file:line and the claim of each), with no description of the change and no author context, and ask it to confirm,
refute or mark unsure each one against the code. Drop the refuted findings and adjust the others to what it found.

## 5. Rounds

Fix, then repeat steps 1 to 4 on the new final state with a fresh reviewer. Stop when nothing above a nit is left, or
after the third round; then list what is still open with file:line and the reason, and let the user decide. Give each
new round the list of items already decided.

## 6. Report

The results of the automatic checks, each round's findings (after verification) and what was done with them, the
journal list with replay results, and what is left open.
