---
name: execute-test
description: Run one codeless test by name on iOS or Android — a $0 replay when it has a journal, a model mint when it does not. Use when asked to run, execute or iterate on a single test.
allowed-tools: Bash, Read
---

# Run one test

```bash
python3 qa.py execute-test <name>                      # iOS (name or path of the spec)
python3 qa.py --platform android execute-test <name>   # Android
python3 qa.py execute-test <name> --keep               # leave the server up for quick iteration
```

Ask for the test name if none was given. Options (see `docs/CLI.md`): `--replay auto|model|replay`, `--no-escalate`,
`--keep`, `--no-rebuild`, `--udid <id>`. `python3 qa.py --print execute-test <name>` shows what would run.

`--replay replay` replays only: a divergence is reported, nothing is spent on the model.

## Afterwards

Report the verdict and the step notes from the session record (`output/results/session/<name>.json`) or
`output/results/emailable-report.html`. Keep a real assertion failure apart from an infrastructure or inconclusive
one. If a replay diverged and the model rescued it, the healed route is a candidate journal, proven on the next run;
it is not yet the live journal. With `--keep`, run `python3 qa.py down` when you are done.
