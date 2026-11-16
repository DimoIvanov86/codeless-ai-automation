# Command line

`qa.py` is the entry point. Run it from the repo root, or symlink the `qa` shim onto your PATH
(`ln -s "$PWD/qa" /usr/local/bin/qa`).

```
python3 qa.py [--platform ios|android] [--print] <command> [options]
```

- `--platform` picks the phones to drive (default `$CL_PLATFORM`, else `ios`).
- `--print` shows the command and environment a command would run, without running it.

## Running tests

```sh
python3 qa.py execute-test searchArticle            # one test: replay if minted, else mint
python3 qa.py execute-regression                    # every test that has a journal, on all connected phones
python3 qa.py execute-test searchArticle --replay model    # mint again even if a journal exists
python3 qa.py execute-test searchArticle --replay replay   # replay only: no journal = skipped, no model rescue
```

Options shared by `execute-test`, `execute-regression` and `execute-remint`:

| Option | Effect |
|---|---|
| `--replay auto\|model\|replay` | `auto` (default) replays and falls back to the model on a divergence; `replay` skips tests without a journal and never starts the model |
| `--no-escalate` | do not retry a failed test with the stronger model tier |
| `--keep` | leave the servers up and the app installed afterwards |
| `--no-rebuild` | reuse the built iOS server |
| `--udid <id>` | drive one phone |
| `--devices <id,id>` | run a suite on these phones |

A test is named by its `test_case` (or a path to the spec). Specs are found anywhere under
`steps/<platform>/`, and shared flows under `app/flows/<platform>/`.

## Re-minting

```sh
python3 qa.py execute-remint 'search*'              # tests whose name matches
python3 qa.py execute-remint --touching search_bar  # tests whose spec or journal mentions this text
python3 qa.py execute-remint --tests a,b --yes      # these tests, no confirmation
python3 qa.py execute-remint --batch 5              # the five tests with the biggest verification gap
```

Use this when the app changed on purpose and the old journals no longer describe it. The journals are
archived to `output/journals-archive/` first, and a re-mint that checks less than the archived journal is
reported (and the old one restored if nothing was promoted). If the spec changed, just run the test: a new
spec invalidates its journal by itself.

## Inspecting

| Command | What it does |
|---|---|
| `coverage [--top N] [--all]` | checks each journal performs against the expectations its spec declares |
| `verify` | scan journals for secrets and recording mistakes (`base/verify_journals.py`) |
| `report` | rebuild `output/results/emailable-report.html` from the session records |
| `devices` | list connected phones |
| `doctor` | check host tools, Python packages, the app profile, the server project and phones |

## Device servers

```sh
python3 qa.py up [--fresh]    # start the server for the chosen platform (--fresh rebuilds the iOS server)
python3 qa.py down            # stop the chosen platform's servers and forwards on every phone
```

The scripts behind them can be used directly: `ios/ios_up.sh [status|stop|stop-all|--rebuild|--reinstall]`
and `android/android_up.sh [status|stop|stop-all]`. `bash base/native_teardown.sh` stops everything the framework
started, including leftover MCP backends.

## Lower level

| Script | Purpose |
|---|---|
| `base/run_suite.py <spec>...` | what `execute-*` calls: replay or mint each spec, escalation, multi-phone, report |
| `base/replay_ai.py` | replay one spec (`CL_STEPS_FILE=...`); its handlers are in `base/replay_actions.py` |
| `base/run_ai.py` | mint one spec (`CL_STEPS_FILE=...`) |
| `base/run_flaky.py <spec> [N]` | run a test N times to measure flakiness |
| `base/report_ai.py` | rebuild the HTML report |
