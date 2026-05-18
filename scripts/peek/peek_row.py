"""Quick diagnostic dump of the most recent rows in the scan JSONL.

Usage: python scripts/peek/peek_row.py [path_to_jsonl]

Prints, per row: status, phase3 mode, terminator, probe tally, and the
first few phase3 steps with their stderr tails. Used during scan
verification to confirm INCONCLUSIVE classification kicked in for
environment-blocked probes.
"""
import json
import sys
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/changed_tests.jsonl")
with path.open(encoding="utf-8") as f:
    rows = [json.loads(line) for line in f if line.strip()]

print(f"rows: {len(rows)}")
for r in rows:
    fix = r.get("fixing_commit", "?") or "?"
    print(f"\n-- {fix[:8]} -> {r.get('status')} --")
    ev = r.get("evidence", {}) or {}
    print(f"   phase3_unique_commits_probed: {ev.get('phase3_unique_commits_probed')}")
    print(f"   phase3_mode: {ev.get('search_phase3_mode')}")
    print(f"   terminator: {ev.get('phase3_terminator')}")
    tally = ev.get("phase3_probe_tally") or {}
    print(f"   probe_tally: {tally}")
    steps = ev.get("phase3_steps") or []
    print(f"   phase3_steps: {len(steps)}")
    for s in steps[:5]:
        print(
            f"     idx={s.get('index')} commit={s.get('commit_short')} "
            f"status={s.get('status')} outcome={s.get('outcome_kind')} "
            f"exit={s.get('exit_code')}"
        )
        stderr = (s.get("stderr") or "").strip()
        if stderr:
            print(f"        stderr[:240]={stderr[:240]!r}")
    if len(steps) > 5:
        print(f"     ... ({len(steps)-5} more)")
