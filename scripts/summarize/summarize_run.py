"""Quick per-row summary with phase-3 telemetry inline so we can see
how many probes were spent per candidate and where the time went."""
import json
from pathlib import Path

rows = [
    json.loads(l)
    for l in Path("outputs/rails/mastodon/changed_tests.jsonl").read_text("utf-8").splitlines()
    if l.strip()
]

print(f"rows={len(rows)}\n")
header = f"{'fix':<14}{'status':<35}{'probes':>8}{'dur(s)':>10}  test"
print(header)
print("-" * len(header))
for r in rows:
    ev = r.get("evidence") or {}
    probes = ev.get("phase3_unique_commits_probed", 0)
    dur = ev.get("duration_seconds") or ev.get("scan_duration_seconds") or 0
    test = ev.get("fix_test_paths") or []
    if isinstance(test, list):
        test = ",".join(test)
    fix = r.get("fixing_commit") or "?"
    print(
        f"{fix[:12]:<14}"
        f"{r['status']:<35}"
        f"{probes:>8}{dur:>10.1f}  {str(test)[:80]}"
    )
