import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from payhorizon.core.runner.environment_runner import EnvironmentRunner
from payhorizon.core.recovery.recovery_dag import run_recovery_steps
from payhorizon.core.base.models import SignalResult, SignalStatus
from .base import ProjectAdapter


class CommandAdapter(ProjectAdapter):
    """Generic adapter: looks up a signal in the profile, runs it, classifies."""

    def __init__(self, runner: EnvironmentRunner):
        self.runner = runner
        # Per-step fingerprint cache for ``recovery.steps[*].fingerprint_files``.
        # Populated by ``recovery_prepare`` and consumed across probes to skip
        # `bundle check` / `yarn install --immutable` when lockfiles are
        # byte-identical between adjacent commits. Keyed by ``(repo_path, name)``.
        self._recovery_fingerprint_cache: Dict[Tuple[str, str], str] = {}

    def name(self) -> str:
        return "command"

    def detect(self, repo_path: Path) -> bool:
        return repo_path.exists()

    def setup(self, repo_path: Path, profile: Dict[str, Any]) -> None:
        for command in profile.get("setup", {}).get("commands", []):
            normalized = self.normalize_command(command)
            self.runner.run(normalized, repo_path)

    def recovery_prepare(self, repo_path: Path, profile: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Always-run guards, then either ``recovery.steps`` (DAG) or legacy preflight/repair."""
        cfg = profile.get("recovery")
        if not cfg or cfg.get("enabled") is False:
            return None

        raw_always = cfg.get("always_run") or []
        always_cmds: List[str] = []
        if isinstance(raw_always, str) and raw_always.strip():
            always_cmds = [raw_always.strip()]
        elif isinstance(raw_always, list):
            always_cmds = [c.strip() for c in raw_always if isinstance(c, str) and c.strip()]

        preflight = (cfg.get("preflight") or "").strip()
        legacy_commands = [c.strip() for c in (cfg.get("commands") or []) if isinstance(c, str) and c.strip()]
        post_repair = [c.strip() for c in (cfg.get("post_repair_commands") or []) if isinstance(c, str) and c.strip()]
        bundle_frozen = bool(cfg.get("bundle_install_frozen", False))

        steps = cfg.get("steps")
        use_steps = isinstance(steps, list) and len(steps) > 0
        legacy_body = bool(preflight or legacy_commands)

        if not always_cmds and not use_steps and not legacy_body and not post_repair:
            return None

        def freeze_bundle(cmd: str) -> str:
            if bundle_frozen:
                return self._freeze_bundle_install(cmd)
            return cmd

        def run_norm(cmd: str):
            normalized = self.normalize_command(freeze_bundle(cmd))
            return self.runner.run(normalized, repo_path)

        telemetry: Dict[str, Any] = {"engine": "steps" if use_steps else "legacy"}

        for cmd in always_cmds:
            run_norm(cmd)

        if use_steps:
            # Project a per-(repo, step) view of the fingerprint cache so
            # adjacent probes with byte-identical lockfiles can skip the
            # whole step (no `bundle check`, no `yarn install --immutable`).
            scoped_cache: Dict[str, str] = {}
            cache_key_prefix = str(repo_path)
            for (rp_str, step_name), fp in self._recovery_fingerprint_cache.items():
                if rp_str == cache_key_prefix:
                    scoped_cache[step_name] = fp
            telemetry["step_rows"] = run_recovery_steps(
                steps,
                run_normalized=run_norm,
                freeze_bundle_install=freeze_bundle,
                repo_path=repo_path,
                fingerprint_cache=scoped_cache,
            )
            # Promote any new fingerprints back to the long-lived cache.
            for step_name, fp in scoped_cache.items():
                self._recovery_fingerprint_cache[(cache_key_prefix, step_name)] = fp
        elif legacy_body:
            needs_repair = True
            if preflight:
                check = run_norm(preflight)
                if check.returncode == 0:
                    needs_repair = False
            if needs_repair and legacy_commands:
                for cmd in legacy_commands:
                    run_norm(cmd)
                if preflight:
                    run_norm(preflight)

        for cmd in post_repair:
            run_norm(cmd)

        return telemetry

    @staticmethod
    def _freeze_bundle_install(cmd: str) -> str:
        """Ensure ``bundle install`` uses ``--frozen`` when asked (deterministic-ish deps)."""
        stripped = cmd.strip()
        if not stripped.startswith("bundle install"):
            return cmd
        if "--frozen" in stripped:
            return cmd
        return stripped.replace("bundle install", "bundle install --frozen", 1)

    def normalize_command(self, command: str) -> str:
        """Hook for adapter-specific command rewriting.

        Default: no-op. Project-typed adapters (e.g. RailsAdapter) override
        this to apply tool-specific tweaks (Ruby's `ruby -S bundle ...`,
        Python's `python -m`, etc.) without having to leak that knowledge
        into the runtime runners.
        """
        return command

    def evaluate(self, repo_path: Path, commit_hash: str, signal: Any, profile: Dict[str, Any]) -> SignalResult:
        if isinstance(signal, dict):
            command = signal.get("command")
            signal_name = signal.get("name", command)
            if not command:
                raise ValueError("Dynamic signal dict must provide a 'command'.")
        else:
            signal_spec = self._find_signal(profile, signal)
            command = signal_spec["command"]
            signal_name = signal

        normalized = self.normalize_command(command)
        t0 = time.perf_counter()
        completed = self.runner.run(normalized, repo_path)
        duration = max(0.0, time.perf_counter() - t0)

        status, outcome_kind = self._classify_detailed(
            completed.returncode,
            completed.stdout,
            completed.stderr,
            profile,
        )

        return SignalResult(
            status=status,
            commit_hash=commit_hash,
            signal_name=signal_name,
            command=normalized,
            exit_code=completed.returncode,
            stdout=completed.stdout[-5000:],
            stderr=completed.stderr[-5000:],
            duration_seconds=duration,
            metadata={"outcome_kind": outcome_kind},
        )

    def _find_signal(self, profile: Dict[str, Any], signal_name: str) -> Dict[str, Any]:
        for signal in profile.get("signals", []):
            if signal["name"] == signal_name:
                return signal
        raise ValueError(f"Signal not found in profile: {signal_name}")

    def _classify_detailed(
        self,
        exit_code: Optional[int],
        stdout: str,
        stderr: str,
        profile: Dict[str, Any],
    ) -> Tuple[SignalStatus, str]:
        combined = f"{stdout}\n{stderr}"
        combined_lower = combined.lower()
        classification = profile.get("classification", {})

        # Built-in adapter patterns (e.g. Rails knows about Bundler::*) are
        # *unioned* with the profile's list. Profile patterns take precedence
        # in error reporting because they are more specific to the project,
        # but matching is the same -- substring case-insensitive.
        profile_patterns = list(classification.get("inconclusive_patterns", []) or [])
        builtin_patterns = list(self.builtin_inconclusive_patterns() or [])
        seen = set()
        merged_patterns: List[str] = []
        for pattern in (*profile_patterns, *builtin_patterns):
            if not isinstance(pattern, str) or not pattern:
                continue
            key = pattern.lower()
            if key in seen:
                continue
            seen.add(key)
            merged_patterns.append(pattern)
        for pattern in merged_patterns:
            if pattern.lower() in combined_lower:
                return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_PATTERN"

        if exit_code in classification.get("good_exit_codes", [0]):
            return SignalStatus.PASS, "PASS_CLEAN_EXIT"

        if exit_code in classification.get("bad_exit_codes", [1]):
            return SignalStatus.FAIL, "FAIL_EXPECTED_EXIT"

        if exit_code is None:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_UNKNOWN_EXIT_CODE"

        if exit_code == 124:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_TIMEOUT"

        if exit_code in {130, 131, 132, 137, 141, 142, 143}:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_SIGNAL_OR_RESOURCE"

        if exit_code == 139:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_SEGMENTATION_FAULT"

        if exit_code in {132, 134, 136}:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_DIAGNOSTIC_ABORT"

        if exit_code >= 126 or exit_code < 0:
            return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_NON_STANDARD_EXIT"

        return SignalStatus.INCONCLUSIVE, "INCONCLUSIVE_AMBIGUOUS_EXIT"
