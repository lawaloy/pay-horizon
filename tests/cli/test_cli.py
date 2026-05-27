"""End-to-end style tests for the CLI subcommands.

We do not actually invoke argparse for `clone` and `doctor`; we call the
public functions directly and patch out subprocess/runner boundaries.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from payhorizon import cli


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


# ---------------------------------------------------------------------------
# _build_runner
# ---------------------------------------------------------------------------


def test_build_runner_local():
    runner = cli._build_runner({"runtime": {"type": "local"}})
    assert runner.__class__.__name__ == "LocalRunner"


def test_build_runner_docker():
    runner = cli._build_runner(
        {"runtime": {"type": "docker", "container": "payhorizon-mastodon-runtime"}}
    )
    assert runner.__class__.__name__ == "DockerRunner"


def test_build_runner_docker_requires_container():
    with pytest.raises(ValueError) as exc:
        cli._build_runner({"runtime": {"type": "docker"}})
    assert "runtime.container" in str(exc.value)


def test_build_runner_default_is_local():
    runner = cli._build_runner({})
    assert runner.__class__.__name__ == "LocalRunner"


def test_build_runner_unknown_raises_with_known_types():
    with pytest.raises(ValueError) as exc:
        cli._build_runner({"runtime": {"type": "wsl"}})
    msg = str(exc.value)
    assert "wsl" in msg
    assert "local" in msg and "docker" in msg


# ---------------------------------------------------------------------------
# clone
# ---------------------------------------------------------------------------


def _write_profile(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "profiles" / "p.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    return p


def test_clone_invokes_git_when_target_missing(tmp_path):
    profile_file = _write_profile(
        tmp_path,
        f"""
workspace:
  upstream: https://example.test/repo.git
project:
  name: target
  repo_path: {tmp_path / "target"}
""",
    )

    with patch("payhorizon.cli.commands.clone.subprocess.run") as mock_run:
        mock_run.return_value = _completed(returncode=0)
        rc = cli.clone(str(profile_file))

    assert rc == 0
    mock_run.assert_called_once()
    args = mock_run.call_args[0][0]
    assert args[:2] == ["git", "clone"]
    assert args[2] == "https://example.test/repo.git"
    assert args[3] == str(tmp_path / "target")


def test_clone_skips_when_target_exists(tmp_path, capsys):
    target = tmp_path / "target"
    target.mkdir()
    profile_file = _write_profile(
        tmp_path,
        f"""
workspace:
  upstream: https://example.test/repo.git
project:
  name: target
  repo_path: {target}
""",
    )

    with patch("payhorizon.cli.commands.clone.subprocess.run") as mock_run:
        rc = cli.clone(str(profile_file))

    assert rc == 0
    mock_run.assert_not_called()
    out = capsys.readouterr().out
    assert "Already present" in out


def test_clone_errors_without_upstream(tmp_path, capsys):
    profile_file = _write_profile(
        tmp_path,
        f"""
project:
  name: target
  repo_path: {tmp_path / "target"}
""",
    )

    rc = cli.clone(str(profile_file))
    assert rc == 1
    out = capsys.readouterr().out
    assert "no `workspace.upstream`" in out


# ---------------------------------------------------------------------------
# doctor (light end-to-end via patched runner)
# ---------------------------------------------------------------------------


def test_doctor_returns_zero_when_repo_ok_and_no_probes(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    profile_file = _write_profile(
        tmp_path,
        f"""
project:
  name: x
  repo_path: {repo}
runtime:
  type: local
""",
    )

    rc = cli.doctor(str(profile_file))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Doctor: PASS" in out


def test_doctor_returns_nonzero_when_repo_missing(tmp_path, capsys):
    profile_file = _write_profile(
        tmp_path,
        f"""
project:
  name: x
  repo_path: {tmp_path / "nope"}
runtime:
  type: local
""",
    )
    rc = cli.doctor(str(profile_file))
    assert rc == 1
    out = capsys.readouterr().out
    assert "Doctor: FAIL" in out


def test_doctor_runs_required_probe_through_runner(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    profile_file = _write_profile(
        tmp_path,
        f"""
project:
  name: x
  repo_path: {repo}
runtime:
  type: local
probes:
  - name: ruby
    command: "ruby -v"
""",
    )

    fake_runner = MagicMock()
    fake_runner.run.return_value = _completed(returncode=0, stdout="ruby 3.3")

    with patch("payhorizon.cli.commands.doctor.build_runner", return_value=fake_runner):
        rc = cli.doctor(str(profile_file))

    assert rc == 0
    fake_runner.run.assert_called_once_with("ruby -v", repo)
    assert "Doctor: PASS" in capsys.readouterr().out


def test_doctor_fails_when_required_probe_fails(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    profile_file = _write_profile(
        tmp_path,
        f"""
project:
  name: x
  repo_path: {repo}
runtime:
  type: local
probes:
  - name: rspec
    command: "ls /nope"
