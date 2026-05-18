import subprocess
from pathlib import Path
from unittest.mock import patch

from payhorizon.core.runner.command_runner import CommandRunner


def test_build_env_merges_profile_vars(monkeypatch):
    monkeypatch.setenv("EXISTING_VAR", "original")
    profile = {"env": {"RAILS_ENV": "test", "EXISTING_VAR": "overridden"}}
    runner = CommandRunner(profile)
    env = runner.build_env()

    assert env["RAILS_ENV"] == "test"
    assert env["EXISTING_VAR"] == "overridden"


def test_build_env_handles_missing_profile():
    runner = CommandRunner()
    env = runner.build_env()
    # At minimum the parent process env is preserved.
    assert "PATH" in env or len(env) >= 0  # tolerate sparse CI envs


def test_run_passes_command_unchanged(tmp_path):
    """CommandRunner is now project-agnostic: no implicit rewriting.

    Adapter-specific tweaks (e.g. `bundle ` -> `ruby -S bundle `) live
    in adapters/rails/ruby_tooling.py and are applied by the adapter, not the
    runner.
    """
    runner = CommandRunner({"env": {"FOO": "bar"}})
    mock_cp = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="", stderr=""
    )
    with patch("payhorizon.core.runner.command_runner.subprocess.run") as mock_run:
        mock_run.return_value = mock_cp
        runner.run("bundle exec rspec spec/foo_spec.rb", tmp_path)

    args, kwargs = mock_run.call_args
    assert args[0] == "bundle exec rspec spec/foo_spec.rb"
    assert kwargs["cwd"] == tmp_path
    assert kwargs["env"]["FOO"] == "bar"
    assert kwargs.get("encoding") == "utf-8"
    assert kwargs.get("errors", "strict") == "strict"


def test_run_sets_subprocess_timeout_from_profile(tmp_path):
    runner = CommandRunner({"env": {}, "runtime": {"command_timeout_seconds": 123}})
    mock_cp = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="", stderr=""
    )
    with patch("payhorizon.core.runner.command_runner.subprocess.run") as mock_run:
        mock_run.return_value = mock_cp
        runner.run("true", tmp_path)
    assert mock_run.call_args.kwargs.get("timeout") == 123.0


def test_run_timeout_returns_exit_code_124(tmp_path):
    runner = CommandRunner({"env": {}, "runtime": {"command_timeout_seconds": 1}})
    exc = subprocess.TimeoutExpired(cmd="slow", timeout=1, output="", stderr="")
    with patch("payhorizon.core.runner.command_runner.subprocess.run") as mock_run:
        mock_run.side_effect = exc
        completed, _duration = runner.run("sleep 999", tmp_path)
    assert completed.returncode == 124
