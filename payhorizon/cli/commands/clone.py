"""`payhorizon clone` command."""

from __future__ import annotations

import subprocess
from pathlib import Path

from payhorizon.core.config.profile import load_profile


def clone(profile_path: str) -> int:
    """Clone the upstream target repo declared in the profile."""
    profile = load_profile(profile_path)
    project = profile.get("project") or {}
    workspace = profile.get("workspace") or {}

    upstream = workspace.get("upstream") or project.get("upstream")
    target = Path(str(project.get("repo_path", ""))).expanduser()

    if not upstream:
        print(
            "Error: profile has no `workspace.upstream` (or `project.upstream`) URL "
            "to clone from. Either add one, or `git clone` the repo manually into "
            f"{target}."
        )
        return 1

    if not str(target):
        print("Error: profile has no `project.repo_path` to clone into.")
        return 1

    if target.exists():
        print(f"Already present: {target}")
        print("(Skipping clone. Delete the directory or `git fetch` manually if you want to refresh.)")
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    print(f"Cloning {upstream} -> {target}")
    completed = subprocess.run(
        ["git", "clone", upstream, str(target)],
        check=False,
    )
    return completed.returncode
