"""Show, per candidate, how deep we actually walked into history and
how many commits were probed (vs. cached vs. unique)."""
import json
from pathlib import Path

rows = [
    json.loads(l)
    for l in Path("outputs/rails/mastodon/changed_tests.jsonl").read_text("utf-8").splitlines()
    if l.strip()
]

print(f"{'fix':<14}{'status':<35}{'chain_len':>10}{'probed':>9}{'pass':>6}{'fail':>6}{'incon':>7}")
print("-" * 87)
for r in rows:
    ev = r.get("evidence") or {}
    chain = ev.get("phase3_chain") or []
    probed = ev.get("phase3_unique_commits_probed", 0)
    tally = ev.get("phase3_probe_tally") or {}
    fix = (r.get("fixing_commit") or "?")[:12]
    status = r["status"]
    print(
        f"{fix:<14}{status:<35}{len(chain):>10}{probed:>9}"
        f"{tally.get('pass_seen',0):>6}{tally.get('fail_seen',0):>6}"
        f"{tally.get('inconclusive_seen',0):>7}"
    )

# Profile-level limits for context.
print()
print("Profile knobs in play:")
import yaml
prof = yaml.safe_load(Path("profiles/mastodon/changed_tests.yaml").read_text("utf-8"))
cd = prof.get("candidate_detection") or {}
sc = prof.get("search") or {}
print(f"  candidate_detection.max_commits        = {cd.get('max_commits')}")
print(f"  candidate_detection.max_candidates     = {cd.get('max_candidates')}")
print(f"  candidate_detection.since_days         = {cd.get('since_days')}")
print(f"  search.max_back_steps                  = {sc.get('max_back_steps')}")
print(f"  search.max_boundary_evaluations        = {sc.get('max_boundary_evaluations')}")
print(f"  search.use_bisect                      = {sc.get('use_bisect')}")
