"""Build the referee report for a finished session: every journal verdict, in one page.

The emailable report says whether the tests passed; this one says what the run did to the replay cache and
whether each decision was right, since the count gates otherwise decide silently.

Reads `output/results/session/.referee/*.json` (written by journal_referee.log) plus the rejected
candidates kept under `journals/<platform>/.rejected/`. Writes `output/results/referee-report.html`.
Silent no-op when a session produced no verdicts, so it can be called unconditionally at the end of a run.
"""
import html
import json
import time

from ai_config import JOURNALS_DIR, PLATFORM, REPO, SESSION_DIR

VERDICTS = SESSION_DIR / ".referee"
REJECTED = JOURNALS_DIR / ".rejected"
OUT = REPO / "output/results/referee-report.html"


def esc(x):
    return html.escape(str(x if x is not None else ""))


def _verdicts():
    if not VERDICTS.exists():
        return []
    out = []
    for f in sorted(VERDICTS.glob("*.json")):
        try:
            out.append(json.loads(f.read_text()))
        except (OSError, ValueError) as e:
            print(f"   (referee verdict {f.name} skipped: {e})")
    return out


def _record(tc):
    try:
        return json.loads((SESSION_DIR / f"{tc}.json").read_text())
    except (OSError, ValueError):
        return {}


STYLE = """
 body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1f2328;max-width:1000px}
 h1{margin:0 0 6px} h2{margin:24px 0 8px} h4{margin:10px 0 4px;font-size:13px;color:#57606a}
 .sub{color:#57606a;font-size:13px} .mono{font-family:SFMono-Regular,Menlo,monospace}
 table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}
 td,th{border:1px solid #d0d7de;padding:5px 9px;vertical-align:top;text-align:left} th{background:#f6f8fa}
 .card{border:1px solid #d0d7de;border-left:4px solid #cf222e;border-radius:6px;padding:10px 14px;margin:10px 0}
 .card.promote{border-left-color:#1a7f37}
 .chip{display:inline-block;font-size:12px;border-radius:10px;padding:1px 9px;margin-left:6px;color:#fff}
 .chip.ok{background:#1a7f37} .chip.no{background:#cf222e} .chip.warn{background:#9a6700}
 .alarm{color:#cf222e;font-weight:600} tr.no td{color:#cf222e} tr.na td{color:#57606a}
 .callout{background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;padding:8px 12px}
"""


def _chip(ok, label_true, label_false, warn=False):
    kind = "ok" if ok else ("warn" if warn else "no")
    return f'<span class="chip {kind}">{label_true if ok else label_false}</span>'


def _step_rows(v):
    rows = []
    for r in v.get("per_step") or []:
        verdict = r.get("verdict")
        cls = "ok" if verdict == "covered" else ("na" if verdict == "unverifiable" else "no")
        cites = ", ".join(f"[{c}]" for c in (r.get("citations") or [])) or "-"
        rows.append(f'<tr class="{cls}"><td class="mono">{esc(r.get("n"))}</td><td>{esc(verdict)}</td>'
                    f'<td class="mono">{esc(cites)}</td><td>{esc(r.get("why"))}</td></tr>')
    return "".join(rows)


def _facts(v, rec, tc):
    rows = [("count gate", esc(v.get("count_gate"))
             + (f" · record: {esc(rec.get('under_verified'))}" if rec.get("under_verified") else "")),
            ("test verdict", esc(rec.get("overall") or "-")
             + (f" · {esc(rec.get('seconds'))}s · ${esc(rec.get('cost'))}" if rec.get("seconds") else ""))]
    if rec.get("resumed_from"):
        rows.append(("resumed after", f"{esc(rec.get('resumed_from'))} inherited actions"))
    kept = REJECTED / f"{tc}.jsonl"
    if kept.exists():
        rows.append(("candidate kept", f'<span class="mono">{esc(kept.relative_to(REPO))}</span>'))
    if v.get("spec_drift_note"):
        rows.append(("spec drift", esc(v.get("spec_drift_note"))))
    return "<table>" + "".join(f"<tr><th>{k}</th><td>{val}</td></tr>" for k, val in rows) + "</table>"


def _bullets(title, items):
    if not items:
        return ""
    return f"<h4>{title}</h4><ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>"


