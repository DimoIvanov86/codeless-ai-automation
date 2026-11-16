#!/usr/bin/env python3
"""Render the session's test records (output/results/session/*.json) into one HTML report:
output/results/emailable-report.html, overwritten each time.

Usage: python3 base/report_ai.py
"""
import csv
import html
import json

from ai_config import JOURNALS_DIR, REPO, SESSION_DIR, app_profile
from journal import CANDIDATES_DIR, REMINT_SUFFIX

OUT = REPO / "output/results/emailable-report.html"
# the draft journal is written per action, so it survives a timeout that loses the agent's step verdicts
JOURNAL_TMP = JOURNALS_DIR / ".tmp"

COLOR = {"pass": "#1a7f37", "fail": "#cf222e", "inconclusive": "#9a6700"}
BG = {"pass": "#e6f4ea", "fail": "#ffebe9", "inconclusive": "#fff8e1"}


def esc(x):
    return html.escape(str(x if x is not None else ""))


def fmt_hms(sec):
    sec = int(round(sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def fmt_tokens(n):
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def load_records():
    if not SESSION_DIR.exists():
        return []
    recs = []
    for p in sorted(SESSION_DIR.glob("*.json")):
        try:
            recs.append(json.loads(p.read_text()))
        except (OSError, ValueError) as e:
            print(f"   (session record {p.name} skipped: {e})")
    return sorted(recs, key=lambda r: r.get("order", 0))


def actions_html(test_case):
    """The draft journal's actions as a collapsible list."""
    if not test_case:
        return ""
    p = JOURNAL_TMP / f"{test_case}.jsonl"
    if not p.exists():
        return ""
    items = ""
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            o = json.loads(line)
            if o.get("v") == 2 or not o.get("tool"):
                continue  # header line
            args = o.get("args", {})
            astr = ", ".join(f"{k}={v}" for k, v in args.items()) if isinstance(args, dict) else str(args)
            items += f'<li><b>{esc(o.get("tool"))}</b> <span class="sub">{esc(astr)}</span></li>'
    except (OSError, ValueError):
        return ""
    if not items:
        return ""
    n = items.count("<li>")
    return (f'<details class="trace"><summary>Device action trace &mdash; {n} actions '
            f'(incremental; survives timeouts)</summary><ol class="tracelist">{items}</ol></details>')


def assertions_html(r):
    """The run's `expect` results; a PASS with none is flagged as unverified."""
    asserts = r.get("assertions") or []
    if not asserts:
        if r.get("overall") == "pass" and r.get("unverified"):
            return ('<div class="meta"><i>No machine-checkable assertions recorded — this PASS is '
                    'vision-only (unverified).</i></div>')
        return ""
    li = ""
    for a in asserts:
        if a.get("indeterminate"):
            col, lab = "#9a6700", "INDET"
        elif a.get("ok"):
            col, lab = COLOR["pass"], "OK"
        else:
            col, lab = COLOR["fail"], "FAIL"
        verb = "present" if a.get("should_exist", True) else "absent"
        li += (f'<li><span class="badge" style="background:{col}">{lab}</span> '
               f'step {esc(a.get("step"))}: expect <code>{esc(a.get("query"))}</code> {verb}</li>')
    nfail = sum(1 for a in asserts if not a.get("indeterminate") and not a.get("ok"))
    nind = sum(1 for a in asserts if a.get("indeterminate"))
    # a failed check changes the verdict only when every check on its step failed; say which ones were masked
    nmasked = len(r.get("masked_assert_failures") or [])
    if not nfail:
        detail = ' &mdash; all OK'
    elif nmasked >= nfail:
        detail = f' &mdash; {nfail} failed but masked (another check on the same step passed)'
    else:
        detail = f' &mdash; {nfail} failed ({nfail - nmasked} downgraded the verdict, {nmasked} masked)'
    head = (f'{len(asserts)} assertion(s)' + detail
            + (f', {nind} indeterminate (screen unreadable, ignored)' if nind else ''))
    return f'<div class="meta"><b>Machine-checkable assertions: {head}</b></div><ul class="tracelist">{li}</ul>'


def detail_html(r):
    """A test's expandable detail: errors, failure screenshot, assertions, steps."""
    ov = r.get("overall", "inconclusive")
    err = f'<div class="err">Run error: {esc(r.get("error"))}</div>' if r.get("is_error") else ""
    crash = ""
    ac = r.get("app_crash")
    if ac:
        fn = str(ac.get("file", "")).split("/")[-1]
        if r.get("crash_out_of_flow") and ov == "pass":   # a lost failed check can downgrade the pass afterwards
            crash = (f'<div class="err" style="background:#fff8c5;color:#7d4e00">App crashed outside the '
                     f'verified flow (the scenario passed): {esc(ac.get("type"))}/{esc(ac.get("signal"))} '
                     f'&mdash; {esc(fn)}. Report it to the app developers.</div>')
        else:
            crash = (f'<div class="err">App crash: {esc(ac.get("type"))}/{esc(ac.get("signal"))} '
                     f'&mdash; {esc(fn)}</div>')
    err += crash
    gaps = r.get("unsure_touches") or []
    # a lost action or check is in both lists; its fault line only adds the exception
    faults = [f for f in r.get("mint_faults") or [] if not any(f.startswith(g) for g in gaps)]
    if gaps:
        items = "".join(f"<li>{esc(g)}</li>" for g in gaps + faults)
        err += ('<div class="err" style="background:#fff8c5;color:#7d4e00">The recording may not match what the run did'
                + (' &mdash; the journal was not promoted; re-mint' if ov == "pass" else '')
                + f'<ul class="tracelist">{items}</ul></div>')
    elif faults:   # bookkeeping only: the journal is complete and was promoted as usual
        items = "".join(f"<li>{esc(f)}</li>" for f in faults)
        err += ('<div class="err" style="background:#fff8c5;color:#7d4e00">Bookkeeping writes failed (the recording '
                f'itself is complete)<ul class="tracelist">{items}</ul></div>')
    if r.get("timed_out_after_complete") and ov == "pass":
        err += ('<div class="err" style="background:#fff8c5;color:#7d4e00">TIMED OUT but scenario '
                'machine-verified-complete (all steps + expects passed) &mdash; recorded PASS, the agent '
                'just looped after finishing. Slow run; not promoted to the replay cache.</div>')
    evidence = ""
    if ov in ("fail", "inconclusive") and r.get("failure_png"):
        evidence = (f'<div style="margin:6px 0"><b>Failure evidence — screen where it ended:</b><br>'
                    f'<img src="session/{esc(r.get("failure_png"))}" style="max-width:340px;border:1px solid #d0d7de;border-radius:6px;margin-top:6px"></div>')
    meta = (f'<div class="meta">model {esc(r.get("model"))} &middot; {esc(r.get("turns"))} turns &middot; '
            f'{fmt_hms(r.get("seconds"))} &middot; ${esc(r.get("cost"))} &middot; cache-read {esc(r.get("cache_read"))}</div>')
    step_html = ""
    for s in r.get("steps", []):
        v = s.get("verdict", "inconclusive")
        step_html += (f'<div class="step" style="border-left:4px solid {COLOR.get(v,"#999")};background:{BG.get(v,"#fff")}">'
                      f'<b>Step {esc(s.get("n"))}</b> '
                      f'<span class="badge" style="background:{COLOR.get(v,"#999")}">{esc(v).upper()}</span>'
                      f'<div class="note">{esc(s.get("note"))}</div></div>')
    # The action trace stands in only when no step verdicts were recorded. Never for a replay: the trace is what a
    # model run of the test last recorded, and a replay that played no step did none of it.
    if not r.get("steps") and r.get("mode") != "replay":
        step_html = ('<div class="note"><i>No per-step verdicts recorded — showing the raw device action '
                     'trace as a fallback.</i></div>') + actions_html(r.get("test_case"))
    return err + evidence + meta + assertions_html(r) + step_html


def divergence_html(last_n=10):
    """Replay stability per test from output/results/divergences.csv, with each test's candidate state on disk."""
    try:
        path = OUT.parent / "divergences.csv"
        if not path.exists():
            return ""
        per = {}
        with path.open() as f:
            for row in csv.DictReader(f):
                per.setdefault(row.get("test_case") or "?", []).append(row)
        journals = REPO / "journals"

        def cand_state(tc):
            if list(journals.rglob(f"{CANDIDATES_DIR}/{tc}{REMINT_SUFFIX}")):
                return "rejected → re-mint"
            if list(journals.rglob(f"{CANDIDATES_DIR}/{tc}.jsonl")):
                return "pending (proven next run)"
            return ""
        rows = []
        for tc, rs in sorted(per.items()):
            rs = rs[-last_n:]
            div = sum(1 for r in rs if (r.get("bucket") or "none") != "none")
            rate = round(100 * div / len(rs)) if rs else 0
            last = rs[-1]
            if rate == 0:
                color = "#1a7f37"
            elif rate < 50:
                color = "#9a6700"
            else:
                color = "#cf222e"
            rows.append(f"<tr><td>{esc(tc)}</td><td style=\"text-align:center\">{len(rs)}</td>"
                        f"<td style=\"text-align:center;color:{color};font-weight:600\">{div} ({rate}%)</td>"
                        f"<td>{esc(last.get('bucket') or '')}</td><td>{esc(last.get('code') or '')}</td>"
                        f"<td>{esc(cand_state(tc))}</td></tr>")
        total = sum(len(rs[-last_n:]) for rs in per.values())
        total_div = sum(1 for rs in per.values() for r in rs[-last_n:] if (r.get("bucket") or "none") != "none")
        return (f"<h3>Replay stability — last {last_n} replays per test</h3>"
                f"<div class=\"sub\">{total_div} of {total} replays diverged ({round(100 * total_div / total) if total else 0}%). "
                f"Bucket: transient = the server could not read/answer or a swallowed tap; drift = the journal no longer matches the app.</div>"
                f"<table class=\"sum\"><tr><th>Test</th><th>Replays</th><th>Diverged</th><th>Last bucket</th><th>Last code</th><th>Candidate</th></tr>"
                + "".join(rows) + "</table>")
    except Exception as e:  # noqa: BLE001 — a malformed CSV row must not take the report down
        return f"<p class=\"sub\">(replay stability table unavailable: {esc(str(e))})</p>"


def _test_row(idx, r):
    """One test's summary row and its collapsed detail row."""
    ov = r.get("overall", "inconclusive")
    sp = sum(1 for s in r.get("steps", []) if s.get("verdict") == "pass")
    rid = f"d{idx}"
    ov_label = esc(ov).upper()
    if ov == "pass" and r.get("unverified"):
        ov_label += '<div class="sub" style="color:#fff;font-weight:400">unverified</div>'
    if r.get("crash_out_of_flow") and ov == "pass":
        ov_label += '<div class="sub" style="color:#fff;font-weight:400">⚠ crashed on exit</div>'
    if r.get("timed_out_after_complete") and ov == "pass":
        ov_label += '<div class="sub" style="color:#fff;font-weight:400">⏱ slow (timed out)</div>'
    if r.get("unsure_touches"):
        ov_label += '<div class="sub" style="color:#fff;font-weight:400">⚠ recording incomplete</div>'
    elif r.get("mint_faults"):
        ov_label += '<div class="sub" style="color:#fff;font-weight:400">⚠ bookkeeping fault</div>'
    return (f'<tr class="trow" onclick="tog(\'{rid}\')">'
            f'<td><span class="caret">&#9656;</span> <b>{esc(r.get("test_case"))}</b>'
            f'<div class="sub">{esc(r.get("title"))}</div>'
            f'<div class="sub">\U0001F4F1 {esc(r.get("device", "(default)"))}</div></td>'
            f'<td style="color:#fff;background:{COLOR.get(ov,"#57606a")};text-align:center;font-weight:700">{ov_label}</td>'
            f'<td style="text-align:center">{sp}/{len(r.get("steps",[]))}</td>'
            f'<td style="text-align:right;white-space:nowrap">{fmt_hms(r.get("seconds"))}</td>'
            f'<td style="text-align:right">${esc(r.get("cost"))}</td>'
            f'<td style="text-align:right">{esc(r.get("turns"))}</td></tr>'
            f'<tr id="{rid}" class="detail" style="display:none"><td colspan="6">{detail_html(r)}</td></tr>')


def render(recs):
    n = len(recs)
    p = sum(1 for r in recs if r.get("overall") == "pass")
    f = sum(1 for r in recs if r.get("overall") == "fail")
    i = sum(1 for r in recs if r.get("overall") == "inconclusive")
    tot_s = round(sum((r.get("seconds") or 0) for r in recs), 1)
    # wall-clock = last finish - first start (less than the summed time on a multi-device run)
    starts = [r.get("started") for r in recs if r.get("started") is not None]
    finishes = [r.get("finished") for r in recs if r.get("finished") is not None]
    wall_s = round(max(0.0, max(finishes) - min(starts)), 1) if starts and finishes else None
    tot_cost = round(sum((r.get("cost") or 0) for r in recs), 3)
    tot_out = sum((r.get("tokens_out") or 0) for r in recs)
    tot_cache = sum((r.get("cache_read") or 0) for r in recs)
    tot_tok = tot_out + tot_cache
    models = ", ".join(sorted({r.get("model") for r in recs if r.get("model")})) or "?"
    if f:
        suite_color = "#cf222e"
    elif i:
        suite_color = "#9a6700"
    else:
        suite_color = "#1a7f37"
    dev_counts = {}
    for r in recs:
        c = dev_counts.setdefault(r.get("device") or "(default)", [0, 0])
        c[0] += 1
        if r.get("overall") == "pass":
            c[1] += 1
    devices_row = ""
    if len(dev_counts) > 1:
        cells = " &nbsp;&middot;&nbsp; ".join(f"<b>{esc(dv)}</b>: {c[1]}/{c[0]} pass"
                                              for dv, c in sorted(dev_counts.items()))
        devices_row = f'<tr><th>Devices</th><td colspan="3">{cells}</td></tr>'

    if wall_s is not None and len(recs) > 1:
        dur_cell = (f'<th>Wall-clock</th><td>{fmt_hms(wall_s)} '
                    f'<span class="sub">(compute {fmt_hms(tot_s)} across {len(recs)} tests)</span></td>')
    else:
        dur_cell = f'<th>Duration</th><td>{fmt_hms(wall_s if wall_s is not None else tot_s)}</td>'

    rows = "".join(_test_row(idx, r) for idx, r in enumerate(recs))

    body_rows = rows if rows else '<tr><td colspan="6">No test results in this session.</td></tr>'
    title = f"Codeless test report — {esc(app_profile().get('name') or 'app')}"
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>{title}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:24px;color:#1f2328;max-width:1000px}}
 h2{{margin:0 0 10px}} .status{{display:inline-block;padding:6px 14px;border-radius:6px;color:#fff;font-weight:700;background:{suite_color}}}
 table.sum{{border-collapse:collapse;width:100%;margin:14px 0}}
 table.sum td,table.sum th{{border:1px solid #d0d7de;padding:6px 10px;vertical-align:top}} table.sum th{{background:#f6f8fa;text-align:left}}
 .badge{{color:#fff;border-radius:10px;padding:1px 9px;font-size:12px;margin-left:6px}}
 .sub{{color:#57606a;font-size:13px;font-weight:400}} .meta{{color:#57606a;font-size:12px;margin:4px 0 8px}}
 .step{{margin:5px 0;padding:5px 9px;border-radius:5px}} .note{{margin-top:4px;color:#333;font-size:13px}}
 .err{{color:#cf222e;font-weight:600;margin:6px 0}}
 .trace{{margin-top:8px}} .trace>summary{{cursor:pointer;color:#0969da;font-size:13px}}
 .tracelist{{margin:6px 0;font-size:12px;color:#333;max-height:340px;overflow:auto;background:#fff;border:1px solid #eaecef;border-radius:6px;padding:6px 22px}}
 .tracelist li{{margin:2px 0}}
 .trow{{cursor:pointer}} .trow:hover{{background:#f6f8fa}}
 .caret{{display:inline-block;width:12px;color:#57606a;transition:transform .1s}}
 .detail>td{{background:#fbfcfd}}
</style></head><body>
<h2>{title}</h2>
<div><span class="status">Suite: {p} passed &middot; {f} failed &middot; {i} inconclusive &nbsp;/&nbsp; {n} tests</span></div>
<table class="sum">
 <tr><th>Tests</th><td>{n}</td>{dur_cell}</tr>
 <tr><th>Passed / Failed / Inconclusive</th><td>{p} / {f} / {i}</td><th>Total cost (API-equiv)</th><td>${tot_cost} &middot; {fmt_tokens(tot_tok)} tokens <span class="sub">({fmt_tokens(tot_out)} out / {fmt_tokens(tot_cache)} cache-read)</span></td></tr>
 <tr><th>Model(s)</th><td colspan="3">{esc(models)}</td></tr>
 {devices_row}
</table>
<p class="sub">Click any test row to expand its steps &amp; evidence.</p>
<table class="sum">
 <tr><th>Test</th><th style="text-align:center">Result</th><th style="text-align:center">Steps</th><th style="text-align:right">Duration</th><th style="text-align:right">Cost</th><th style="text-align:right">Turns</th></tr>
 {body_rows}
</table>
<script>
function tog(id){{var d=document.getElementById(id);if(!d)return;var row=d.previousElementSibling;var open=d.style.display==='none';d.style.display=open?'table-row':'none';var c=row&&row.querySelector('.caret');if(c)c.style.transform=open?'rotate(90deg)':'none';}}
</script>
{divergence_html()}
<p class="sub">Generated from output/results/session/*.json — one file per session, overwritten each run.</p>
</body></html>"""


def main():
    recs = load_records()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(render(recs))
    print(f"emailable report -> {OUT}  ({len(recs)} test(s) in session)")


if __name__ == "__main__":
    main()
