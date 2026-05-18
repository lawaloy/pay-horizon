"""List the PASS-classified entries in EvaluationCache and locate
each on Mastodon's first-parent chain so we can see whether bisect
*could* find a boundary if it probed in the right place."""
import json
import subprocess as sp
from pathlib import Path

cache_path = Path("outputs/rails/mastodon/cache/eval.json")
data = json.loads(cache_path.read_text(encoding="utf-8"))
entries = data.get("entries") or {}

print(f"=== ALL PASS / FAIL commits in cache ({len(entries)} total entries) ===\n")
by_status: dict[str, list[tuple[str, str]]] = {"PASS": [], "FAIL": [], "INCONCLUSIVE": []}
for k, v in entries.items():
    r = v.get("signal_result") or {}
    sha = r.get("commit_hash") or "?"
    by_status.setdefault(r.get("status", "?"), []).append((sha, r.get("signal_name", "?")))

for status in ("PASS", "FAIL", "INCONCLUSIVE"):
    items = by_status.get(status) or []
    print(f"{status}: {len(items)}")
    for sha, signal in items[:6]:
        print(f"   {sha[:12]}  signal={signal}")
    if len(items) > 6:
        print(f"   ... ({len(items)-6} more)")

# For each PASS commit, find its depth from the fix commit ccf5c09a's parent.
print("\n=== Depths of PASS commits from c0b1fbe0 (parent of ccf5c09a) ===")
repo = "C:/Users/lasei/olawal/Projects/mastodon"
for sha, signal in by_status.get("PASS", []):
    if not sha or sha == "?":
        continue
    try:
        out = sp.check_output(
            ["git", "-C", repo, "rev-list", "--count", "--first-parent", f"{sha}..c0b1fbe0"],
            text=True,
        ).strip()
        print(f"  PASS commit {sha[:12]}: depth={out} (signal={signal})")
    except sp.CalledProcessError:
        print(f"  PASS commit {sha[:12]}: not on first-parent chain (signal={signal})")
