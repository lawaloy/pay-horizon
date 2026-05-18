"""Persistent in-run cache for ``adapter.evaluate(...)`` results.

Without this, every ``payhorizon scan`` re-pays the full Rails cold boot
+ test execution for *every* historical commit it has already evaluated --
even when the inputs (commit SHA, signal command, env, runtime config)
are byte-identical to a previous run. With this module, a re-run after a
partial failure (or simply tightening the search window) takes seconds
instead of hours.

Design (mirrors the comparison project's ``EvaluationCache``):

  - **Key** = ``sha256`` of a stable JSON of:
      ``repo_path``, ``commit_hash``, ``signal_name``, ``signal_command``,
      runtime descriptor (type/container/workspace_path), ``env`` overrides,
      and the ``fix_test_paths`` overlay used at evaluation time.
    Anything that could change the test outcome is in the key. Anything that
    only affects *how* we display the result (line numbers, telemetry caps)
    is excluded so re-runs hit the cache.

  - **Value** = a ``dict`` snapshot of the ``SignalResult`` (via
    ``to_dict()``), augmented with a ``cache_meta`` block recording the
    UTC timestamp of original evaluation and the cache version. Stored
    JSON-only so it survives Python interpreter changes.

  - **Storage** = a single JSON file at the configured path; loaded
    lazily, written atomically (``tmp`` + ``replace``) every time we
    insert. For long scans this means we never lose more than the
    in-flight probe if the process crashes.

  - **Sharing** = the cache is keyed *strictly* by inputs, so multiple
    profiles scanning the same repo from the same commit set get cache
    hits on each other's work. This is intentional and safe -- the key
    includes everything that could change the answer.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ..base.models import SignalResult, SignalStatus


CACHE_FORMAT_VERSION = 1


def _stable_json(value: Any) -> str:
    """Deterministic JSON: sorted keys, no whitespace, no NaN/Inf surprises."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _runtime_fingerprint(profile: Dict[str, Any]) -> Dict[str, Any]:
    """Subset of profile.runtime that affects probe outcomes.

    Things included: runtime type, container name, workspace_path, command
    timeout (changes whether timeouts trigger), MALLOC_ARENA_MAX-style
    env tweaks (via ``env`` block).

    Things deliberately excluded: ``framework`` (cosmetic for compose
    template selection), ``prewarm_rails`` (cosmetic for telemetry),
    ``auto_generate_secrets`` (the *secrets* are already in env).
    """
    runtime = dict(profile.get("runtime") or {})
    fp: Dict[str, Any] = {}
    for key in ("type", "container", "workspace_path", "command_timeout_seconds"):
        if key in runtime:
            fp[key] = runtime[key]
    mr = runtime.get("multi_ruby")
    if isinstance(mr, dict) and mr.get("enabled"):
        kv = mr.get("known_versions")
        if isinstance(kv, list):
            vers = sorted({str(x).strip() for x in kv if isinstance(x, (str, int, float)) and str(x).strip()})
            if vers:
                fp["multi_ruby"] = vers
            else:
                fp["multi_ruby_enabled"] = True
        else:
            fp["multi_ruby_enabled"] = True
    return fp