""",
    )

    fake_runner = MagicMock()
    fake_runner.run.return_value = _completed(returncode=1, stderr="No such file")

    with patch("payhorizon.cli.commands.doctor.build_runner", return_value=fake_runner):
        rc = cli.doctor(str(profile_file))

    assert rc == 1
    out = capsys.readouterr().out
    assert "Doctor: FAIL" in out
    assert "rspec" in out


# ---------------------------------------------------------------------------
# up / down (lifecycle wrappers around `docker compose`)
# ---------------------------------------------------------------------------


def _make_repo_with_rails_template(tmp_path: Path) -> Path:
    """Build a minimal repo-root layout that lifecycle resolution accepts."""
    (tmp_path / "profiles" / "mastodon").mkdir(parents=True)
    (tmp_path / "runtimes" / "rails").mkdir(parents=True)
    (tmp_path / "runtimes" / "rails" / "docker-compose.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    return tmp_path


def _docker_profile(tmp_path: Path, body: str = "") -> Path:
    profile = tmp_path / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text(
        body
        or "runtime:\n  type: docker\n  framework: rails\n  container: c\n",
        encoding="utf-8",
    )
    (tmp_path / "profiles" / "mastodon" / "changed_tests.env").write_text(
        "PROJECT=mastodon\n", encoding="utf-8"
    )
    return profile


def test_up_invokes_docker_compose_with_resolved_args(tmp_path, capsys):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo)

    fake_run = MagicMock(return_value=_completed(returncode=0))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        rc = cli.up(str(profile), build=True)

    assert rc == 0
    fake_run.assert_called_once()
    cmd = fake_run.call_args[0][0]
    assert cmd[:2] == ["docker", "compose"]
    assert "-f" in cmd
    assert "--env-file" in cmd
    assert cmd[-3:] == ["up", "-d", "--build"]


def test_up_injects_resolved_absolute_project_repo_path_into_compose_env(
    tmp_path, monkeypatch
):
    repo = _make_repo_with_rails_template(tmp_path)
    clone_dir = repo / "mastodon"
    clone_dir.mkdir()
    yaml_body = (
        "project:\n"
        "  name: mastodon\n"
        "  type: rails\n"
        "runtime:\n"
        "  type: docker\n"
        "  framework: rails\n"
        "  container: c\n"
    )
    profile = repo / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text(yaml_body, encoding="utf-8")
    (repo / "profiles" / "mastodon" / "changed_tests.env").write_text(
        "PROJECT=mastodon\nPROJECT_REPO_PATH=../../mastodon\n",
        encoding="utf-8",
    )

    monkeypatch.setenv(
        "PAYHORIZON_TEST_PARENT_ENV_MARK", "parent"
    )

    resolved_abs = str(clone_dir.resolve())
    fake_run = MagicMock(return_value=_completed(returncode=0))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        rc = cli.up(str(profile), build=True)

    assert rc == 0
    fake_run.assert_called_once()
    kw = fake_run.call_args.kwargs
    env = kw.get("env")
    assert env is not None
    assert env["PAYHORIZON_TEST_PARENT_ENV_MARK"] == "parent"
    assert env["PROJECT_REPO_PATH"] == resolved_abs


def test_up_omits_build_when_no_build_passed(tmp_path):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo)

    fake_run = MagicMock(return_value=_completed(returncode=0))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        cli.up(str(profile), build=False)

    cmd = fake_run.call_args[0][0]
    assert "--build" not in cmd
    assert cmd[-2:] == ["up", "-d"]


def test_down_passes_volumes_flag_when_requested(tmp_path):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo)

    fake_run = MagicMock(return_value=_completed(returncode=0))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        cli.down(str(profile), volumes=True)

    cmd = fake_run.call_args[0][0]
    assert cmd[-2:] == ["down", "-v"]


def test_down_omits_volumes_flag_by_default(tmp_path):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo)

    fake_run = MagicMock(return_value=_completed(returncode=0))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        cli.down(str(profile), volumes=False)

    cmd = fake_run.call_args[0][0]
    assert cmd[-1] == "down"
    assert "-v" not in cmd


def test_up_errors_clearly_on_local_runtime(tmp_path, capsys):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo, body="runtime:\n  type: local\n")

    rc = cli.up(str(profile), build=True)

    assert rc == 1
    out = capsys.readouterr().out
    assert "docker runtimes" in out


def test_up_errors_clearly_when_env_file_missing(tmp_path, capsys):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = repo / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text(
        "runtime:\n  type: docker\n  framework: rails\n  container: c\n",
        encoding="utf-8",
    )
    # Note: no .env file written.

    rc = cli.up(str(profile), build=True)

    assert rc == 1
    out = capsys.readouterr().out
    assert ".env" in out


def test_up_errors_clearly_when_framework_missing(tmp_path, capsys):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(
        repo,
        body="runtime:\n  type: docker\n  container: c\n",
    )

    rc = cli.up(str(profile), build=True)

    assert rc == 1
    out = capsys.readouterr().out
    assert "runtime.framework" in out


def test_up_propagates_compose_nonzero_exit(tmp_path):
    repo = _make_repo_with_rails_template(tmp_path)
    profile = _docker_profile(repo)

    fake_run = MagicMock(return_value=_completed(returncode=2))
    with patch("payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run):
        rc = cli.up(str(profile), build=True)

    assert rc == 2
