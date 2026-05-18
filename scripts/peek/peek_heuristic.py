"""Inspect heuristic-signal rows in the scan JSONL.

Prints the fix_result and key metadata for each candidate so we can see:
  - whether the heuristic signal was used (signal_name starts with
    "generated_source_check_") or fell back to the test signal
  - what status the heuristic returned at the fix commit
  - whether the result was a cache hit
  - matched / missing paths for diagnostic
"""
import json
import sys
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/changed_tests.jsonl")
with path.open(encoding="utf-8") as f:
    rows = [json.loads(line) for line in f if line.strip()]

print(f"rows: {len(rows)}\n")
for r in rows:
    fix = r.get("fixing_commit", "?") or "?"
    print(f"-- {fix[:12]} -> {r.get('status')} | signal={r.get('signal_name')}")
    ev = r.get("evidence", {}) or {}
    fr = ev.get("fix_result") or {}
    md = fr.get("metadata") or {}
    print(f"   fix_result.status:       {fr.get('status')}")
    print(f"   fix_result.outcome_kind: {md.get('outcome_kind')}")
    print(f"   fix_result.signal_kind:  {md.get('signal_kind')}")
    print(f"   fix_result.heuristic:    {md.get('heuristic')}")
    print(f"   fix_result.cache_hit:    {md.get('cache_hit')}")
    print(f"   matched_paths:           {md.get('matched_paths')}")
    print(f"   missing_paths:           {md.get('missing_paths')}")
    print(f"   workspace:               {md.get('workspace')}")
    sig = ev.get("signal") or {}
    if sig.get("source_checks"):
        print(f"   source_checks files:     {[c.get('path') for c in sig['source_checks']]}")
        for c in sig["source_checks"][:1]:
            mks = c.get("markers") or []
            print(f"   first 3 markers:         {mks[:3]}")
    print()
