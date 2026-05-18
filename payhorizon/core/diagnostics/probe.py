"""Probes: cheap commands that verify the runtime environment is usable.

A probe is a small, fast command (e.g. `ruby -v`, `redis-cli ping`) that
proves a prerequisite is satisfied without doing real work. Probes are
declared in profiles under the top-level `probes:` key and executed via
the same EnvironmentRunner that signals use, so they exercise the exact
runtime path the scan will take.

Required probes block a scan; optional probes only warn.
"""

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..runner.environment_runner import EnvironmentRunner


@dataclass
class ProbeSpec:
    """Declarative probe definition loaded from a profile."""

    name: str
    command: str
    required: bool = True
    description: str = ""

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> Optional["ProbeSpec"]:
        name = raw.get("name")
        command = raw.get("command")
        if not name or not command:
            return None
        return cls(
            name=str(name),
            command=str(command),
            required=bool(raw.get("required", True)),
            description=str(raw.get("description", "")),
        )


@dataclass
class ProbeResult:
    """Outcome of running a single probe."""

    spec: ProbeSpec
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0
    error: Optional[str] = None  # populated when the probe could not be executed at all

    @property
    def passed(self) -> bool:
        return self.error is None and self.exit_code == 0

    def short_message(self, limit: int = 200) -> str:
        """First non-empty line of stderr (then stdout, then error), truncated."""
        for source in (self.stderr, self.stdout, self.error or ""):
            for line in source.splitlines():
                line = line.strip()
                if line:
                    return line[:limit]
        return ""


def load_probes(profile: Dict[str, Any]) -> List[ProbeSpec]:
    """Parse the `probes:` section of a profile into ProbeSpec instances.

    Unknown / malformed entries are skipped silently. Returns [] if the
    section is missing.
    """
    raw_section = profile.get("probes") or []
    if not isinstance(raw_section, list):
        return []

    probes: List[ProbeSpec] = []
    for entry in raw_section:
        if not isinstance(entry, dict):
            continue
        spec = ProbeSpec.from_dict(entry)
        if spec is not None:
            probes.append(spec)
    return probes


def run_probe(probe: ProbeSpec, runner: EnvironmentRunner, cwd: Path) -> ProbeResult:
    """Execute one probe via the given runner; never raises on command failure."""
    start = time.time()
    try:
        completed = runner.run(probe.command, cwd)
    except Exception as exc:  # pragma: no cover - defensive: runner-level explosions
        return ProbeResult(
            spec=probe,
            exit_code=None,
            duration_seconds=time.time() - start,
            error=f"runner raised: {exc!r}",
        )

    return ProbeResult(
        spec=probe,
        exit_code=getattr(completed, "returncode", None),
        stdout=(getattr(completed, "stdout", "") or "")[-2000:],
        stderr=(getattr(completed, "stderr", "") or "")[-2000:],
        duration_seconds=time.time() - start,
    )


def run_probes(
    probes: List[ProbeSpec],
    runner: EnvironmentRunner,
    cwd: Path,
) -> List[ProbeResult]:
    """Run all probes sequentially. Sequential is intentional: probes are
    cheap and ordered output reads better in `doctor`."""
    return [run_probe(p, runner, cwd) for p in probes]
