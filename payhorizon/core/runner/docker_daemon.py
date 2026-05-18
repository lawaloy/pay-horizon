"""Best-effort **Docker daemon** readiness (especially Docker Desktop on Windows).

This module does **not** start your compose stack or runtime container --- only
the machine-wide daemon that serves ``docker ps`` / ``docker compose``. On
Windows we may spawn Docker Desktop once and wait until ``docker ps`` works.
Use ``payhorizon up`` or ``cli._ensure_runtime_up`` (also invoked by ``scan``
and ``doctor`` for docker profiles) to create or start
``payhorizon-<project>-runtime`` and its sidecars.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from payhorizon.core.runner.command_runner import subprocess_capture_text_kw

_LAUNCH_TRIED = False


class DockerUnavailableError(RuntimeError):
    """Raised when the Docker daemon stays unreachable after a best-effort wait."""


def docker_daemon_ready() -> bool:
    try:
        r = subprocess.run(
            ["docker", "ps"],
            capture_output=True,
            text=True,
            timeout=15,
            **subprocess_capture_text_kw(),
        )
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _windows_docker_desktop_exe() -> Path | None:
    for rel in (
        Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"),
        Path(r"C:\Program Files (x86)\Docker\Docker\Docker Desktop.exe"),
    ):
        if rel.is_file():
            return rel
    return None


def ensure_docker_ready() -> None:
    """Raise DockerUnavailableError if the daemon cannot be reached."""
    global _LAUNCH_TRIED
    if docker_daemon_ready():
        return

    if sys.platform == "win32" and not _LAUNCH_TRIED:
        exe = _windows_docker_desktop_exe()
        if exe:
            print(
                "Docker daemon unreachable; launching Docker Desktop. "
                "This can take up to ~2 minutes..."
            )
            try:
                subprocess.Popen([str(exe)], close_fds=True)
            except OSError:
                pass
            _LAUNCH_TRIED = True
            deadline = time.time() + 120
            while time.time() < deadline:
                time.sleep(2)
                if docker_daemon_ready():
                    print("Docker daemon is ready.")
                    return

    raise DockerUnavailableError(
        "Cannot reach the Docker daemon. Start Docker Desktop (or your Linux "
        "Docker service), wait until `docker ps` succeeds in this terminal, "
        "then retry."
    )
