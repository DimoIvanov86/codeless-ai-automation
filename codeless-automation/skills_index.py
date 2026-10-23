#!/usr/bin/env python3
"""Rebuild the Skills Index section of CLAUDE.md from .claude/skills/*/SKILL.md.

    python3 skills_index.py          # rewrite the section
    python3 skills_index.py --check  # exit 1 if it is out of date

The "load when" column is the only hand-maintained part (WHEN below).
"""
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent
WHEN = {
    "debug-test-failure": "a diverged replay or a failing run",
    "drive-android-server": "exploring an Android screen, `android/**`",
    "drive-ios-server": "exploring an iPhone screen, `ios/**`",
    "execute-regression": "running every minted test",
    "execute-test": "running one test",
    "kill": "a wedged run, leftover processes",
    "mint-test": "a new spec under `steps/**`",
    "review-codeless-change": "before committing a framework change",
    "simplify": "code that grew too complex",
}


def rows():
    for d in sorted((REPO / ".claude" / "skills").iterdir()):
        if not (d / "SKILL.md").exists():
            continue
        front = (d / "SKILL.md").read_text().split("---", 2)[1]
        m = re.search(r"^description:\s*(?:>-\s*)?(.*?)(?=^\w+:|\Z)", front, re.M | re.S)
        desc = re.sub(r"\s+", " ", m.group(1) if m else "").strip()
        yield d.name, WHEN.get(d.name, "-"), re.split(r"(?<=[.!])\s", desc)[0][:150]


def render():
    out = ["## Skills Index", "",
           "Rebuilt by `python3 skills_index.py`.", "",
           "| Skill | Load when | Purpose |", "|-------|-----------|---------|"]
    out += [f"| `{name}` | {when} | {desc} |" for name, when, desc in rows()]
    return "\n".join(out) + "\n"


def main():
    claude = REPO / "CLAUDE.md"
    text = claude.read_text()
    start, end = text.index("## Skills Index"), text.index("## Commands")
    new = text[:start] + render() + "\n" + text[end:]
    if new == text:
        print("Skills Index is current")
        return 0
    if "--check" in sys.argv[1:]:
        print("CLAUDE.md's Skills Index is out of date — run python3 skills_index.py", file=sys.stderr)
        return 1
    claude.write_text(new)
    print("Skills Index rebuilt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
