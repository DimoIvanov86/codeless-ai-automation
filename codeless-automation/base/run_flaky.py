#!/usr/bin/env python3
"""Run one spec N times (model runs) to measure its flake rate; prints a summary and writes one report.

Usage: python3 base/run_flaky.py steps/ios/examples/searchArticle.steps.json 10
"""
import json
import os
import shutil
import subprocess
import sys
from collections import Counter

from ai_config import REPO, SESSION_DIR


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    steps = sys.argv[1]
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 10

    if SESSION_DIR.exists():
        shutil.rmtree(SESSION_DIR)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)

    print(f"=== FLAKE RUN: {steps} x{n} ===")
    for i in range(1, n + 1):
        print(f"\n--- run {i}/{n} ---", flush=True)
        env = dict(os.environ, CL_STEPS_FILE=steps, SESSION_NEW="0",
                   SESSION_ORDER=str(i), SESSION_TAG=f"_run{i:02d}")
        subprocess.run(["python3", "base/run_ai.py"], cwd=str(REPO), env=env)

    recs = []
    for p in sorted(SESSION_DIR.glob("*.json")):
        try:
            recs.append(json.loads(p.read_text()))
        except (OSError, ValueError) as e:
            print(f"   (session record {p.name} skipped: {e})")
    c = Counter(r.get("overall") for r in recs)
    passed, failed, inc = c.get("pass", 0), c.get("fail", 0), c.get("inconclusive", 0)
    total = len(recs)
    print("\n================ FLAKE SUMMARY ================")
    print(f"flow: {steps}   runs: {total}")
    print(f"  PASS: {passed}   FAIL: {failed}   INCONCLUSIVE: {inc}")
    if total:
        print(f"  pass-rate: {100*passed/total:.0f}%   flake (non-pass): {100*(total-passed)/total:.0f}%")
    print("  per-run:")
    for r in recs:
        print(f"    {r.get('test_case'):<28} {r.get('overall'):<13} {r.get('seconds')}s  ${r.get('cost')}  {r.get('turns')}t")
    print("  report -> output/results/emailable-report.html")


if __name__ == "__main__":
    main()
