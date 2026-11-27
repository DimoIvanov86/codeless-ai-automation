---
name: execute-regression
description: Run every test that has a journal on all connected phones of one platform. Use when asked to run the regression, the full suite, or all tests.
allowed-tools: Bash, Read
---

# Run the regression

```bash
python3 qa.py execute-regression                      # iOS
python3 qa.py --platform android execute-regression   # Android
```

Tests are spread over every connected phone of the platform. Options (see `docs/CLI.md`): `--devices A,B`, `--keep`,
`--replay model`, `--no-escalate`, `--no-rebuild`, `--udid <id>`.

A run where many tests need minting is long and costs model time: confirm with the user before starting one.

## Before

- `python3 qa.py --print execute-regression` shows what would run.
- `python3 qa.py doctor` checks the machine, the app profile and the phones.

## After

Summarise pass, fail and inconclusive from `output/results/emailable-report.html`, and list real failures apart from
infrastructure ones (a server that stops answering is restarted before the next test; the test it broke is not
re-run, so read its error before calling it an app failure). The report's replay
stability table shows, per test, how often recent replays diverged, whether the last divergence was transient (the
server could not answer, a swallowed tap) or drift (the journal no longer matches the app), and whether a healed
candidate is pending or was rejected. A rejected one needs `python3 qa.py execute-remint <test>`.

`--replay replay` runs replays only (tests without a journal are skipped, nothing is spent on the model), for checking a framework change or proving candidates at $0.
