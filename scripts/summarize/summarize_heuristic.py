"""Tabular summary of a scan JSONL, with the heuristic-aware columns.

Shows per-row: status, signal kind (heuristic vs test), phase3 mode and
terminator, probe count, probe tally, and the resolved inducing/working
SHAs when present.
"""
import json
import sys
from pathlib import Path

path = Path(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/changed_tests.jsonl")
with path.open(encoding="utf-8") as f:
    rows = [json.loads(line) for line in f if line.strip()]

print(f"rows: {len(rows)}\n")
hdr = (
    f"{'idx':>3} | {'fix':9} | {'kind':10} | "
    f"{'status':32} | {'mode':18} | {'terminator':25} | "
    f"{'probes':>6} | tally"
)
print(hdr)
print("-" * len(hdr))
for i, r in enumerate(rows):
    ev = r.get("evidence", {}) or {}
    fr_md = (ev.get("fix_result") or {}).get("metadata") or {}
    kind = "heuristic" if fr_md.get("heuristic") else "test"
    print(
        f"{i:3d} | {r.get('fixing_commit','?')[:9]} | {kind:10} | "
        f"{r.get('status','?'):32} | {ev.get('search_phase3_mode','-') or '-':18} | "
        f"{ev.get('phase3_terminator','-') or '-':25} | "
        f"{(ev.get('phase3_unique_commits_probed') or 0):6d} | "
        f"{ev.get('phase3_probe_tally', {})}"
    )

print()
found = [r for r in rows if r.get("status") == "REGRESSION_FOUND"]
print(f"REGRESSION_FOUND: {len(found)} / {len(rows)}")
for r in found:
    print(
        f"  fix={r.get('fixing_commit','?')[:12]} "
        f"inducing={r.get('inducing_commit','?')[:12]} "
        f"working={r.get('working_commit','?')[:12]}"
    )