def _classification_fingerprint(
    profile: Dict[str, Any],
    *,
    adapter_builtin_patterns: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Subset of profile.classification that affects PASS/FAIL/INCONCLUSIVE.

    The pattern *list* matters because a probe that the new run would
    classify as INCONCLUSIVE (matching a freshly added pattern) must NOT
    be served from a cached row that classified the same output as FAIL.

    We fingerprint the **merged** pattern set (profile + adapter built-ins)
    rather than the profile alone, because a new Rails-adapter built-in
    (e.g. a new Bundler error) changes classification identically to a
    new profile pattern. If we only fingerprinted the profile, cached rows
    from before the adapter update would get served stale -- exactly the
    failure mode that produced the Bundler::RubyVersionMismatch -> FAIL
    classification on depth-500 probes in older JSONL outputs.
    """
    cls = dict(profile.get("classification") or {})
    profile_patterns = [str(p) for p in (cls.get("inconclusive_patterns") or []) if p]
    builtin_patterns = [str(p) for p in (adapter_builtin_patterns or []) if p]
    # De-duplicate case-insensitively to match the classifier's matching
    # semantics, but keep the original casing of the first occurrence so the
    # fingerprint remains deterministic across input order changes.
    seen: set = set()
    merged: list = []
    for p in (*profile_patterns, *builtin_patterns):
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        merged.append(p)
    return {
        "good_exit_codes": sorted(cls.get("good_exit_codes", [0]) or []),
        "bad_exit_codes": sorted(cls.get("bad_exit_codes", [1]) or []),
        # Sorted so ordering doesn't change the key; sorting ignores case so
        # "Bundler::RubyVersionMismatch" and "bundler::rubyversionmismatch"
        # collide.
        "inconclusive_patterns": sorted(merged, key=str.lower),
    }


def make_cache_key(
    *,
    repo_path: str,
    commit_hash: str,
    signal_name: str,
    signal_command: str,
    profile: Dict[str, Any],
    fix_test_paths: Optional[Iterable[str]] = None,
    adapter_builtin_patterns: Optional[Iterable[str]] = None,
    signal_kind: Optional[str] = None,
    signal_extra: Optional[Dict[str, Any]] = None,
) -> str:
    """SHA256 hex of the inputs that fully determine a probe outcome.

    Surfaced as the public key so callers can debug / log lookups. Two
    calls with the same key are guaranteed to return the same result;
    different keys are *not* guaranteed to produce different results
    (collisions are theoretically possible but practically irrelevant
    at SHA256 width).

    ``adapter_builtin_patterns`` carries the adapter-contributed inconclusive
    patterns (e.g. RailsAdapter's Bundler / Postgres defaults). Folding them
    into the key ensures that a cache hit was classified under the exact same
    pattern set the current run would use -- no serving stale ``FAIL`` rows
    after the adapter learns new environment markers.

    ``signal_kind`` and ``signal_extra`` distinguish heuristic
    ``generated_source_check`` signals from test-based ones. Without
    them, two signals with the same name+command but different *kind*
    (e.g. a heuristic-derived signal and a test signal that happen to
    share a string) would collide -- and worse, an old cache entry
    written before the heuristic dispatcher existed (when the heuristic
    signal was wrongly routed through ``adapter.evaluate`` and got
    classified ``INCONCLUSIVE_AMBIGUOUS_EXIT``) would be served as a
    "valid" result for the now-correctly-dispatched heuristic. Folding
    the signal's *semantic shape* (kind + source_checks) into the key
    quarantines the broken entries and lets a re-run produce honest
    answers without manually nuking ``cache/eval.json``.
    """
    payload = {
        "v": CACHE_FORMAT_VERSION,
        "repo_path": str(repo_path),
        "commit_hash": commit_hash,
        "signal_name": signal_name,
        "signal_command": signal_command,
        "signal_kind": signal_kind or "command",
        "signal_extra": signal_extra or {},
        "runtime": _runtime_fingerprint(profile),
        "env": dict(profile.get("env") or {}),
        "classification": _classification_fingerprint(
            profile, adapter_builtin_patterns=adapter_builtin_patterns,
        ),
        "fix_test_paths": sorted(list(fix_test_paths or [])),
    }
    blob = _stable_json(payload).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class EvaluationCache:
    """JSON-backed memo of past ``SignalResult`` snapshots.

    Thread-safe (reads + writes guarded by a single mutex). On large scans
    the bottleneck is always the underlying probe (~30s+) so a single
    write lock per insert is fine.

    Cache files are append-safe across runs but NOT across changes to
    ``CACHE_FORMAT_VERSION``: bump the version when the key derivation
    changes incompatibly, and old files will be ignored (treated as
    misses) rather than crash.
    """

    def __init__(self, path: Optional[Path] = None, *, autosave: bool = True):
        self._path: Optional[Path] = Path(path).expanduser() if path else None
        self._autosave = autosave
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._stats = {"hits": 0, "misses": 0, "stores": 0}
        self._lock = threading.RLock()
        if self._path is not None:
            self._load()

    @property
    def path(self) -> Optional[Path]:
        return self._path

    @property
    def stats(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def _load(self) -> None:
        if not self._path or not self._path.is_file():
            return
        try:
            raw = self._path.read_text(encoding="utf-8")
            payload = json.loads(raw) if raw.strip() else {}
        except (OSError, json.JSONDecodeError):
            # Corrupt cache => start fresh; don't fail the scan over it.
            self._entries = {}
            return
        if not isinstance(payload, dict):
            self._entries = {}
            return
        if payload.get("format_version") != CACHE_FORMAT_VERSION:
            self._entries = {}
            return
        entries = payload.get("entries") or {}
        if not isinstance(entries, dict):
            entries = {}
        clean: Dict[str, Dict[str, Any]] = {}
        for k, v in entries.items():
            if isinstance(k, str) and isinstance(v, dict):
                clean[k] = v
        self._entries = clean

    def _save_locked(self) -> None:
        """Caller MUST hold self._lock."""
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": CACHE_FORMAT_VERSION,
            "entries": self._entries,
        }
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        try:
            tmp.write_text(_stable_json(payload), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            # Best-effort; in-memory cache is still valid for this run.
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def get(self, key: str) -> Optional[SignalResult]:
        """Return the cached SignalResult or None on miss."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._stats["misses"] += 1
                return None
            try:
                snapshot = entry["signal_result"]
                result = SignalResult(
                    status=SignalStatus(snapshot["status"]),
                    commit_hash=snapshot["commit_hash"],
                    signal_name=snapshot["signal_name"],
                    command=snapshot["command"],
                    exit_code=snapshot["exit_code"],
                    stdout=snapshot.get("stdout", "") or "",
                    stderr=snapshot.get("stderr", "") or "",
                    duration_seconds=float(snapshot.get("duration_seconds", 0.0) or 0.0),
                    metadata=dict(snapshot.get("metadata") or {}),
                )
            except (KeyError, ValueError, TypeError):
                # Corrupt entry => treat as miss; drop it so we don't keep tripping.
                self._entries.pop(key, None)
                self._stats["misses"] += 1
                return None
            # Stamp cache_hit so callers (and JSONL evidence) can tell which
            # probes were re-used. Distinct from the probe's own metadata
            # (e.g. step_seconds) which we preserve verbatim.
            result.metadata = dict(result.metadata or {})
            result.metadata["cache_hit"] = True
            result.metadata["cache_key"] = key
            self._stats["hits"] += 1
            return result

    def put(self, key: str, result: SignalResult) -> None:
        """Insert/overwrite a result and (if configured) persist."""
        snapshot = result.to_dict()
        # Strip giant binary-ish fields so the cache stays small. We keep
        # tail snippets so debug forensics still works on a cache hit.
        snapshot["stdout"] = (snapshot.get("stdout") or "")[-4096:]
        snapshot["stderr"] = (snapshot.get("stderr") or "")[-4096:]
        with self._lock:
            self._entries[key] = {
                "signal_result": snapshot,
                "stored_at_utc": datetime.now(timezone.utc).isoformat(),
                "format_version": CACHE_FORMAT_VERSION,
            }
            self._stats["stores"] += 1
            if self._autosave:
                self._save_locked()

    def flush(self) -> None:
        """Force write to disk (no-op for in-memory caches)."""
        with self._lock:
            self._save_locked()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)
