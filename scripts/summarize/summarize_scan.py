"""One-off helper: summarize a scan JSONL with one line per candidate."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path


def main(path: str) -> int:
    rows = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    print(f"total rows: {len(rows)}")
    print(f"outcomes: {Counter(r.get('status') for r in rows)}")
    print()
    for r in rows:
        s = r.get("status", "?")
        fc = (r.get("fixing_commit") or "?")[:8]
        ic_raw = r.get("inducing_commit")
        wc_raw = r.get("working_commit")
        ic = ic_raw[:8] if isinstance(ic_raw, str) else "-"
        wc = wc_raw[:8] if isinstance(wc_raw, str) else "-"
        msg_raw = (r.get("evidence") or {}).get("candidate_message") or ""
        msg = msg_raw.splitlines()[0][:80] if msg_raw else ""
        print(f"{s:<35} fix={fc}  induced={ic}  worked={wc}  msg=\"{msg}\"")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/changed_tests.jsonl"))
