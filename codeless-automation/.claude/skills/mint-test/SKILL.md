---
name: mint-test
description: Write and mint a new codeless test on iOS or Android — probe the route on the phone, write the spec, mint it, read the journal, then prove it with a $0 replay. Not for running a test that already has a journal (use execute-test).
allowed-tools: Bash, Read, Write, Edit, Grep, Glob
---

# Mint a test

One test at a time: probe, spec, mint, read the journal, replay at $0. Any edit to a spec's definition (everything
except `_` notes) discards its journal, so get the spec right before minting. Android commands take
`--platform android` (or set `CL_PLATFORM=android`).

## 1. Probe the route on the phone

Never write a spec from memory. Bring the stack up (`python3 qa.py up`) and walk the route by hand as described in
drive-ios-server or drive-android-server: read the element list first, act by the id it printed. If the app has a
sign-in flow, run it at $0 first:

```python
import sys; sys.path[:0] = ["base", "ios", "android"]
from device_ops import run_flow
print(run_flow("login_email", {"name": "main"}, rescue=False))
```

Write down the id of each control, which ids repeat, the exact visible text of every string you will assert, and any
button that changes account state the test must not tap. Finish with `python3 qa.py down`.

## 2. Write the spec

`steps/<platform>/<feature>/<testName>.steps.json`; `steps/*/examples/searchArticle.steps.json` shows the shape:

- `test_case`, `title`, `platform`, and a `_note` with what the probe found.
- `account`: `{"name": "<account in app/app.json>"}`, or `{"mode": "register"}`, `{"mode": "none"}`. Without it the
  test signs in as app.json's `default_account`. Credentials come from the environment variables app.json names.
- `vars` (optional): values the test checks, e.g. `{"USERNAME": {"env": "CL_TEST_USERNAME"}}` or a literal. They are
  journaled as `{{NAME}}`.
- `steps`: `{"action": ..., "expected": ...}`. Once `app/flows/<platform>/login_email.steps.json` exists, a test that
  signs in starts with `{"flow": "login_email"}` instead of writing the sign-in out
  (template: `app/flows/login_email.steps.json.example`).

When writing steps:

- Assert visible text with `label`, field contents with `value`, on/off with `selected`.
- Name a field by its placeholder plus its type, never by an id several fields share.
- For a repeated id say which one: `index`, `contains` or `container`.
- Assert each precondition at the first step that can see it.
- No toast as a pass condition, and no literal that changes between runs; capture it and assert `{{VAR}}`.
- A popup that may or may not appear goes in `app/popups.py`, not in a step.

## 3. Mint

```bash
python3 qa.py execute-test <testName>
```

Escalation is on by default (the cheap tier first, then the strong one). If a flow fails during the mint the run
stops; fix and re-mint the flow, not the test.

## 4. Read the journal

`journals/<platform>/<feature>/<testName>.jsonl`. Read every action, not just the pass count:

- at most one `launch` (or one `flow` row at the start), and no sign-in actions after a flow;
- on Android, the run's step notes name no `UNKNOWN OVERLAY:` (each one is a popup to add to `app/popups.py` before
  the journal can replay on a run without it; the iOS prompt has no such marker);
- no tap on a repeated id without `index` or `container`;
- text checked with `label`; captured values asserted as `{{VAR}}`, never as the literal;
- popup closes marked `"optional": true`;
- no check that can never fail.

"journal not promoted" in the output (`grep "not promoted"`) is a gate with a reason, not a bug in your run. Read the reason; never copy a draft from
`journals/<platform>/.tmp/` by hand.

## 5. Prove it at $0

```bash
python3 qa.py execute-test <testName> --replay replay
python3 qa.py verify
```

The replay must end `REPLAY pass(replay)`. A divergence means the journal is not ready: fix the spec or
`app/popups.py` and mint again. `execute-test` tears the servers down itself; after a manual `up`, run
`python3 qa.py down`.
