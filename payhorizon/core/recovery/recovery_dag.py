"""Ordered recovery DAG for profile ``recovery.steps`` (see CommandAdapter.recovery_prepare)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol


class CompletedLike(Protocol):
    returncode: int


GateCmdFn = Callable[[str], CompletedLike]


def _fingerprint_files(repo_path: Path, files: List[str], step_signature: str) -> Optional[str]:
    """Hash ``files`` (under ``repo_path``) plus the step's run-command signature.

    Returns ``None`` if no fingerprint can be computed (no files configured,
    repo_path missing, or every listed file is missing). The signature is
    included so a later edit to the step's run commands still invalidates
    the cache even when lockfiles are identical.
    """
    if not files:
        return None
    h = hashlib.sha256()
    h.update(step_signature.encode("utf-8"))
    h.update(b"\x00")
    any_file_present = False
    for rel in sorted(files):
        if not isinstance(rel, str) or not rel.strip():
            continue
        p = (repo_path / rel.strip()) if isinstance(repo_path, Path) else None
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        if p is not None and p.exists() and p.is_file():
            try:
                h.update(p.read_bytes())
                any_file_present = True
            except OSError:
                # If we can't read the file, treat as a cache miss --
                # better to over-recover than serve a stale skip.
                return None
        h.update(b"\x00")
    return h.hexdigest() if any_file_present else None


def _coerce_run_list(run_field: Any) -> List[str]:
    if isinstance(run_field, str) and run_field.strip():
        return [run_field.strip()]
    if isinstance(run_field, list):
        out: List[str] = []
        for c in run_field:
            if isinstance(c, str) and c.strip():
                out.append(c.strip())
        return out
    return []


def _extract_gate_command(spec: Any) -> Optional[str]:
    if spec is None:
        return None
    if isinstance(spec, str):
        s = spec.strip()
        return s or None
    if isinstance(spec, dict):
        c = spec.get("command")
        if isinstance(c, str) and c.strip():
            return c.strip()
    return None


def _coerce_retries(raw: Any) -> int:
    if raw is None:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _coerce_on_fail(raw: Any) -> str:
    if raw is None:
        return "continue"
    s = str(raw).strip().lower()
    if s in ("stop", "abort", "halt"):
        return "stop"
    return "continue"


def run_recovery_steps(
    steps: List[Dict[str, Any]],
    *,
    run_normalized: Callable[[str], CompletedLike],
    freeze_bundle_install: Callable[[str], str],
    repo_path: Optional[Path] = None,
    fingerprint_cache: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Execute recovery steps in order; return telemetry rows (plain dicts).

    Each step schema (YAML-loaded dict):

      - ``name``: optional stable id for telemetry.
      - ``run``: str or non-empty list of str — commands (required unless the step
        is wholly skipped via ``only_if`` / ``skip_if``).
      - ``only_if``: str or ``{command: str}`` — run body only when this exits 0.
      - ``skip_if``: str or ``{command: str}`` — skip ``run`` when this exits 0
        (cheap preflight: pass means skip repair).
      - ``fingerprint_files``: list of repo-relative paths — when their byte
        contents (plus this step's run signature) match the last successful
        execution of this step, BOTH the gate (``skip_if``) and the body
        are skipped. Designed for ``Gemfile.lock`` / ``yarn.lock``: probes
        on adjacent commits typically share lockfiles, so we don't pay
        ``bundle check`` (3-10s) or ``yarn install --immutable`` (10-30s)
        per probe. The fingerprint is per ``(repo_path, step_name)`` so
        worktrees can't cross-pollute. Requires ``name``, ``repo_path``,
        and ``fingerprint_cache`` to be supplied.
      - ``retries``: int — extra attempts when any command in ``run`` fails.
      - ``on_fail``: ``continue`` (default) or ``stop`` — stop executing later steps.

    ``freeze_bundle_install`` adjusts ``bundle install`` lines before they are run.
    Commands are normalized by the caller after freezing (e.g. ``ruby -S`` on Windows).

    ``repo_path`` and ``fingerprint_cache`` are optional. When omitted the
    fingerprint optimization is disabled (preserves legacy behaviour for
    callers that haven't opted in).
    """
    out: List[Dict[str, Any]] = []

    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            out.append(
                {
                    "index": idx,
                    "name": "",
                    "skipped": True,
                    "skip_reason": "invalid_step_not_a_mapping",
                    "attempts": 0,
                    "exit_codes": [],
                    "commands_executed": [],
                    "stopped_chain": False,
                }
            )
            continue

        name = raw.get("name")
        nm = name.strip() if isinstance(name, str) else ""
        cmds = _coerce_run_list(raw.get("run"))
        retries = _coerce_retries(raw.get("retries"))
        on_fail = _coerce_on_fail(raw.get("on_fail"))

        oc = _extract_gate_command(raw.get("only_if"))
        sc = _extract_gate_command(raw.get("skip_if"))
        fp_files_raw = raw.get("fingerprint_files") or []
        fp_files = [f for f in fp_files_raw if isinstance(f, str) and f.strip()]

        telemetry: Dict[str, Any] = {
            "index": idx,
            "name": nm,
            "skipped": False,
            "skip_reason": None,
            "attempts": 0,
            "exit_codes": [],
            "commands_executed": [],
            "stopped_chain": False,
        }

        stopped_chain = False

        # Pre-gate: lockfile fingerprint check. When the fingerprint matches
        # the last-known-good for this step, skip everything (including the
        # ``skip_if`` gate). The whole point is to avoid the 10-30s cost
        # of running `bundle check` / `yarn install --immutable` between
        # probes on adjacent commits when lockfiles are byte-identical.
        # Requires a stable step ``name`` so cache keys are reproducible.
        fingerprint_active = (
            fp_files
            and nm
            and fingerprint_cache is not None
            and isinstance(repo_path, Path)
        )
        current_fp: Optional[str] = None
        if fingerprint_active:
            step_signature = repr(cmds) + "|" + (sc or "") + "|" + (oc or "")
            current_fp = _fingerprint_files(repo_path, fp_files, step_signature)
            if current_fp is not None and fingerprint_cache.get(nm) == current_fp:
                telemetry["skipped"] = True
                telemetry["skip_reason"] = "fingerprint_match"
                telemetry["fingerprint"] = current_fp[:16]
                out.append(telemetry)
                continue

        if oc is not None:
            g = run_normalized(freeze_bundle_install(oc))
            telemetry["exit_codes"].append(g.returncode)
            telemetry["commands_executed"].append(oc)
            if g.returncode != 0:
                telemetry["skipped"] = True
                telemetry["skip_reason"] = "only_if_unsatisfied"
                out.append(telemetry)
                continue

        if sc is not None:
            g = run_normalized(freeze_bundle_install(sc))
            telemetry["exit_codes"].append(g.returncode)
            telemetry["commands_executed"].append(sc)
            if g.returncode == 0:
                telemetry["skipped"] = True
                telemetry["skip_reason"] = "skip_if_satisfied"
                # Treat the skip_if pass as a successful probe of the
                # current state and remember the fingerprint so the next
                # probe with identical lockfiles can skip even this gate.
                if fingerprint_active and current_fp is not None:
                    fingerprint_cache[nm] = current_fp
                    telemetry["fingerprint"] = current_fp[:16]
                out.append(telemetry)
                continue

        if not cmds:
            telemetry["skipped"] = True
            telemetry["skip_reason"] = "no_run_commands"
            out.append(telemetry)
            continue

        attempt_limit = retries + 1
        succeeded = False
        for attempt in range(attempt_limit):
            telemetry["attempts"] = attempt + 1
            inner_fail = False
            for cmd in cmds:
                to_run = freeze_bundle_install(cmd)
                completed = run_normalized(to_run)
                telemetry["commands_executed"].append(to_run)
                telemetry["exit_codes"].append(completed.returncode)
                if completed.returncode != 0:
                    inner_fail = True
                    break
            if not inner_fail:
                succeeded = True
                break

        if not succeeded and on_fail == "stop":
            telemetry["stopped_chain"] = True
            stopped_chain = True

        # Body completed (with or without succeed). Only refresh the
        # fingerprint when the step actually succeeded -- caching a
        # post-failure state would let a subsequent probe skip the
        # repair on broken deps.
        if succeeded and fingerprint_active:
            fresh = _fingerprint_files(
                repo_path, fp_files, repr(cmds) + "|" + (sc or "") + "|" + (oc or "")
            )
            if fresh is not None:
                fingerprint_cache[nm] = fresh
                telemetry["fingerprint"] = fresh[:16]

        out.append(telemetry)
        if stopped_chain:
            break

    return out
