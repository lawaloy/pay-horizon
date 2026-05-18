"""Dump stdout/stderr tails for sandwich and phase3 probes.

For each row, prints the actual rspec output of:
  - fix_result   (sandwich pass-at-fix probe)
  - parent_result (sandwich fail-at-parent probe)
  - phase3_steps[*] (each ancestor probed)

This is the audit tool we need when ``EXCEEDED_SEARCH_DEPTH`` (probe budget)
or ``FIX_VALIDATED`` (no PASS in window) shows up: did the test really FAIL
at the chain tail, or did it raise NameError / hit a schema mismatch / fail
to find a constant -- in which case our classification.inconclusive_patterns
has a gap and we're treating an INCONCLUSIVE outcome as a real FAIL.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _tail(value, n=900):
    if not value:
        return "(empty)"
    s = value.replace("\r\n", "\n")
    if len(s) <= n:
        return s
    return "..." + s[-n:]


def _dump_result(label: str, r: dict | None):
    if not r:
        print(f"  {label}: (none)")
        return
    md = r.get("metadata") or {}
    print(
        f"  {label}: status={r.get('status')} exit={r.get('exit_code')} "
        f"duration={r.get('duration_seconds')}s"
    )
    if md.get("step_seconds"):
        print(f"    step_seconds: {md['step_seconds']}")
    print(f"    stdout tail: {_tail(r.get('stdout'))}")
    print(f"    stderr tail: {_tail(r.get('stderr'))}")


def main(path: str) -> int:
    rows = [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    print(f"rows: {len(rows)}\n")
    for i, r in enumerate(rows, 1):
        ev = r.get("evidence") or {}
        sw = ev.get("search_window") or {}
        sig = ev.get("signal") or {}
        print(
            f"{'=' * 70}\n[{i}] {r['status']}  fix={r['fixing_commit'][:8]}\n"
            f"    signal cmd: {sig.get('command')}\n"
            f"    test_files: {sig.get('test_files')}\n"
            f"    search_window: max_back_steps={sw.get('max_back_steps')} "
            f"max_boundary_evaluations={sw.get('max_boundary_evaluations')} "
            f"terminator={sw.get('phase3_terminator')}"
        )
        _dump_result("fix_result", ev.get("fix_result"))
        _dump_result("parent_result", ev.get("parent_result"))
        steps = ev.get("phase3_steps") or []
        print(f"  phase3_steps: {len(steps)}")
        for s in steps:
            _dump_result(
                f"phase3[{s.get('index')}] {s.get('commit_short')}", s
            )
        print()
    return 0


if __name__ == "__main__":
    sys.exit(
        main(
            sys.argv[1]
            if len(sys.argv) > 1
            else "outputs/rails/mastodon/changed_tests.jsonl"
        )
    )
