"""Diagnostic for the EvaluationCache.

Counts entries by ``signal_result.status`` so we can see whether re-runs
of phase-3 probes are hitting the cache (and what the cached statuses
look like).
"""
import json
import sys
from collections import Counter
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/cache/eval.json")
data = json.loads(path.read_text(encoding="utf-8"))
print(f"file: {path}  size={path.stat().st_size:,} bytes")
print(f"format_version: {data.get('format_version')}")
entries = data.get("entries") or {}
print(f"entries: {len(entries)}")

statuses: Counter = Counter()
outcomes: Counter = Counter()
durations = []
for v in entries.values():
    r = v.get("signal_result") or {}
    statuses[r.get("status", "?")] += 1
    md = r.get("metadata") or {}
    outcomes[md.get("outcome_kind", "?")] += 1
    if isinstance(r.get("duration_seconds"), (int, float)):
        durations.append(r["duration_seconds"])

print("\nstatuses:")
for k, v in statuses.most_common():
    print(f"  {k}: {v}")
print("\noutcome_kinds:")
for k, v in outcomes.most_common():
    print(f"  {k}: {v}")
if durations:
    durations.sort()
    n = len(durations)
    print(f"\ndurations (s):  min={durations[0]:.1f}  median={durations[n//2]:.1f}  "
          f"p90={durations[int(n*0.9)]:.1f}  max={durations[-1]:.1f}  count={n}")
    print(f"total_cache_compute_seconds (sum): {sum(durations):.1f}")
