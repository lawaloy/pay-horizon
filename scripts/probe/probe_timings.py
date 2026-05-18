"""Print per-row probe timings to validate the (1)+(3) optimizations.

For each row in the JSONL, shows the status, total wall time, the rails
pre-warm summary, and the breakdown of every probe (sandwich + phase3) into
its checkout / recovery / signal sub-times. This is the visibility the
``step_seconds`` telemetry was added for.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _fmt(d):
    if not d:
        return "-"
    return ",".join(f"{k}={v}" for k, v in d.items())


def main(path: str) -> int:
    rows = [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    print(f"rows: {len(rows)}")
    for i, r in enumerate(rows, 1):
        ev = r.get("evidence") or {}
        tm = ev.get("telemetry") or {}
        scan = tm.get("scan") or {}
        pw = scan.get("rails_prewarm") or scan.get("spring_prewarm") or {}
        phases = tm.get("phases_seconds") or {}
        print(
            f"\n[{i}] {r['status']}  fix={r['fixing_commit'][:8]}  "
            f"total={tm.get('total_seconds')}s"
        )
        if pw.get("enabled"):
            print(
                f"    rails_prewarm: {pw.get('duration_seconds')}s "
                f"exit={pw.get('exit_code')}"
            )
        if phases:
            print(f"    phases_seconds: {phases}")
        sw = ev.get("search_window") or {}
        if sw:
            terminator = sw.get("phase3_terminator", "-")
            mb = sw.get("max_back_steps", "-")
            mbe = sw.get("max_boundary_evaluations", "-")
            used = ev.get("phase3_unique_commits_probed", "-")
            print(
                f"    search_window: max_back_steps={mb} "
                f"max_boundary_evaluations={mbe} probes_used={used} "
                f"terminator={terminator}"
            )
        fr = ev.get("fix_result") or {}
        if fr:
            md = fr.get("metadata") or {}
            print(
                f"    fix_result: exit={fr.get('exit_code')} "
                f"duration={fr.get('duration_seconds')}s "
                f"step={_fmt(md.get('step_seconds'))}"
            )
        pr = ev.get("parent_result") or {}
        if pr.get("exit_code") is not None or pr.get("duration_seconds") is not None:
            md = pr.get("metadata") or {}
            print(
                f"    parent_result: exit={pr.get('exit_code')} "
                f"duration={pr.get('duration_seconds')}s "
                f"step={_fmt(md.get('step_seconds'))}"
            )
        steps = ev.get("phase3_steps") or []
        for step in steps:
            row = (
                f"    phase3[{step.get('index')}] {step.get('commit_short')} "
                f"status={step.get('status')} duration={step.get('duration_seconds')}s"
            )
            if step.get("step_seconds"):
                row += f" step={_fmt(step['step_seconds'])}"
            print(row)
    return 0


if __name__ == "__main__":
    sys.exit(
        main(
            sys.argv[1]
            if len(sys.argv) > 1
            else "outputs/rails/mastodon/changed_tests.jsonl"
        )
    )
