"""`payhorizon doctor` command."""

from __future__ import annotations

from payhorizon.core.config.profile import load_profile
from payhorizon.core.diagnostics.doctor import diagnose, render_report
from payhorizon.core.runner.docker_daemon import DockerUnavailableError

from payhorizon.cli.helpers import build_runner, ensure_runtime_up


def doctor(profile_path: str) -> int:
    """Pre-flight diagnosis: validate repo, runtime, and declared probes."""
    profile = load_profile(profile_path)
    # Match ``scan``: docker profiles need the compose stack up before any
    # ``docker exec`` probe.
    try:
        ensure_runtime_up(profile, profile_path)
    except (DockerUnavailableError, RuntimeError) as exc:
        print(f"Error: {exc}")
        return 2
    runner = build_runner(profile)
    report = diagnose(profile, runner)
    print(render_report(report))
    return 0 if report.healthy else 1
