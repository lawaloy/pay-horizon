"""Runtime runners: where commands actually execute.

Two supported runtimes:

  - LocalRunner  : run commands as subprocesses on the host (Linux/Mac/CI,
                    or Windows for Windows-native targets).
  - DockerRunner : run commands inside a container. Recommended path for
                    Windows users and for any environment where you want
                    reproducibility (Postgres/Redis/Ruby preinstalled in
                    the image, no per-developer setup).

Adapters call `runner.run(command, cwd)` and never need to know which
runtime is in play. Adapter-specific tooling tweaks (e.g. Ruby's
`ruby -S bundle ...` Windows workaround) consult `runner.target_os`.
"""

import platform
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Optional

from .command_runner import CommandRunner, _runtime_timeout_seconds, subprocess_capture_text_kw
from .docker_daemon import ensure_docker_ready


class EnvironmentRunner(ABC):
    """Abstract base class for running commands in different environments."""

    @abstractmethod
    def run(self, command: str, cwd: Path) -> subprocess.CompletedProcess:
        """Run a command in the specified working directory.

        Returns:
            CompletedProcess with returncode, stdout, stderr.
        """
        raise NotImplementedError

    @property
    def target_os(self) -> str:
        """OS the runner ultimately executes commands on (not the host).

        Used by adapters that need to apply OS-specific tweaks. Returns
        one of `platform.system()`'s values: typically `Windows`,
        `Linux`, or `Darwin`.
        """
        return "Linux"


class LocalRunner(EnvironmentRunner):
    """Run commands as a subprocess on the host."""

    def __init__(self, profile: Optional[Dict[str, Any]] = None):
        self.command_runner = CommandRunner(profile)

    @property
    def target_os(self) -> str:
        return platform.system() or "Linux"

    def run(self, command: str, cwd: Path) -> subprocess.CompletedProcess:
        completed, _ = self.command_runner.run(command, cwd)
        return completed


class DockerRunner(EnvironmentRunner):
    """Run commands inside an already-running Docker container via `docker exec`.

    The orchestrator does not manage container lifecycle. The expected
    workflow is:

        1. The user brings up a compose stack (e.g. runtimes/rails/) once.
        2. Payhorizon exec's into the named runtime container for every
           command -- git ops, probes, signals, test runs.

    Why exec, not `docker run`:
        - The cost of starting a fresh container per command is ~1-3s.
          Multiplied by hundreds of git ops + probe runs in a single scan,
          that's lost time for nothing.
        - Per-command containers don't share state. RSpec's first run in a
          fresh container does Bootsnap warm-up + DB schema load every time.
        - The runtime container has Postgres / Redis sidecars on its
          private network. We need that network membership to persist.

    DockerRunner supports optional multi-Ruby mode when enabled in the profile:

        runtime:
          multi_ruby:
            enabled: true
            known_versions: ["3.3.7", "4.0.2"]

    Requires a runtime image that baked those versions into ``/opt/ruby/<ver>/``
    and ships ``ruby-path.sh`` under ``/usr/local/lib/payhorizon/``.

    Profile shape:

        runtime:
          type: docker
          container: payhorizon-mastodon-runtime    # required: container name
          workspace_path: /workspace                  # optional, defaults to /workspace
    """

    def __init__(self, profile: Optional[Dict[str, Any]] = None):
        profile = profile or {}
        runtime = profile.get("runtime", {}) or {}
        self.container = runtime.get("container")
        if not self.container:
            raise ValueError(
                "DockerRunner requires `runtime.container` in the profile "
                "(the name of an already-running container, typically a "
                "compose service). Bring up your stack with "
                "`docker compose up -d` first."
            )
        self.workspace_path = runtime.get("workspace_path", "/workspace")
        self.profile_env = profile.get("env", {}) or {}
        self.command_timeout = _runtime_timeout_seconds(profile)
        mr = runtime.get("multi_ruby")
        self._multi_ruby_enabled = isinstance(mr, dict) and bool(mr.get("enabled"))
        ensure_docker_ready()

    @property
    def target_os(self) -> str:
        return "Linux"

    def run(self, command: str, cwd: Path) -> subprocess.CompletedProcess:
        # `cwd` is the orchestrator's view of the repo (a host path). Inside
        # the container the same files live at `workspace_path` -- enforced
        # by the compose volume mount. We deliberately ignore `cwd` here:
        # any host-vs-container path translation is the bind-mount's job.
        env_args: list[str] = []
        for key, value in self.profile_env.items():
            env_args.extend(["-e", f"{key}={value}"])

        cmd = (
            'source "/usr/local/lib/payhorizon/ruby-path.sh" && '
            + command
            if self._multi_ruby_enabled
            else command
        )

        argv = [
            "docker",
            "exec",
            "-w",
            self.workspace_path,
            *env_args,
            self.container,
            "bash",
            "-lc",
            cmd,
        ]

        kw: Dict[str, Any] = dict(text=True, capture_output=True)
        kw.update(subprocess_capture_text_kw())
        if self.command_timeout is not None and self.command_timeout > 0:
            kw["timeout"] = self.command_timeout
        try:
            return subprocess.run(argv, **kw)
        except subprocess.TimeoutExpired as exc:
            return subprocess.CompletedProcess(
                args=argv,
                returncode=124,
                stdout=exc.stdout or "",
                stderr=(exc.stderr or "") + ("\n" if exc.stderr else "") + "[timed out]",
            )
