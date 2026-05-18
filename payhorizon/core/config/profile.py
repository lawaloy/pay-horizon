"""Profile loading.

A profile is a YAML file that fully describes a Payhorizon **scan** of a target
repository: the project layout, runtime (local or Docker), signal command(s),
classification rules, and (optionally) probes and workspace settings.

This module is intentionally small: parse the YAML, normalize the few
path-y fields, and return a plain dict. Higher-level validation lives
in `doctor`.
"""

import os
from pathlib import Path
from typing import Any, Dict, Optional

import yaml


class ProfileError(ValueError):
    """Raised when a profile cannot be loaded or interpreted.

    Subclasses ValueError so existing `except ValueError:` paths still catch
    it; the dedicated class lets the CLI render these as user errors (no
    traceback) rather than as bugs.
    """


def _expand_path(value: str, profile_dir: Path) -> str:
    """Resolve a path string the same way for `repo_path`, `workspace.repos_root`, etc.

    - Expand `${ENV_VAR}` references via `os.path.expandvars`.
    - Expand `~` via `Path.expanduser`.
    - If the result is relative, anchor it to the profile's directory.
    """
    expanded = os.path.expandvars(value)
    resolved = Path(expanded).expanduser()
    if not resolved.is_absolute():
        resolved = (profile_dir / resolved).resolve()
    return str(resolved)


def _resolve_workspace(workspace: Dict[str, Any], profile_dir: Path) -> None:
    repos_root = workspace.get("repos_root")
    if isinstance(repos_root, str):
        workspace["repos_root"] = _expand_path(repos_root, profile_dir)


def _resolve_repo_path(
    project: Dict[str, Any],
    profile_dir: Path,
    workspace: Optional[Dict[str, Any]],
) -> None:
    """Set `project.repo_path` to an absolute string for non-docker profiles.

    Resolution order:
      1. If `project.repo_path` is provided, expand env vars / `~` /
         relative-to-profile.
      2. Else if `workspace.repos_root` and `project.name` are both set,
         derive `<repos_root>/<name>`.
    """
    repo_path = project.get("repo_path")
    if isinstance(repo_path, str) and repo_path.strip():
        project["repo_path"] = _expand_path(repo_path, profile_dir)
        return

    if workspace:
        repos_root = workspace.get("repos_root")
        name = project.get("name")
        if isinstance(repos_root, str) and isinstance(name, str) and name.strip():
            project["repo_path"] = str(Path(repos_root) / name)


def _parse_dotenv(path: Path) -> Dict[str, str]:
    """Minimal .env parser: `KEY=VALUE` per line, `#` comments, blank lines.

    Intentionally does not support shell features (variable expansion in
    values, line continuations, multi-line values). The .env files we read
    are simple compose-style env files, and `python-dotenv` would be a
    dependency only used by this 10-line function.
    """
    out: Dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # Strip one matched pair of surrounding quotes if present.
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def _resolve_docker_repo_path(
    project: Dict[str, Any],
    profile_path: Path,
) -> None:
    """Set `project.repo_path` from the per-profile .env's PROJECT_REPO_PATH.

    For docker-runtime profiles, the per-developer .env (sibling to the
    profile YAML, e.g. `profiles/<project>/<signal>.env`) is the single
    source of truth for where the target repo lives on the host. Compose
    bind-mounts that path at /workspace; the orchestrator records it for
    the doctor's "does the repo exist?" check and for display purposes.

    Any `repo_path` set in the YAML is silently overridden, on purpose:
    the YAML is shared across developers, the .env is per-developer.
    """
    env_path = profile_path.with_suffix(".env")
    if not env_path.is_file():
        example = env_path.parent / (env_path.name + ".example")
        hint = (
            f"Copy {example.name} -> {env_path.name} (in the same directory) "
            f"and fill in PROJECT_REPO_PATH."
        )
        if not example.is_file():
            hint = (
                f"Expected a sibling .env file at {env_path.name} alongside the "
                f"profile, with PROJECT_REPO_PATH set to your local clone of "
                f"the target repo."
            )
        raise ProfileError(
            f"Docker-runtime profile is missing its env file: {env_path}\n  {hint}"
        )

    env = _parse_dotenv(env_path)
    repo_path = env.get("PROJECT_REPO_PATH", "").strip()
    if not repo_path:
        raise ProfileError(
            f"Docker-runtime profile env file is missing PROJECT_REPO_PATH: "
            f"{env_path}\n  Set it to your local clone — absolute paths work, "
            f"and paths relative to `profiles/<project>/` work too "
            f"(layouts are documented in `{env_path.with_suffix('.env.example').name}` "
            f"beside your profile). Docker bind-mounts it at `/workspace`; "
            f"the orchestrator resolves it consistently with compose."
        )

    # Same rules as YAML `repo_path`: env vars / `~` / paths relative to the
    # profile directory (`profiles/<project>/`) so teams can agree on layout
    # (e.g. clone target as sibling of the Payhorizon checkout) instead of
    # hardcoding absolute host paths into docs.
    project["repo_path"] = _expand_path(repo_path, profile_path.parent)


def load_profile(path: str) -> Dict[str, Any]:
    profile_path = Path(path).expanduser().resolve()
    with profile_path.open("r", encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}

    if not isinstance(profile, dict):
        raise ProfileError(f"Profile root must be a mapping: {profile_path}")

    profile_dir = profile_path.parent

    workspace = profile.get("workspace")
    if isinstance(workspace, dict):
        _resolve_workspace(workspace, profile_dir)
    else:
        workspace = None

    project = profile.get("project")
    if isinstance(project, dict):
        runtime = profile.get("runtime") or {}
        is_docker = isinstance(runtime, dict) and runtime.get("type") == "docker"
        if is_docker:
            _resolve_docker_repo_path(project, profile_path)
        else:
            _resolve_repo_path(project, profile_dir, workspace)

    return profile
