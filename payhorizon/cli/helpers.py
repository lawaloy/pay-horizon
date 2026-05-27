"""Shared helpers for CLI commands (runners, runtime bring-up, evaluation cache).

Kept separate from argparse and orchestration loops so commands stay readable.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

from payhorizon.core.lifecycle.runtime_lifecycle import (
    LifecycleError,
    resolve as resolve_lifecycle,
    run_compose,
    runtime_container_running,
)
from payhorizon.core.lifecycle.secret_seeder import (
    seed_secrets_in_env_file,
    summarize_seed_actions,
)
from payhorizon.core.runner.environment_runner import (
    DockerRunner,
    EnvironmentRunner,
    LocalRunner,
)


def restore_repository_head(repo: Any, original_ref: str, branch: str) -> None:
    """Return the clone to where the scan started.

    ``localize_regression`` uses forced checkouts; restore tries normally first
    (preserving stray edits when possible), then forces, then the profile branch.
    """

    try:
        repo.checkout(original_ref)
        return
    except subprocess.CalledProcessError:
        pass
    try:
        repo.checkout(original_ref, force=True)
        return
    except subprocess.CalledProcessError:
        repo.restore_branch(branch, force=True)


def build_runner(profile: Dict[str, Any]) -> EnvironmentRunner:
    """Construct the runtime runner declared by `runtime.type` in the profile."""
    runtime_config = profile.get("runtime") or {}
    runner_type = runtime_config.get("type", "local")

    if runner_type == "local":
        return LocalRunner(profile)
    if runner_type == "docker":
        return DockerRunner(profile)

    raise ValueError(
        f"Unsupported runtime type: {runner_type!r}. "
        f"Known types: ['local', 'docker']."
    )


def prewarm_rails(
    *,
    runner: EnvironmentRunner,
    repo: Any,
    adapter: Any,
    profile: Dict[str, Any],
    fix_commit: str,
) -> Dict[str, Any]:
    """Pre-load Rails + RSpec once before the localization loop.

    Payhorizon optimization #3a. The first ``bundle exec rspec ...`` of any
    scan pays the full Rails cold boot (~60-90s on Mastodon) inside the
    regression-search probe, which inflates per-probe telemetry and conflates
    "startup" with "spec time." Pre-warming at the *fix commit* (which the
    search will check out anyway as its first action) moves that cold cost
    into a clearly labelled prologue. Bootsnap's compiled-iseq + autoload-path
    caches (mounted on the named ``bootsnap_cache`` volume) survive into the
    per-candidate probes that follow, so probe[0] sees a warm Rails too.

    Opt-in via profile: ``runtime.prewarm_rails: true``. Returns a small dict
    that callers stitch into the run-level telemetry.
    """
    runtime_cfg = profile.get("runtime") or {}
    if not runtime_cfg.get("prewarm_rails"):
        return {"enabled": False}

    repo.checkout(fix_commit, force=True)
    adapter.recovery_prepare(repo.repo_path, profile)

    print("  Rails pre-warm: booting Rails once via `bundle exec rspec --version`...")
    t0 = time.perf_counter()
    completed = runner.run("bundle exec rspec --version", repo.repo_path)
    elapsed = round(time.perf_counter() - t0, 2)
    ok = completed.returncode == 0
    summary: Dict[str, Any] = {
        "enabled": True,
        "fix_commit": fix_commit,
        "exit_code": completed.returncode,
        "duration_seconds": elapsed,
        "succeeded": ok,
    }
    print(f"  Rails pre-warm: {elapsed}s (exit={completed.returncode})")
    if not ok:
        tail = (completed.stderr or "").strip().splitlines()[-5:]
        for line in tail:
            print(f"    rspec stderr> {line}")
    return summary


def ensure_runtime_up(profile: Dict[str, Any], profile_path: str) -> None:
    """Make sure the docker runtime container is running before scan begins.

    Without this, an absent container (Docker Desktop restart, manual ``down``,
    WSL shutdown on Windows...) causes every probe to fail identically with
    ``No such container`` in milliseconds, burning candidates against a dead
    runtime. This helper is the scan-time analogue of running ``payhorizon
    up`` first.

    No-op for non-docker runtimes and for already-running containers. When the
    container is missing or stopped, it shells out to the same compose-up code
    path used by ``cli up`` (idempotent: ``docker compose up -d`` starts stopped
    containers, recreates missing ones, and skips work when nothing changed).

    Auto-generates any test-only secrets the profile flags BEFORE compose runs,
    mirroring ``cli.up`` so ``${VAR:?}`` substitution succeeds on a fresh stack.
    """
    runtime_cfg = profile.get("runtime") or {}
    if runtime_cfg.get("type") != "docker":
        return

    container = runtime_cfg.get("container")
    if not container:
        return  # DockerRunner will raise its own error.

    if runtime_container_running(container):
        return

    print(
        f"Runtime container {container!r} not running; bringing the stack up..."
    )
    profile_path_obj = Path(profile_path).expanduser().resolve()
    try:
        resolved = resolve_lifecycle(profile, profile_path_obj)
    except LifecycleError as exc:
        raise RuntimeError(
            f"Cannot auto-start runtime: {exc}"
        ) from exc

    secret_specs = runtime_cfg.get("auto_generate_secrets")
    if secret_specs:
        seed_actions = seed_secrets_in_env_file(resolved.env_file, secret_specs)
        summary = summarize_seed_actions(seed_actions)
        if summary:
            print(summary)

    overrides: Dict[str, str] = {}
    proj = profile.get("project") or {}
    rp = proj.get("repo_path")
    if isinstance(rp, str) and rp.strip():
        overrides["PROJECT_REPO_PATH"] = rp

    rc = run_compose(resolved, ["up", "-d"], env_overrides=overrides or None)
    if rc != 0:
        raise RuntimeError(
            f"`docker compose up -d` failed with exit code {rc}. "
            "Run `payhorizon up --profile <profile>` manually for full output."
        )

    if not runtime_container_running(container):
        raise RuntimeError(
            f"Compose returned 0 but container {container!r} is still not "
            "running. Check `docker compose logs` for the runtime service."
        )


def build_evaluation_cache(
    profile: Dict[str, Any],
    output_path: str,
) -> Optional[Any]:
    """Construct (or skip) the persistent probe-result cache for this scan.

    Defaults to ON, persisted next to the JSONL output as ``<output_dir>/
    cache/eval.json``. Disable with ``runtime.evaluation_cache.enabled: false``
    when comparing two profile changes that should be treated as separate
    runs. Profiles can also pin a path explicitly so multiple profiles can
    share a cache (useful when the only difference is e.g. ``max_back_steps``
    -- the probe results are byte-identical and re-using them is fine).
    """
    from payhorizon.core.mining.evaluation_cache import EvaluationCache

    runtime_cfg = profile.get("runtime") or {}
    cache_cfg = runtime_cfg.get("evaluation_cache") or {}
    if cache_cfg.get("enabled") is False:
        return None
    explicit = cache_cfg.get("path")
    if explicit:
        cache_path = Path(explicit).expanduser()
    else:
        out_path = Path(output_path).expanduser()
        cache_path = out_path.parent / "cache" / "eval.json"
    try:
        return EvaluationCache(cache_path, autosave=True)
    except OSError as exc:
        print(f"WARNING: evaluation cache unavailable ({exc}); running without cache.")
        return None


def build_git_runner(profile: Dict[str, Any]) -> EnvironmentRunner:
    """Runner for git history mutation.

    Docker profiles bind-mount the host checkout into the runtime container.
    Checkouts against a Windows-mounted `.git` from
    Linux git are fragile (index.lock / filesystem semantics). Use host git for
    checkout/diff/rev-list and keep Docker for project commands.
    """
    runtime_config = profile.get("runtime") or {}
    if runtime_config.get("type") == "docker":
        return LocalRunner(profile)
    return build_runner(profile)
