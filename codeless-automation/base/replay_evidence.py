"""What a replay leaves behind for whoever reads the run: the bucket of a divergence, the screenshot, element tree
and server log saved when one happens, the row in divergences.csv, and the session record the report is built from."""
import csv
import datetime
import io
import json
import os
import shutil
import subprocess
import time
import urllib.request

from ai_config import REPO, SESSION_DIR, second_device_env

DIVERGENCE_CODES = (
    "NO_MATCH", "OFF_SCREEN", "COVERED", "CLICK_FAILED", "UNEXPECTED_ALERT", "NOT_FOUND", "TYPE_MISMATCH",
    "TYPE_DEADLINE", "NOT_FOCUSED", "NO_FIELD", "FIELD_GONE", "SECURE_LEN_MISMATCH", "TOO_LATE",
    "ANCHOR_NOT_VISIBLE", "NO_ANCHOR_MATCH", "TARGET_NOT_ON_HUD", "NO_PICKER", "NO_NAV_BACK", "NO_APP",
    "timeout", "busy", "unreadable", "exception", "selected=", "does not contain",
    "should be absent", "should be present", "not on screen",
)
TRANSIENT_CODES = ("timeout", "busy", "unreadable", "OFF_SCREEN", "COVERED", "CLICK_FAILED", "UNEXPECTED_ALERT",
                   "TYPE_DEADLINE", "TOO_LATE", "exception")


def _divergence_code(note):
    return next((c for c in DIVERGENCE_CODES if c in note), "other")


def bucket_of(note, swallowed_retries=0, busy=False):
    """'transient' when the server could not read or answer, a touch was refused, an unknown system dialog was in
    front, the target was off screen or covered, or a swallowed tap was re-issued; 'drift' otherwise."""
    if not note:
        return "none"
    retapped = "re-issuing" in note or "re-tapped" in note
    if busy or swallowed_retries or retapped or _divergence_code(note) in TRANSIENT_CODES:
        return "transient"
    return "drift"


EVIDENCE_DIR = REPO / "output/results/divergences"


def trace_after(b, test_case, seq):
    """With CL_TRACE_AFTER="9,13" (journal seqs), save 8 screenshots one second apart after those actions into
    output/results/trace/, to see what the screen did between an action and the next check."""
    want = {x.strip() for x in os.environ.get("CL_TRACE_AFTER", "").split(",") if x.strip()}
    if str(seq) not in want or not getattr(b, "base", None):
        return
    out = REPO / "output/results/trace" / f"{test_case}_{time.strftime('%H-%M-%S')}_seq{seq}"
    out.mkdir(parents=True, exist_ok=True)
    for n in range(8):
        try:
            with urllib.request.urlopen(b.base + "/screenshot", timeout=10) as r:
                (out / f"{n:02d}.png").write_bytes(r.read())
        except OSError as e:
            (out / f"{n:02d}.err").write_text(repr(e))
        time.sleep(1)
    print(f"   trace -> {out.relative_to(REPO)}")


