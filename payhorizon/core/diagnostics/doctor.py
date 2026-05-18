"""Doctor: pre-flight diagnosis for a profile.

Verifies that a profile is runnable before a scan kicks off, by checking:
  - the configured repo_path exists and is a git repository
  - the runtime is sane
  - every declared probe passes (required probes block; optional probes warn)

Used by the `doctor` CLI command and as a pre-flight gate inside `scan`.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from ..runner.environment_runner import EnvironmentRunner
from .probe import ProbeResult, load_probes, run_probes


@dataclass
class DoctorReport:
    repo_path: Path
    repo_exists: bool
    is_git_repo: bool
    runtime_type: str
    warnings: List[str] = field(default_factory=list)
    probe_results: List[ProbeResult] = field(default_factory=list)

    @property
    def required_failures(self) -> List[ProbeResult]:
        return [r for r in self.probe_results if r.spec.required and not r.passed]

    @property
    def optional_failures(self) -> List[ProbeResult]:
        return [r for r in self.probe_results if (not r.spec.required) and not r.passed]

    @property
    def healthy(self) -> bool:
        """True iff repo is valid and every required probe passed."""
        return (
            self.repo_exists
            and self.is_git_repo
            and not self.required_failures
        )


def _repo_path_warnings(runtime_type: str, repo_path: Path) -> List[str]:
    """Surface known performance / portability traps based on path + runtime.

    Currently a placeholder: there are no runtime-specific path traps in
    the supported set (`local`, `docker`). Kept as an extension point for
    future runners (e.g. remote SSH).
    """
    return []


def diagnose(profile: Dict[str, Any], runner: EnvironmentRunner) -> DoctorReport:
    """Build a DoctorReport for the given profile + runner.

    Probes are only executed if the repo path exists; otherwise running them
    against a missing cwd would surface confusing errors. The repo-missing
    case is itself a hard failure reflected in `healthy`.
    """
    project = profile.get("project") or {}
    repo_path = Path(str(project.get("repo_path", ""))).expanduser()

    repo_exists = repo_path.exists()
    is_git_repo = repo_exists and (repo_path / ".git").exists()

    runtime_type = (profile.get("runtime") or {}).get("type", "local")

    warnings = _repo_path_warnings(runtime_type, repo_path)

    probe_results: List[ProbeResult] = []
    if repo_exists:
        probe_results = run_probes(load_probes(profile), runner, repo_path)

    return DoctorReport(
        repo_path=repo_path,
        repo_exists=repo_exists,
        is_git_repo=is_git_repo,
        runtime_type=runtime_type,
        warnings=warnings,
        probe_results=probe_results,
    )


def render_report(report: DoctorReport) -> str:
    """Human-readable rendering used by the CLI doctor command."""
    lines: List[str] = []
    lines.append(f"Repository: {report.repo_path}")
    if not report.repo_exists:
        lines.append("  status:    MISSING")
    elif not report.is_git_repo:
        lines.append("  status:    EXISTS, but no .git directory")
    else:
        lines.append("  status:    OK (git repository)")

    lines.append(f"Runtime:    {report.runtime_type}")

    if report.warnings:
        lines.append("")
        lines.append("Warnings:")
        for w in report.warnings:
            lines.append(f"  ! {w}")

    if report.probe_results:
        lines.append("")
        lines.append("Probes:")
        for result in report.probe_results:
            mark = "OK  " if result.passed else "FAIL"
            optional_tag = "" if result.spec.required else " (optional)"
            timing = f"  [{result.duration_seconds:.2f}s]" if result.duration_seconds else ""
            lines.append(f"  {mark} {result.spec.name}{optional_tag}{timing}")
            if not result.passed:
                if result.exit_code is not None:
                    lines.append(f"        exit_code: {result.exit_code}")
                detail = result.short_message()
                if detail:
                    lines.append(f"        {detail}")

    lines.append("")
    if report.healthy:
        warn_count = len(report.optional_failures) + len(report.warnings)
        suffix = (
            f" ({warn_count} warning{'s' if warn_count != 1 else ''})"
            if warn_count
            else ""
        )
        lines.append(f"Doctor: PASS{suffix}")
    else:
        lines.append("Doctor: FAIL")
        if not report.repo_exists:
            lines.append(f"  - repo_path does not exist: {report.repo_path}")
        elif not report.is_git_repo:
            lines.append(f"  - not a git repository: {report.repo_path}")
        for r in report.required_failures:
            lines.append(f"  - required probe failed: {r.spec.name}")

    return "\n".join(lines)
