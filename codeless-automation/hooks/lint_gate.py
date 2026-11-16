#!/usr/bin/env python3
"""Pre-commit lint gate: ruff, vulture, a file-size limit and a few line checks over the project's Python.

Fails on unused code (an import, variable, function, class or unreachable line), on a name that is never defined,
and on a catch-all `except`. One that must stay says why on the same line:
`except Exception:  # noqa: BLE001 — <why it must catch everything>`.

Fails on a function that grew too big to read: complexity over 15, more than 12 branches, 50 statements, 3 nested
blocks or 5 parameters (an MCP tool's parameters are the model's API, so the two *_native_mcp.py files are exempt
from the parameter limit). Split the function; one that must stay says why on the line ruff reports:
`def dispatch(message):  # noqa: C901 — one branch per message kind, kept in one place`.

Fails on a `# noqa` with no rule code (it silences every check on its line), on a file-wide `# ruff: noqa`, on a file
over 2,000 lines, and on a date (`YYYY-MM-DD`) in the code: the story of a fix goes in the commit message, and the
comment keeps only the why. A date that is data carries `# date is data`.

    python3 hooks/lint_gate.py
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TARGET = "."
# unused imports, redefinitions, unused variables, undefined names, catch-all excepts, and the function-size limits
RUFF_RULES = "F401,F811,F841,F821,BLE001,E722,C901,PLR0912,PLR0915,PLR1702,PLR0913"
# One `--config` per limit, so no config file decides the gate. PLR1702 is a preview rule, hence --preview; under
# preview ruff's text output names a rule where a noqa comment wants its code, so ruff_findings formats the findings.
RUFF_LIMITS = [
    "lint.mccabe.max-complexity = 15",
    "lint.pylint.max-branches = 12",
    "lint.pylint.max-statements = 50",
    "lint.pylint.max-nested-blocks = 3",
    "lint.pylint.max-args = 5",
    # the patterns are relative to the project root: they match because ruff runs with cwd=REPO
    'lint.per-file-ignores = {"ios/ios_native_mcp.py" = ["PLR0913"], "android/android_native_mcp.py" = ["PLR0913"]}',
]
RUFF_ARGS = ["--isolated", "--no-cache", "--preview", "--select", RUFF_RULES,
             *[arg for limit in RUFF_LIMITS for arg in ("--config", limit)]]
MAX_FILE_LINES = 2000
# MCP tools and replay handlers are called through their decorator's registry, never by name
VULTURE_ARGS = ["--min-confidence", "60", "--ignore-decorators", "@mcp.tool,@_action", "--exclude", "*/test_*.py"]
_DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
# a catch-all or a size limit: the codes whose noqa comment must say why
_REASON_CODES = "BLE001|E722|C901|PLR0912|PLR0913|PLR0915|PLR1702"
# ruff accepts `noqa` in any case and a space before its colon; the rule codes are upper case
_REASONLESS_NOQA = re.compile(rf"#\s*(?i:noqa)\s*:\s*[A-Z0-9, ]*({_REASON_CODES})[A-Z0-9, ]*(\s*[—–:-]+\s*)?$")
_BARE_NOQA = re.compile(r"#\s*(?i:noqa)(?=\s|$)(?!\s*:)")
_FILE_NOQA = re.compile(r"^\s*#\s*(ruff|flake8)\s*:\s*noqa", re.I)   # ruff reads it only on a line of its own


class ToolFailed(Exception):
    """A tool is missing or itself failed, as opposed to having found something."""


def _run(module, args, found_codes):
    """The tool's findings. Any exit code but 0 and `found_codes` means the tool itself failed: an empty stdout then
    is not a clean result."""
    r = subprocess.run([sys.executable, "-m", module, *args], cwd=REPO, capture_output=True, text=True)
    if "No module named" in r.stderr:
        raise ToolFailed(f"{module} is not installed — run ./setup.sh (it installs requirements.txt)")
    if r.returncode not in (0, *found_codes):
        raise ToolFailed(f"{module} failed (exit {r.returncode}):\n{r.stderr.strip()}")
    return r.stdout.strip()


def ruff_findings(target):
    """ruff's findings for a file or folder as `path:row:col: CODE message` lines, the path relative to the project."""
    out = _run("ruff", ["check", str(target), "--quiet", *RUFF_ARGS, "--output-format", "json"], (1,))
    try:
        findings = json.loads(out)
    except json.JSONDecodeError as e:
        raise ToolFailed(f"ruff printed no JSON for {target} ({e}): {out[:200]!r}") from e
    # ruff gives `"code": null` for a syntax error
    return [f"{os.path.relpath(f['filename'], REPO)}:{f['location']['row']}:{f['location']['column']}: "
            f"{f['code'] or 'invalid-syntax'} {f['message']}" for f in findings]


def _python_files():
    return sorted(p for p in (REPO / TARGET).rglob("*.py")
                  if not any(part.startswith(".") or part == "output" for part in p.relative_to(REPO).parts))


def _line_problem(line):
    """What is wrong with one line of code, or ''."""
    if _REASONLESS_NOQA.search(line.rstrip()):
        return "a `# noqa` for a catch-all or a size limit needs a reason after it"
    if _BARE_NOQA.search(line):
        return "a `# noqa` with no rule code silences every check on the line — name the code"
    if _FILE_NOQA.search(line):
        return "a file-wide noqa silences its checks in the whole file — give each line its own"
    if _DATE.search(line) and "# date is data" not in line:
        return "a date in the code — put the story in the commit message"
    return ""


def _size_problem(name, n_lines):
    if n_lines > MAX_FILE_LINES:
        return f"{name}: {n_lines} lines, the limit is {MAX_FILE_LINES} — split the file"
    return ""


def _file_problems():
    """The line and size problems of every Python file in the project."""
    bad = []
    for path in _python_files():
        where = path.relative_to(REPO)
        lines = path.read_text(errors="replace").splitlines()
        bad += [f"{where}:{n}: {problem}" for n, problem in enumerate(map(_line_problem, lines), 1) if problem]
        bad.append(_size_problem(where, len(lines)))
    return "\n".join(filter(None, bad))


def main():
    try:
        ruff = "\n".join(ruff_findings(TARGET))
        vulture = _run("vulture", [TARGET, *VULTURE_ARGS], found_codes=(3,))
    except ToolFailed as e:
        sys.exit(f"lint gate: {e}")
    problems = [p for p in (ruff, vulture, _file_problems()) if p]
    if problems:
        print("lint gate: fix these before committing:\n" + "\n".join(problems))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
