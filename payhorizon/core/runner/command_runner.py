"""Local subprocess execution with profile-driven env merging.

Adapter-specific command rewriting (e.g. Ruby's `ruby -S bundle ...`
Windows workaround) lives in `payhorizon.adapters.rails.ruby_tooling` and
is applied by adapters before they hand the command to a runner. This
class is intentionally project-agnostic.
"""

import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


def subprocess_capture_text_kw() -> Dict[str, str]:
    """Decoding defaults for ``subprocess.run(..., text=True, capture_output=True)``.

    On Windows, ``encoding`` defaults to the console code page (often cp1252),
    which mis-decodes normal Docker/Linux subprocess output. Explicit UTF-8
    matches typical tool output; invalid UTF-8 surfaces as
    ``UnicodeDecodeError`` (default strict policy).
    """

    return {"encoding": "utf-8"}


def _runtime_timeout_seconds(profile: Optional[Dict[str, Any]]) -> Optional[float]:
    if not profile:
        return None
    rt = profile.get("runtime") or {}
    raw = rt.get("command_timeout_seconds")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


class CommandRunner:
    def __init__(self, profile: Optional[Dict[str, Any]] = None):
        self.profile_env = (profile or {}).get("env", {}) or {}
        self.command_timeout = _runtime_timeout_seconds(profile)

    def build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        env.update(self.profile_env)
        return env

    def run(self, command: str, cwd: Path) -> Tuple[subprocess.CompletedProcess, float]:
        env = self.build_env()

        start = time.time()
        kw: Dict[str, Any] = dict(
            shell=True,
            text=True,
            capture_output=True,
            env=env,
        )
        kw.update(subprocess_capture_text_kw())
        if self.command_timeout is not None and self.command_timeout > 0:
            kw["timeout"] = self.command_timeout
        try:
            completed = subprocess.run(command, cwd=cwd, **kw)
        except subprocess.TimeoutExpired as exc:
            completed = subprocess.CompletedProcess(
                args=command,
                returncode=124,
                stdout=exc.stdout or "",
                stderr=(exc.stderr or "") + ("\n" if exc.stderr else "") + "[timed out]",
            )
        duration = time.time() - start
        return completed, duration
