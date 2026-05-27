"""Batch entrypoints for `--profiles-list`."""

from __future__ import annotations

from pathlib import Path

from payhorizon.core.config.projects_list import load_projects_list

from payhorizon.cli.commands.clone import clone
from payhorizon.cli.commands.scan import scan


def batch_scan(
    list_path: str,
    *,
    skip_doctor: bool = False,
    resume: bool = False,
    fail_fast: bool = False,
) -> int:
    """Run ``scan`` for each profile path in a ``--profiles-list`` file."""
    paths = load_projects_list(Path(list_path))
    if not paths:
        print(f"Error: no profile entries in {list_path!r} (blank or comment-only?).")
        return 1

    worst = 0
    total = len(paths)
    for i, profile_path in enumerate(paths, start=1):
        print(f"\n=== batch scan [{i}/{total}]: {profile_path} ===\n")
        rc = scan(profile_path, skip_doctor=skip_doctor, resume=resume)
        if rc != 0:
            worst = max(worst, rc)
            if fail_fast:
                return rc
    return worst


def batch_clone(list_path: str) -> int:
    """Clone upstream for each profile in a list file."""
    paths = load_projects_list(Path(list_path))
    if not paths:
        print(f"Error: no profile entries in {list_path!r} (blank or comment-only?).")
        return 1

    worst = 0
    total = len(paths)
    for i, profile_path in enumerate(paths, start=1):
        print(f"\n=== batch clone [{i}/{total}]: {profile_path} ===\n")
        worst = max(worst, clone(profile_path))
    return worst
