"""Docker compose lifecycle: `payhorizon up` / `payhorizon down`."""

from __future__ import annotations

from pathlib import Path
from typing import Dict

from payhorizon.core.config.profile import load_profile
from payhorizon.core.lifecycle.runtime_lifecycle import (
    LifecycleError,
    resolve as resolve_lifecycle,
    run_compose,
)
from payhorizon.core.lifecycle.secret_seeder import (
    seed_secrets_in_env_file,
    summarize_seed_actions,
)


def up(profile_path: str, build: bool = True) -> int:
    """Bring up the docker compose stack declared by a profile."""
    profile_path_obj = Path(profile_path).expanduser().resolve()
    profile = load_profile(profile_path)
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        print(f"Error: {exc}")
        return 1

    runtime_cfg = profile.get("runtime") or {}
    secret_specs = runtime_cfg.get("auto_generate_secrets")
    if secret_specs:
        seed_actions = seed_secrets_in_env_file(resolved.env_file, secret_specs)
        summary = summarize_seed_actions(seed_actions)
        if summary:
            print(summary)

    print(
        f"Bringing up '{resolved.framework}' stack for "
        f"profile {profile_path_obj.name}..."
    )
    extra: list[str] = ["up", "-d"]
    if build:
        extra.append("--build")

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    return run_compose(resolved, extra, env_overrides=overrides or None)


def down(profile_path: str, volumes: bool = False) -> int:
    """Stop the docker compose stack declared by a profile."""
    profile_path_obj = Path(profile_path).expanduser().resolve()
    profile = load_profile(profile_path)
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        print(f"Error: {exc}")
        return 1

    extra: list[str] = ["down"]
    if volumes:
        extra.append("-v")

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    return run_compose(resolved, extra, env_overrides=overrides or None)
