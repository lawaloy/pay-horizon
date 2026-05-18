"""Lifecycle helpers for `runtime: type: docker` profiles.

`payhorizon up` and `payhorizon down` are convenience wrappers around
`docker compose up/down`. They exist because the explicit invocation is
verbose:

    cd runtimes/rails
    docker compose --env-file ../../profiles/mastodon/changed_tests.env up -d --build

…and the user types it many times during a **scan** session. The wrapper
takes a profile path and resolves the rest by convention:

  - The framework template is `runtimes/<runtime.framework>/`.
  - The per-project env file is the profile path with `.yaml` -> `.env`.
  - The repo root is the nearest ancestor of the profile that contains both
    a `profiles/` and a `runtimes/` directory.

The wrapper is intentionally a thin shell-out, not a reimplementation of
`docker compose`. Anything compose-y the user wants to do beyond up/down
(logs, exec, ps with filters, build cache control...) they should still
talk to `docker compose` directly.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from payhorizon.core.runner.command_runner import subprocess_capture_text_kw
from payhorizon.core.runner.docker_daemon import ensure_docker_ready


class LifecycleError(Exception):
    """Raised when `up`/`down` cannot proceed (bad profile, missing files)."""


@dataclass(frozen=True)
class ResolvedLifecycle:
    """The fully-resolved arguments needed to invoke `docker compose`."""

    compose_file: Path
    env_file: Path
    framework: str

    def base_command(self) -> List[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.compose_file),
            "--env-file",
            str(self.env_file),
        ]


def find_repo_root(profile_path: Path) -> Path:
    """Find the repo root by walking up from the profile.

    The repo root is the nearest ancestor that contains both `profiles/`
    and `runtimes/`. This avoids hardcoding paths and tolerates the user
    running from any cwd.
    """
    profile_path = profile_path.resolve()
    candidates: List[Path] = [profile_path] + list(profile_path.parents)
    for ancestor in candidates:
        if (ancestor / "profiles").is_dir() and (ancestor / "runtimes").is_dir():
            return ancestor
    raise LifecycleError(
        "Could not find the repo root. Walked up from "
        f"{profile_path} but did not find a directory with both `profiles/` "
        "and `runtimes/`."
    )


def resolve_env_file(profile_path: Path) -> Path:
    """The env file lives next to the profile: `<stem>.env`.

    Errors clearly if the env file is missing, pointing the user at the
    `.env.example` template if it exists.
    """
    profile_path = profile_path.resolve()
    if profile_path.suffix.lower() not in {".yaml", ".yml"}:
        raise LifecycleError(
            f"Expected a .yaml/.yml profile file; got {profile_path.name!r}."
        )
    env_path = profile_path.with_suffix(".env")
    if env_path.exists():
        return env_path

    example = env_path.parent / (env_path.name + ".example")
    if example.exists():
        raise LifecycleError(
            f"Env file not found: {env_path}\n"
            f"  An example exists at: {example}\n"
            f"  Copy it to {env_path.name} (in the same directory) "
            f"and fill in PROJECT_REPO_PATH and any project-specific values."
        )
    raise LifecycleError(
        f"Env file not found: {env_path}\n"
        f"  Expected a sibling .env to the profile (and a tracked .env.example "
        f"alongside it). See profiles/mastodon/changed_tests.env.example for "
        f"the canonical shape."
    )


def resolve_compose_template(profile: Dict[str, Any], profile_path: Path) -> Path:
    """Find `runtimes/<framework>/docker-compose.yml`.

    Errors clearly if the profile is missing `runtime.framework`, the
    framework directory does not exist, or it lacks a docker-compose.yml.
    """
    runtime = profile.get("runtime") or {}
    if runtime.get("type") != "docker":
        raise LifecycleError(
            f"`up`/`down` only apply to docker runtimes; this profile has "
            f"`runtime.type: {runtime.get('type', 'local')!r}`. There is no "
            f"compose stack to bring up for a `local` runtime."
        )
    framework = runtime.get("framework")
    if not isinstance(framework, str) or not framework.strip():
        raise LifecycleError(
            "Profile is missing `runtime.framework`. Add e.g. "
            "`framework: rails` to the runtime block so the wrapper knows "
            "which template under runtimes/<framework>/ to invoke."
        )

    repo_root = find_repo_root(profile_path)
    template_dir = repo_root / "runtimes" / framework
    if not template_dir.is_dir():
        raise LifecycleError(
            f"Framework template directory not found: {template_dir}\n"
            f"  The profile declares `framework: {framework}` but there is no "
            f"matching template under runtimes/. Either fix the framework "
            f"name or create runtimes/{framework}/ from an existing template."
        )

    compose_file = template_dir / "docker-compose.yml"
    if not compose_file.is_file():
        raise LifecycleError(
            f"Framework template is missing docker-compose.yml: {compose_file}"
        )

    return compose_file


def resolve(profile: Dict[str, Any], profile_path: Path) -> ResolvedLifecycle:
    """Resolve all the inputs `up`/`down` need from a loaded profile."""
    runtime = profile.get("runtime") or {}
    framework = runtime.get("framework", "")
    return ResolvedLifecycle(
        compose_file=resolve_compose_template(profile, profile_path),
        env_file=resolve_env_file(profile_path),
        framework=str(framework),
    )


def runtime_container_running(container_name: str) -> bool:
    """True if a container with the given name exists AND is in `running` state.

    Used by ``scan`` to decide whether to auto-`up` the compose stack before
    handing work to ``DockerRunner``. Stopped, exited, or missing containers
    all return False -- the caller should respond by running ``docker compose
    up -d`` (which is idempotent: it starts stopped containers and recreates
    missing ones).

    Returns False on any docker CLI error (e.g. daemon not reachable) so the
    caller can react without a try/except. Daemon-readiness is the separate
    responsibility of ``ensure_docker_ready``.
    """
    if not container_name:
        return False
    try:
        completed = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            timeout=15,
            **subprocess_capture_text_kw(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    return completed.stdout.strip().lower() == "true"


def run_compose(
    resolved: ResolvedLifecycle,
    extra_args: Sequence[str],
    *,
    env_overrides: Optional[Mapping[str, str]] = None,
    runner: Any = subprocess,
) -> int:
    """Shell out to `docker compose` with the resolved -f / --env-file flags.

    ``env_overrides`` are merged into the process environment. Used to inject a
    fully-resolved absolute ``PROJECT_REPO_PATH`` when the sibling ``.env`` uses a
    path relative to the profile directory --- Docker Compose resolves relative bind
    source paths against the compose file location, which would otherwise disagree
    with the orchestrator.

    `runner` is injectable for tests; defaults to the real `subprocess`
    module so production calls are a `subprocess.run`.
    """
    ensure_docker_ready()
    cmd = resolved.base_command() + list(extra_args)
    print("$", " ".join(cmd))
    env = os.environ.copy()
    if env_overrides:
        env.update(dict(env_overrides))
    completed = runner.run(cmd, env=env)
    return completed.returncode
