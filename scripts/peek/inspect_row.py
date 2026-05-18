"""One-off helper: dump fix/parent results + lineage for the first row."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _short(value, n=400):
    if not value:
        return "(empty)"
    return value[-n:].replace("\r\n", "\n")


def main(path: str) -> int:
    rows = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip()]
    if not rows:
        print("no rows")
        return 0
    r = rows[0]
    ev = r.get("evidence") or {}
    print(f"status: {r.get('status')}")
    print(f"fixing_commit: {r.get('fixing_commit')}")
    print(f"signal command: {(ev.get('signal') or {}).get('command')!r}")

    tm = ev.get("telemetry") or {}
    scan = tm.get("scan") or {}
    pw = scan.get("rails_prewarm") or scan.get("spring_prewarm") or {}
    if pw.get("enabled"):
        print(
            f"rails_prewarm: {pw.get('duration_seconds')}s "
            f"exit={pw.get('exit_code')} succeeded={pw.get('succeeded')}"
        )
    if tm.get("phases_seconds"):
        print(f"phases: {tm['phases_seconds']}")
    print(f"total: {tm.get('total_seconds')}s")
    print()

    fr = ev.get("fix_result") or {}
    print(f"-- fix_result -- exit={fr.get('exit_code')} duration={fr.get('duration_seconds')}")
    fr_md = fr.get("metadata") or {}
    if fr_md.get("step_seconds"):
        print(f"  step_seconds: {fr_md['step_seconds']}")
    print("stdout tail:", _short(fr.get("stdout"), 600))
    print("stderr tail:", _short(fr.get("stderr"), 600))
    print()

    pr = ev.get("parent_result") or {}
    print(f"-- parent_result -- exit={pr.get('exit_code')} duration={pr.get('duration_seconds')}")
    pr_md = pr.get("metadata") or {}
    if pr_md.get("step_seconds"):
        print(f"  step_seconds: {pr_md['step_seconds']}")
    print("stdout tail:", _short(pr.get("stdout"), 600))
    print("stderr tail:", _short(pr.get("stderr"), 600))
    print()

    p3 = ev.get("phase3_steps") or []
    if p3:
        print(f"-- phase3_steps ({len(p3)}) --")
        for step in p3:
            row = (
                f"  [{step.get('index')}] {step.get('commit_short')} "
                f"status={step.get('status')} exit={step.get('exit_code')} "
                f"duration={step.get('duration_seconds')}s"
            )
            if step.get("step_seconds"):
                row += f" step_seconds={step['step_seconds']}"
            print(row)
        print()

    lineage = ev.get("lineage")
    print(f"-- lineage type: {type(lineage).__name__} --")
    if isinstance(lineage, dict):
        for k, v in lineage.items():
            print(f"  {k}: {type(v).__name__} "
                  f"= {repr(v)[:200] if not isinstance(v, (list, dict)) else f'<{type(v).__name__} len={len(v)}>'}")
            if isinstance(v, list) and v:
                for i, step in enumerate(v[:8]):
                    if isinstance(step, dict):
                        sha = (step.get('commit_hash') or step.get('sha') or '?')
                        if isinstance(sha, str):
                            sha = sha[:8]
                        print(f"    [{i}] sha={sha} status={step.get('signal_status') or step.get('status')} "
                              f"exit={step.get('exit_code')} kind={step.get('outcome_kind')}")
                if len(v) > 8:
                    print(f"    ... ({len(v) - 8} more)")
    elif isinstance(lineage, list):
        for i, step in enumerate(lineage[:10]):
            print(f"  [{i}] {step!r}"[:200])
    else:
        print(f"  raw: {lineage!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "outputs/rails/mastodon/changed_tests.jsonl"))
