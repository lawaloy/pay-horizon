import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from payhorizon.core.runner.environment_runner import (
    DockerRunner,
    LocalRunner,
)


# ---------------------------------------------------------------------------
# LocalRunner
# ---------------------------------------------------------------------------


class TestLocalRunner:
    def test_run_delegates_to_command_runner(self):
        profile = {"env": {"TEST_VAR": "test_value"}}
        runner = LocalRunner(profile)

        with patch.object(runner.command_runner, "run") as mock_run:
            mock_completed = MagicMock()
            mock_run.return_value = (mock_completed, 1.5)

            result = runner.run("echo hello", Path("/tmp"))

            mock_run.assert_called_once_with("echo hello", Path("/tmp"))
            assert result == mock_completed

    def test_run_without_profile(self):
        runner = LocalRunner()

        with patch.object(runner.command_runner, "run") as mock_run:
            mock_run.return_value = (MagicMock(), 0.0)
            runner.run("ls", Path("/tmp"))

    def test_target_os_reflects_host(self):
        runner = LocalRunner()
        assert runner.target_os in {"Windows", "Linux", "Darwin"}


# ---------------------------------------------------------------------------
# DockerRunner
# ---------------------------------------------------------------------------


def _docker_profile(container="payhorizon-mastodon-runtime", **extra_runtime):
    runtime = {"container": container}
    runtime.update(extra_runtime)
    return {"runtime": runtime}


class TestDockerRunnerConstruction:
    def test_requires_container_name(self):
        with pytest.raises(ValueError) as exc:
            DockerRunner({})
        assert "runtime.container" in str(exc.value)

    def test_requires_container_name_when_runtime_missing(self):
        with pytest.raises(ValueError):
            DockerRunner({"runtime": {"type": "docker"}})

    def test_default_workspace_path_is_slash_workspace(self):
        runner = DockerRunner(_docker_profile())
        assert runner.workspace_path == "/workspace"

    def test_workspace_path_can_be_overridden(self):
        runner = DockerRunner(_docker_profile(workspace_path="/app"))
        assert runner.workspace_path == "/app"


class TestDockerRunnerRun:
    @patch("payhorizon.core.runner.environment_runner.subprocess.run")
    def test_run_invokes_docker_exec_with_workdir(self, mock_run):
        mock_run.return_value = MagicMock()
        runner = DockerRunner(_docker_profile())

        runner.run("ruby -v", Path("/whatever/host/path"))

        argv = mock_run.call_args[0][0]
        assert argv[0:2] == ["docker", "exec"]
        assert "-w" in argv
        assert argv[argv.index("-w") + 1] == "/workspace"
        assert "payhorizon-mastodon-runtime" in argv
        # the command string is the last arg; bash -lc <cmd>
        assert argv[-3:] == ["bash", "-lc", "ruby -v"]

    @patch("payhorizon.core.runner.environment_runner.subprocess.run")
    def test_multi_ruby_prefix_sources_ruby_path_before_command(self, mock_run):
        mock_run.return_value = MagicMock()
        profile = _docker_profile()
        profile["runtime"]["multi_ruby"] = {"enabled": True}
        runner = DockerRunner(profile)

        runner.run("bundle exec rspec spec/a_spec.rb", Path("/host/repo"))

        bash_lc = mock_run.call_args[0][0][-1]
        assert bash_lc.startswith(
            'source "/usr/local/lib/payhorizon/ruby-path.sh" && '
        )
        assert "bundle exec rspec spec/a_spec.rb" in bash_lc

    @patch("payhorizon.core.runner.environment_runner.subprocess.run")
    def test_run_passes_profile_env_as_e_flags(self, mock_run):
        mock_run.return_value = MagicMock()
        profile = _docker_profile()
        profile["env"] = {"RAILS_ENV": "test", "FOO": "bar"}
        runner = DockerRunner(profile)

        runner.run("env | sort", Path("/whatever"))

        argv = mock_run.call_args[0][0]
        # Each env var contributes a `-e KEY=VALUE` pair
        assert "-e" in argv
        assert "RAILS_ENV=test" in argv
        assert "FOO=bar" in argv

    @patch("payhorizon.core.runner.environment_runner.subprocess.run")
    def test_run_does_not_use_shell_true(self, mock_run):
        """Argv form prevents host-shell quoting bugs."""
        mock_run.return_value = MagicMock()
        runner = DockerRunner(_docker_profile())
        runner.run("echo hello", Path("/whatever"))

        kwargs = mock_run.call_args[1]
        assert kwargs.get("text") is True
        assert kwargs.get("capture_output") is True
        assert kwargs.get("encoding") == "utf-8"
        assert kwargs.get("errors", "strict") == "strict"
        assert "shell" not in kwargs or kwargs["shell"] is False

    @patch("payhorizon.core.runner.environment_runner.subprocess.run")
    def test_run_ignores_host_cwd(self, mock_run):
        """The container path is fixed by the bind-mount, not by the
        host-side `cwd` argument."""
        mock_run.return_value = MagicMock()
        runner = DockerRunner(_docker_profile())

        runner.run("pwd", Path("C:/Users/me/projects/mastodon"))

        argv = mock_run.call_args[0][0]
        joined = " ".join(argv)
        assert "C:/Users/me" not in joined
        assert "/workspace" in joined

    def test_target_os_is_linux(self):
        runner = DockerRunner(_docker_profile())
        assert runner.target_os == "Linux"
