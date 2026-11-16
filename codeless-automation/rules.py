#!/usr/bin/env python3
"""Keep CLAUDE.md's rule table and docs/codeless-rules.md in step with rules.json.

    python3 rules.py --generate   # rewrite the table in CLAUDE.md and docs/codeless-rules.md
    python3 rules.py --check      # exit 1 if either is out of date or a rule is too long (hooks/pre-commit runs this)
    python3 rules.py --mint       # print the rules the mint prompt gets
"""
import json
import os
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent
RULES = REPO / "rules.json"
CLAUDE = REPO / "CLAUDE.md"
RULES_DOC = REPO / "docs" / "codeless-rules.md"
BEGIN = "<!-- RULES:BEGIN (edit rules.json, then run python3 rules.py --generate) -->"
END = "<!-- RULES:END -->"
AREAS = [
    ("codeless", "Specs, journals and tools", "How specs are written, how tests are minted and replayed."),
    ("agreement", "Working agreement", "How to work in this repo."),
]
TIER_ORDER = {"MUST": 0, "SHOULD": 1, "WONT": 2}
# CLAUDE.md is read in every session, so each row stays short; the reasoning goes in `detail`, which only the doc shows.
MAX_SHOWN = 300


def load():
    return json.loads(RULES.read_text())["rules"]


def render():
    """The CLAUDE.md table: one short row per rule, grouped by area. The full reasoning is in docs/codeless-rules.md."""
    law = [r for r in load() if r["kind"] == "law"]
    out = [BEGIN, ""]
    for area, title, blurb in AREAS:
        rows = sorted((r for r in law if r.get("area") == area), key=lambda r: (TIER_ORDER[r["tier"]], r["id"]))
        if not rows:
            continue
        out += [f"### {title}", "", blurb, "", "| | Rule | |", "|---|---|---|"]
        for r in rows:
            tier, name = _tier(r), _title(r)
            out.append(f"| {tier} | {name} | {r['summary'].replace('|', chr(92) + '|')} |")
        out.append("")
    mint = [r for r in law if r["audience"] == "mint"]
    out += [f"{len(law)} rules, explained in docs/codeless-rules.md. The {len(mint)} marked `audience: mint` are also "
            f"given to the mint worker.", "", END]
    return "\n".join(out)


def too_long():
    """The rules whose CLAUDE.md row (title and summary) is over MAX_SHOWN characters, as messages."""
    return [f"rule `{r['id']}` shows {len(r['title']) + len(r['summary'])} characters in CLAUDE.md (limit "
            f"{MAX_SHOWN}): shorten its summary and move the rest to `detail`"
            for r in load() if r["kind"] == "law" and len(r["title"]) + len(r["summary"]) > MAX_SHOWN]


def _tier(rule):
    return "WON'T" if rule["tier"] == "WONT" else rule["tier"]


def _title(rule):
    """The rule's title, with its platform when it applies to one only."""
    if not rule.get("platform"):
        return rule["title"]
    return f"{rule['title']} ({'Android' if rule['platform'] == 'android' else 'iOS'})"


def render_doc():
    """docs/codeless-rules.md: every rule with its full reasoning."""
    out = ["# Rules and their reasons", "",
           "<!-- Written by rules.py from rules.json; edit rules.json instead. -->", "",
           "CLAUDE.md states the rules; this page explains them.", ""]
    for r in load():
        if not r.get("detail"):
            continue
        out += [f'<a id="{r["id"]}"></a>', "", f"## {_title(r)}", "",
                f"{_tier(r)}: {r['imperative']}", "", r["detail"], ""]
    return "\n".join(out)


def splice(text, block):
    if BEGIN not in text or END not in text:
        raise SystemExit("CLAUDE.md is missing the RULES:BEGIN/RULES:END markers")
    head, rest = text.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    return head + block + tail


def mint_block():
    """The mint worker's rules for the platform it drives (a rule without `platform` applies to both)."""
    platform = os.environ.get("CL_PLATFORM", "ios").lower()
    rules = [r for r in load() if r["audience"] == "mint" and r.get("platform", platform) == platform]
    lines = ["RULES (project-wide, they override your defaults):"]
    lines += [f"- {r['mint_text'] or r['imperative']}" for r in rules]
    return "\n".join(lines)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "--check"
    if arg == "--mint":
        print(mint_block())
        return 0
    long_rules = too_long()
    if long_rules:
        print("\n".join(long_rules), file=sys.stderr)
        return 1
    current = CLAUDE.read_text()
    wanted = splice(current, render())
    doc = render_doc()
    doc_current = RULES_DOC.read_text() if RULES_DOC.exists() else ""
    count = sum(1 for r in load() if r["kind"] == "law")
    if arg == "--generate":
        CLAUDE.write_text(wanted)
        RULES_DOC.write_text(doc)
        print(f"wrote CLAUDE.md and docs/codeless-rules.md ({count} rules)")
        return 0
    if current == wanted and doc_current == doc:
        print(f"CLAUDE.md and docs/codeless-rules.md match rules.json ({count} rules)")
        return 0
    stale = "CLAUDE.md" if current != wanted else "docs/codeless-rules.md"
    print(f"{stale} is out of date with rules.json — run: python3 rules.py --generate", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
