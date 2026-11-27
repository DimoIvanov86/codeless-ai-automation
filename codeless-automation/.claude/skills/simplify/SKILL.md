---
name: simplify
description: Propose simplifications for over-engineered or hard-to-read code in this framework. Use when asked to simplify, flatten or clean up code.
---

# Simplify

Review the current diff (`git diff`, `git diff --staged`), or the files the user names, and propose a smaller,
plainer version.

## What to flag

- abstractions with one implementation, forwarding wrappers, classes that hold no state;
- methods split into single-use fragments;
- configurable constants nothing configures;
- `try/except` that swallows errors or wraps a whole body;
- comments that narrate the code, banner comments, dead code, unused imports;
- nesting deeper than three levels;
- comprehensions or chains that read worse than a loop;
- vague names (`process`, `handle`, `Manager`, `Util`).

## How

1. Propose the change as a complete diff and wait for approval before applying it.
2. Keep behaviour exactly. List risky changes separately instead of including them.
3. Keep the public surface stable: MCP tool names and arguments, the journal format and header, the replay handler
   registry, and the `qa.py` commands.
4. Prefer deleting to rewriting. If the proposal adds more lines than it removes, reconsider it.

## Verify after applying

```bash
python3 -m compileall -q .
sh hooks/unit_tests.sh
python3 hooks/lint_gate.py
python3 qa.py --print execute-test searchArticle
python3 qa.py --platform android --print execute-test searchArticle
python3 base/verify_journals.py
python3 rules.py --check
```

Report lines removed, what was eliminated, and what was flagged but not applied, with a one-line reason each.
