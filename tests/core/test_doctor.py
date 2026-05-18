import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.diagnostics.doctor import (
    DoctorReport,
    diagnose,
    render_report,
    _repo_path_warnings,
)
from payhorizon.core.diagnostics.probe import ProbeResult, ProbeSpec


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _make_repo(tmp_path: Path, name: str = "repo", with_git: bool = True) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    if with_git:
        (repo / ".git").mkdir()
    return repo


# ---------------------------------------------------------------------------
# DoctorReport semantics
# ---------------------------------------------------------------------------


def test_report_healthy_when_repo_ok_and_no_required_failures():
    report = DoctorReport(
        repo_path=Path("/x"),
        repo_exists=True,
        is_git_repo=True,
        runtime_type="local",
        probe_results=[
            ProbeResult(spec=ProbeSpec(name="r", command="x", required=False), exit_code=1),
        ],
    )
    assert report.healthy is True
    assert report.optional_failures and not report.required_failures


def test_report_unhealthy_when_required_probe_fails():
    report = DoctorReport(
        repo_path=Path("/x"),
        repo_exists=True,
        is_git_repo=True,
        runtime_type="local",
        probe_results=[
            ProbeResult(spec=ProbeSpec(name="r", command="x", required=True), exit_code=1),
        ],
    )
    assert report.healthy is False
    assert report.required_failures


def test_report_unhealthy_when_repo_missing():
    report = DoctorReport(
        repo_path=Path("/missing"),
        repo_exists=False,
        is_git_repo=False,
        runtime_type="local",
    )
    assert report.healthy is False


def test_report_unhealthy_when_dir_exists_but_not_git():
    report = DoctorReport(
        repo_path=Path("/x"),
        repo_exists=True,
        is_git_repo=False,
        runtime_type="local",
    )
    assert report.healthy is False


# ---------------------------------------------------------------------------
# Repo-path warnings
# ---------------------------------------------------------------------------


def test_repo_path_warnings_currently_returns_no_warnings():
    """Placeholder until a future runner introduces a path-trap to warn about."""
    assert _repo_path_warnings("local", Path("/anywhere")) == []
    assert _repo_path_warnings("docker", Path("/anywhere")) == []


# ---------------------------------------------------------------------------
# diagnose() integration
# ---------------------------------------------------------------------------


def test_diagnose_skips_probes_when_repo_missing(tmp_path):
    profile = {
        "project": {"repo_path": str(tmp_path / "does_not_exist")},
        "runtime": {"type": "local"},
        "probes": [{"name": "p1", "command": "echo p1"}],
    }
    runner = MagicMock()

    report = diagnose(profile, runner)

    assert report.repo_exists is False
    assert report.probe_results == []
    runner.run.assert_not_called()


def test_diagnose_runs_probes_against_real_repo(tmp_path):
    repo = _make_repo(tmp_path)
    profile = {
        "project": {"repo_path": str(repo)},
        "runtime": {"type": "local"},
        "probes": [
            {"name": "ok_probe", "command": "echo ok"},
            {"name": "bad_probe", "command": "fail", "required": False},
        ],
    }
    runner = MagicMock()
    runner.run.side_effect = [
        _completed(returncode=0, stdout="ok"),
        _completed(returncode=2, stderr="nope"),
    ]

    report = diagnose(profile, runner)

    assert report.repo_exists is True
    assert report.is_git_repo is True
    assert [r.spec.name for r in report.probe_results] == ["ok_probe", "bad_probe"]
    assert report.healthy is True  # the failure was optional


def test_diagnose_marks_unhealthy_on_required_probe_failure(tmp_path):
    repo = _make_repo(tmp_path)
    profile = {
        "project": {"repo_path": str(repo)},
        "runtime": {"type": "local"},
        "probes": [{"name": "must_pass", "command": "x"}],
    }
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=1, stderr="missing")

    report = diagnose(profile, runner)
    assert report.healthy is False
    assert report.required_failures[0].spec.name == "must_pass"


# ---------------------------------------------------------------------------
# render_report basic shape (smoke test, not pinning exact wording)
# ---------------------------------------------------------------------------


def test_render_report_pass(tmp_path):
    repo = _make_repo(tmp_path)
    report = DoctorReport(
        repo_path=repo,
        repo_exists=True,
        is_git_repo=True,
        runtime_type="local",
        probe_results=[
            ProbeResult(spec=ProbeSpec(name="ruby", command="ruby -v"), exit_code=0),
        ],
    )
    text = render_report(report)
    assert "Doctor: PASS" in text
    assert "OK   ruby" in text or "OK  ruby" in text


def test_render_report_fail_lists_failures(tmp_path):
    repo = _make_repo(tmp_path)
    report = DoctorReport(
        repo_path=repo,
        repo_exists=True,
        is_git_repo=True,
        runtime_type="local",
        warnings=["Some non-fatal warning surfaced by a future runner."],
        probe_results=[
            ProbeResult(
                spec=ProbeSpec(name="rspec_gem", command="x", required=True),
                exit_code=1,
                stderr="not found",
            ),
        ],
    )
    text = render_report(report)
    assert "Doctor: FAIL" in text
    assert "required probe failed: rspec_gem" in text
    assert "non-fatal warning" in text


def test_render_report_missing_repo():
    report = DoctorReport(
        repo_path=Path("/nope"),
        repo_exists=False,
        is_git_repo=False,
        runtime_type="local",
    )
    text = render_report(report)
    assert "MISSING" in text
    assert "Doctor: FAIL" in text