def _test_card(v):
    tc = v.get("test_case", "?")
    rec = _record(tc)
    promote = v.get("promote")
    agreed = _agrees(v)
    chips = (_chip(promote, "would promote", "refuse") + _chip(v.get("covers_spec"), "covers spec", "coverage gap")
             + _chip(v.get("replayable"), "replayable", "not replayable")
             + _chip(agreed, "agrees with count gate", "disagrees with count gate", warn=True))
    if v.get("spec_drift"):
        chips += '<span class="chip warn">spec drift</span>'
    problem = v.get("citation_error") or v.get("error")
    blockers = ([f"proved in code: {esc(b)}" for b in (v.get("deterministic_blockers") or [])]
                + [esc(b) for b in (v.get("blockers") or [])])
    steps = _step_rows(v)
    parts = [f'<div class="card {"promote" if promote else "refuse"}">',
             f'<b class="mono">{esc(tc)}</b>{chips}',
             f'<p>{esc(v.get("summary"))}</p>']
    if problem:
        parts.append(f'<p class="alarm">verdict discarded: {esc(problem)}</p>')
    parts.append(_facts(v, rec, tc))
    parts.append(_bullets("Why it must not be cached", blockers))
    if steps:
        parts.append("<h4>Per-step coverage</h4><table><tr><th>step</th><th>verdict</th><th>cites</th>"
                     f"<th>why</th></tr>{steps}</table>")
    parts.append(_bullets("Risks noted", [esc(r) for r in (v.get("risks") or [])]))
    parts.append("</div>")
    return "\n".join(parts)


def _agrees(v):
    """True when the referee and the count gate reached the same decision."""
    return bool(v.get("promote")) == (v.get("count_gate") == "promote")


def _summary_table(vs, disagree):
    prom = sum(1 for v in vs if v.get("promote"))
    counts = [("verdicts", len(vs)), ("would promote", prom), ("refused", len(vs) - prom),
              ("disagreements", len(disagree)),
              ("coverage gaps", sum(1 for v in vs if v.get("covers_spec") is False)),
              ("not replayable", sum(1 for v in vs if v.get("replayable") is False)),
              ("spec drift", sum(1 for v in vs if v.get("spec_drift"))),
              ("discarded verdicts", sum(1 for v in vs if v.get("citation_error") or v.get("error")))]
    return "<table>" + "".join(f"<tr><th>{k}</th><td>{n}</td></tr>" for k, n in counts) + "</table>"


def _mode_note(mode):
    if mode == "shadow":
        return ('<p class="callout">Shadow mode: nothing here changed a promotion decision. The count gates still '
                'decided; these verdicts show whether to let the referee decide (<code>CL_REFEREE=on</code>).</p>')
    return ('<p class="callout">The referee decides the count gates. It never overrides the secret scan or the '
            'launch and session checks.</p>')


def _disagreements(disagree):
    if not disagree:
        return "<li>none; the two agreed on every test</li>"
    items = []
    for v in disagree:
        said = "would promote" if v.get("promote") else "refuses"
        items.append(f"<li><span class='mono'>{esc(v.get('test_case'))}</span>: referee {said}, count gate said "
                     f"{esc(v.get('count_gate'))}. {esc(v.get('summary'))}</li>")
    return "".join(items)


def build():
    vs = _verdicts()
    if not vs:
        return None
    mode = vs[0].get("mode") or "shadow"
    disagree = [v for v in vs if not _agrees(v)]
    cards = "".join(_test_card(v) for v in sorted(vs, key=lambda v: (bool(v.get("promote")), v.get("test_case") or "")))
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Journal referee report</title>
<style>{STYLE}</style></head><body>
<h1>What happened to the replay cache</h1>
<p class="sub">Journal referee · mode {esc(mode)} · {time.strftime('%Y-%m-%d %H:%M')}. Each verdict reads the spec
against the candidate route; every "covered" claim cites a check action, and the citations are re-checked in code.</p>
<h2>This session</h2>
{_summary_table(vs, disagree)}
{_mode_note(mode)}
<h2>Where the referee and the count gate disagreed</h2>
<ul>{_disagreements(disagree)}</ul>
<h2>Every verdict</h2>
{cards}
<p class="sub">From output/results/session/.referee/; rejected candidates are kept under
journals/{esc(PLATFORM)}/.rejected/.</p>
</body></html>
"""
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(doc)
    return OUT


if __name__ == "__main__":
    p = build()
    print(f"referee report -> {p}" if p else "referee report: no verdicts this session (nothing to report)")