def save_divergence_evidence(b, test_case, executed, note, log_offset):
    """What the screen looked like when the replay diverged, so a failure explains itself instead of being
    reconstructed from logs: a screenshot (JPEG, CL_SHOT_PX), the element tree, and this test's part of the
    server log. Read-only — taken before the app is terminated. Only the newest CL_DIVERGENCE_KEEP folders are
    kept (default 100, ~20 MB); 0 turns it off. Returns the folder, or "" when nothing was saved."""
    keep = int(os.environ.get("CL_DIVERGENCE_KEEP", "100"))
    if keep <= 0:
        return ""
    try:
        from PIL import Image   # only needed here, and only when a replay diverges
        step = len(executed)
        seq = executed[-1].get("seq", "") if executed else ""
        folder = EVIDENCE_DIR / f"{time.strftime('%Y-%m-%dT%H-%M-%S')}_{test_case}_step{step}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "divergence.txt").write_text(f"{test_case} step {step} (journal seq {seq}): {note}\n")
        try:
            png, tree = b.evidence()
        except Exception as e:  # noqa: BLE001 — best effort; save the rest of the evidence
            png, tree = b"", {"error": f"{type(e).__name__}: {e}"}
        try:
            img = Image.open(io.BytesIO(png)).convert("RGB")
            px = int(os.environ.get("CL_SHOT_PX", "800"))
            img.thumbnail((px, px))
            img.save(folder / "screen.jpg", quality=80)
        except Exception as e:  # noqa: BLE001 — any bad image is noted; the rest is still saved
            (folder / "screen-error.txt").write_text(f"{type(e).__name__}: {png[:300]!r}\n")
        (folder / "describe.json").write_text(json.dumps(tree, indent=1, ensure_ascii=False))
        log = b.server_log()
        if log.exists():
            with log.open("rb") as src:
                src.seek(log_offset if log_offset <= log.stat().st_size else 0)
                (folder / "server.log").write_bytes(src.read())
        for old in sorted(p for p in EVIDENCE_DIR.iterdir() if p.is_dir())[:-keep]:
            shutil.rmtree(old, ignore_errors=True)
        return str(folder.relative_to(REPO))
    except Exception as e:  # noqa: BLE001 — evidence is optional; it must not fail the replay
        print(f"    (divergence evidence not saved: {e})")
        return ""


def log_divergence(test_case, result, executed, swallowed_retries, udid):
    """One row per finished replay in output/results/divergences.csv, clean replays included (bucket `none`). `udid`
    is the phone the row is about. A replay cut short before its pass ended has no outcome and gets no row: it
    would count as a clean one."""
    if not (result.get("overall") or result.get("bucket")):
        return
    try:
        path = REPO / "output/results/divergences.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        note = result.get("diverged") or ""
        last = executed[-1] if (executed and note) else {}
        outcome = result.get("overall", "")
        if result.get("candidate"):
            outcome += f"+candidate-{result['candidate']}"
        row = {
            "time": datetime.datetime.now().isoformat(timespec="seconds"),
            "test_case": test_case,
            "udid": udid,
            "seq": last.get("seq", ""),
            "tool": last.get("tool", ""),
            "note": note[:160],
            "code": _divergence_code(note) if note else "",
            "bucket": result.get("bucket") or bucket_of(note, swallowed_retries) or "none",
            "outcome": outcome,
            "actions_executed": result.get("actions_executed", ""),
            "actions_total": result.get("actions_total", ""),
            "healed": str((result.get("fallback") or {}).get("journal_healed", "")),
        }
        with path.open("a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row))
            if new:
                writer.writeheader()
            writer.writerow(row)
    except OSError as e:
        print(f"    (divergences.csv not written: {e})")


def write_session_record(spec, test_case, dt, executed, failure=None):
    """Write a session record (mode:replay) and regenerate the report, so a replayed test shows up in
    emailable-report.html beside the model runs. `failure` holds the fields of a failed replay: its `error`, and
    `is_error` when the replay could not run or broke, rather than diverged."""
    tag = test_case + os.environ.get("SESSION_TAG", "")
    now = time.time()
    device = os.environ.get("CL_DEVICE_LABEL") or os.environ.get("CL_UDID") or "(default)"
    phone2 = second_device_env() if spec.get("second_device") else None
    if phone2:
        device += f" + {phone2['CL_DEVICE_LABEL']}"
    rec = {"test_case": tag, "title": spec.get("title", ""), "overall": "fail" if failure else "pass", "mode": "replay",
           **(failure or {}),
           "seconds": round(dt, 1), "order": int(os.environ.get("SESSION_ORDER", "0")),
           "turns": 0, "cost": 0.0, "model": "replay ($0)",
           "device": device,
           "started": round(now - dt, 3), "finished": round(now, 3),
           "steps": [{"n": e.get("seq", i + 1), "verdict": "pass" if e.get("ok") else "fail", "note": e["note"]}
                     for i, e in enumerate(executed)]}
    try:
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        (SESSION_DIR / f"{tag}.json").write_text(json.dumps(rec, indent=2))
        if os.environ.get("CL_SKIP_REPORT") != "1":   # run_suite writes it once at the end
            subprocess.run(["python3", "base/report_ai.py"], cwd=str(REPO), timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("session record/report failed:", e)
