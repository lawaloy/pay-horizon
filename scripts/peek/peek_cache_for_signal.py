"""Filter cache to one specific signal command to see what's actually
reusable for a given candidate's bisect.

Usage:
    python scripts/peek/peek_cache_for_signal.py "bundle exec rspec spec/serializers/rest/account_serializer_spec.rb"
"""
import json
import subprocess as sp
import sys
from collections import Counter
from pathlib import Path

needle = sys.argv[1] if len(sys.argv) > 1 else "account_serializer_spec.rb"
data = json.loads(Path("outputs/rails/mastodon/cache/eval.json").read_text(encoding="utf-8"))
entries = data.get("entries") or {}
repo = "C:/Users/lasei/olawal/Projects/mastodon"

filtered = []
for k, v in entries.items():
    r = v.get("signal_result") or {}
    cmd = r.get("command") or ""
    if needle in cmd:
        filtered.append((r.get("commit_hash") or "?", r.get("status", "?"),
                         r.get("duration_seconds", 0)))

print(f"matching entries for needle={needle!r}: {len(filtered)}")
counts = Counter(s for _, s, _ in filtered)
for k, v in counts.most_common():
    print(f"  {k}: {v}")
print()

print("Per-commit detail (with depth from ccf5c09a's parent c0b1fbe0):")
parent = "c0b1fbe0"
results: list[tuple[int, str, str, float]] = []
for sha, status, dur in filtered:
    if sha == "?":
        continue
    try:
        out = sp.check_output(
            ["git", "-C", repo, "rev-list", "--count", "--first-parent",
             f"{sha}..{parent}"],
            text=True, stderr=sp.DEVNULL,
        ).strip()
        depth = int(out)
    except (sp.CalledProcessError, ValueError):
        depth = -1
    results.append((depth, sha, status, dur))

results.sort()
for depth, sha, status, dur in results[:80]:
    flag = " <-- BOUNDARY" if status == "PASS" else ""
    print(f"  depth={depth:>4}  {sha[:12]}  {status:<14}  {dur:.1f}s{flag}")
