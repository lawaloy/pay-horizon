

import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from payhorizon.adapters.base import ProjectAdapter

from .evaluation_cache import EvaluationCache, make_cache_key
from ..vcs.git_repository import GitRepository
from ..vcs.isolated_workspace import IsolatedWorkspace, IsolatedWorkspaceError
from ..base.models import CandidateFix, RegressionResult, SignalResult, SignalStatus
from ..base.path_glob import glob_match
from .reference_hints import ParsedHints, parse_reference_hints
from ..base.trial_utils import trials_pass


class _BudgetExceeded(Exception):
    """Internal: phase-3 probe budget reached before a boundary was found.

    Raised by the ``probe()`` closure inside ``_phase3_walk`` when a FRESH
    evaluation would push the unique-probe count past
    ``search.max_boundary_evaluations``. Caught by ``_phase3_walk`` and
    surfaced as ``phase3_terminator: probe_budget_exhausted``, which
    ``localize_regression`` maps to ``EXCEEDED_SEARCH_DEPTH``.

    Natural exhaustion of the ancestor chain with no PASS found (terminator
    ``no_pass_in_window``) does **not** raise this exception.
    """


class RegressionSearch:
    def __init__(
        self,
        repo: GitRepository,
        adapter: ProjectAdapter,
        profile: dict,
        *,
        evaluation_cache: Optional[EvaluationCache] = None,
    ):
        self.repo = repo
        self.adapter = adapter
        self.profile = profile
        self._eval_cache = evaluation_cache

    @staticmethod
    def _signal_name(signal: Any) -> str:
        if isinstance(signal, str):
            return signal
        return signal.get("name") or str(signal)

    @staticmethod
    def _extract_test_paths(signal: Any) -> List[str]:
        """Pull test file paths off the signal dict, if present.

        The CLI's dynamic-test-selector path attaches `test_file` to the
        signal; static signals (profile-declared) typically don't, and the
        cherry-pick step is then correctly skipped.
        """
        if not isinstance(signal, dict):
            return []
        single = signal.get("test_file")
        if isinstance(single, str) and single:
            return [single]
        multi = signal.get("test_files")
        if isinstance(multi, list):
            return [p for p in multi if isinstance(p, str) and p]
        return []

    @staticmethod
    def _search_extra_literals(profile: dict) -> List[str]:
        sc = profile.get("search") or {}
        raw = sc.get("extra_paths_from_fix") or []
        if isinstance(raw, str) and raw.strip():
            return [raw.strip()]
        if isinstance(raw, list):
            return [s.strip() for s in raw if isinstance(s, str) and s.strip()]
        return []

    @staticmethod
    def _search_extra_globs(profile: dict) -> List[str]:
        sc = profile.get("search") or {}
        raw = sc.get("extra_path_globs_from_fix") or []
        if isinstance(raw, str) and raw.strip():
            return [raw.strip()]
        if isinstance(raw, list):
            return [s.strip() for s in raw if isinstance(s, str) and s.strip()]
        return []

    def _overlay_paths_for_localization(self, signal: Any, fixing_commit: str) -> List[str]:
        """Test paths from the signal plus optional ``search.*`` overlays from the fix."""
        merged: List[str] = []
        merged.extend(self._extract_test_paths(signal))
        merged.extend(self._search_extra_literals(self.profile))
        for pattern in self._search_extra_globs(self.profile):
            for fpath in self.repo.list_files_at(fixing_commit):
                if glob_match(fpath, pattern):
                    merged.append(fpath)
        return list(dict.fromkeys(merged))

    @staticmethod
    def _use_bisect(profile: dict) -> bool:
        return profile.get("search", {}).get("use_bisect", True)

    @staticmethod
    def _bisect_confirm_with_linear(profile: dict) -> bool:
        """Re-run linear phase on the capped chain using the probe cache."""
        return profile.get("search", {}).get("bisect_confirm_with_linear", False)

    @staticmethod
    def _replay_validate_enabled(profile: dict) -> bool:
        return profile.get("search", {}).get("replay_validate", False)

    @staticmethod
    def _certify_phase3_linear(profile: dict) -> bool:
        """When true, phase 3 only walks linearly along the capped chain."""
        return bool(profile.get("search", {}).get("certify_phase3_linear", False))

    @staticmethod
    def _effective_use_bisect(profile: dict) -> bool:
        """Bisection disabled when certification requires full linear traversal."""
        if RegressionSearch._certify_phase3_linear(profile):
            return False
        return profile.get("search", {}).get("use_bisect", True)

    @staticmethod
    def _sandwich_trials(profile: dict) -> int:
        return max(1, int(profile.get("search", {}).get("sandwich_trials", 1)))

    @staticmethod
    def _sandwich_policy(profile: dict) -> str:
        return profile.get("search", {}).get("sandwich_trial_policy", "all_pass")

    @staticmethod
    def _replay_trials_count(profile: dict) -> int:
        return max(1, int(profile.get("search", {}).get("replay_trials", 1)))

    @staticmethod
    def _replay_policy(profile: dict) -> str:
        return profile.get("search", {}).get("replay_trial_policy", "all_pass")

    @staticmethod
    def _record_lineage(profile: dict) -> bool:
        return bool(profile.get("search", {}).get("record_lineage", False))

    @staticmethod
    def _max_boundary_evaluations(profile: dict) -> Optional[int]:
        """Cap on FRESH phase-3 probes; ``None`` means unlimited.

        Distinct from ``max_back_steps``: that bounds the chain length we are
        willing to consider; this bounds how many of those commits we will
        actually pay to evaluate. Useful when probes are expensive (Rails
        cold boot) and a wide chain would otherwise translate to wall time
        no human is willing to wait for. Cached re-queries don't count -- only
        new ``adapter.evaluate`` calls.

        Returns ``None`` when unset, missing, or non-positive (treated as
        "no cap"). Negative values are clamped to None to avoid degenerate
        loops where every probe immediately raises BudgetExceeded.
        """
        raw = (profile.get("search") or {}).get("max_boundary_evaluations")
        if raw is None:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @staticmethod
    def _summarize_trial_signals(rows):
        summarised = []
        for r in rows:
            d = {"status": r.status.value, "exit_code": r.exit_code, "duration_seconds": r.duration_seconds}
            md = getattr(r, "metadata", {}) or {}
            if md.get("outcome_kind"):
                d["outcome_kind"] = md["outcome_kind"]
            if md.get("step_seconds"):
                d["step_seconds"] = md["step_seconds"]
            summarised.append(d)
        return summarised

    # Cap stdout/stderr captured per phase-3 step. Test runners (RSpec, Vitest,
    # ...) can dump megabytes of progress output. Capping at the tail keeps the
    # JSONL audit-friendly while still preserving the failure summary, which
    # always lives at the END of a test run.
    _STEP_STREAM_TAIL_BYTES: int = 4096

    @staticmethod
    def _stream_tail(value: Optional[str]) -> str:
        """Return the last ``_STEP_STREAM_TAIL_BYTES`` characters of ``value``.

        Empty / None becomes empty string. We use character count (not bytes)
        because JSONL is text and Python strings are unicode -- byte capping
        would risk slicing a multibyte char in half.
        """
        if not value:
            return ""
        s = value.replace("\r\n", "\n")
        cap = RegressionSearch._STEP_STREAM_TAIL_BYTES
        if len(s) <= cap:
            return s
        return "..." + s[-cap:]

    @staticmethod
    def _truncate_signal_dict(result: SignalResult) -> Dict[str, Any]:
        """SignalResult.to_dict() with stdout/stderr capped to the tail.

        SKIPPED_* paths previously embedded full ``to_dict()`` (unbounded)
        because each row only carried two of these. EXCEEDED / REGRESSION_FOUND
        paths now embed them too, so we cap to keep the JSONL row size sane
        even when RSpec dumps a megabyte of progress output.
        """
        d = result.to_dict()
        d["stdout"] = RegressionSearch._stream_tail(d.get("stdout"))
        d["stderr"] = RegressionSearch._stream_tail(d.get("stderr"))
        return d

    @staticmethod
    def _phase3_step_payload(index_1_based: int, commit: str, result: SignalResult) -> Dict[str, Any]:
        """Compact row for JSONL: one phase-3 probe (eval order, not nec. ancestry order)."""
        row: Dict[str, Any] = {
            "index": index_1_based,
            "commit": commit,
            "commit_short": commit[:12],
            "status": result.status.value,
            "exit_code": result.exit_code,
            "duration_seconds": round(float(result.duration_seconds or 0.0), 4),
            # Stream tails so we can audit *why* a phase-3 probe FAILed.
            # Without these the JSONL says "exit=1 status=FAIL" with no way to
            # tell a real test failure from an INCONCLUSIVE that slipped past
            # classification.inconclusive_patterns (missing constant, schema
            # drift, Bundler error, etc).
            "stdout": RegressionSearch._stream_tail(result.stdout),
            "stderr": RegressionSearch._stream_tail(result.stderr),
        }
        md = getattr(result, "metadata", None) or {}
        if md.get("outcome_kind"):
            row["outcome_kind"] = md["outcome_kind"]
        # Sub-step timings stamped by `_evaluate_at_commit` (Payhorizon
        # optimization #3b). Lets us see, per probe: how much went to git
        # checkout, how much to dependency recovery, how much to actually
        # running the spec. Bootsnap warm should keep `signal` < 60s.
        if md.get("step_seconds"):
            row["step_seconds"] = md["step_seconds"]
        return row

    def _evaluate_signal_at_fix(
        self,
        *,
        fixing_commit: str,
        signal: Any,
    ) -> SignalResult:
        """Evaluate ``signal`` at the fix commit, dispatching by signal kind.

        Used by sandwich validation (phase 1) and the replay validator.
        Heuristic ``generated_source_check`` signals short-circuit straight
        to the git-blob path -- no checkout, no recovery, no adapter call.
        Test signals do the legacy checkout + recovery + adapter.evaluate
        path with ``step_seconds`` recorded.

        Why this exists: every call site that evaluates the fix commit used
        to inline ``self.adapter.evaluate(...)``, which silently bypassed
        the heuristic dispatch in ``_evaluate_at_commit``. The result was
        every frontend candidate landing in ``SKIPPED_TEST_FAILED_AT_FIX``
        because rspec returned FAIL on app/javascript/*.tsx files (rspec
        doesn't load TS) -- even though the heuristic would have correctly
        returned PASS at the fix. This helper is the single dispatch point
        for "evaluate at fix" so the adapter is never invoked for a
        heuristic signal.
        """
        if RegressionSearch._is_generated_source_check_signal(signal):
            return self._evaluate_generated_source_check(
                evaluated_commit=fixing_commit,
                signal=signal,
            )
        t_co = time.perf_counter()
        self.repo.checkout(fixing_commit, force=True)
        checkout_s = round(time.perf_counter() - t_co, 4)

        t_rec = time.perf_counter()
        self.adapter.recovery_prepare(self.repo.repo_path, self.profile)
        recovery_s = round(time.perf_counter() - t_rec, 4)

        t_sig = time.perf_counter()
        r = self.adapter.evaluate(self.repo.repo_path, fixing_commit, signal, self.profile)
        signal_s = round(time.perf_counter() - t_sig, 4)

        if r.metadata is None:
            r.metadata = {}
        r.metadata["step_seconds"] = {
            "checkout": checkout_s,
            "recovery": recovery_s,
            "signal": signal_s,
        }
        return r

    def _replay_validate_boundary(
        self,
        *,
        fixing_commit: str,
        parent_commit: Optional[str],
        inducing_commit: str,
        working_commit: str,
        fix_test_paths: List[str],
        signal: Any,
    ) -> Tuple[bool, Dict[str, Any]]:
        """Validate fix/parent/inducing/working with optional replay trials."""

        replay_n = self._replay_trials_count(self.profile)
        replay_pol = self._replay_policy(self.profile)
        checks: Dict[str, Any] = {}

        ok = True

        def replay_fix_run() -> SignalResult:
            return self._evaluate_signal_at_fix(
                fixing_commit=fixing_commit,
                signal=signal,
            )

        fix_runs: List[SignalResult] = []
        for _ in range(replay_n):
            fix_runs.append(replay_fix_run())
        fix_ok = trials_pass(SignalStatus.PASS, fix_runs, replay_pol)
        ok &= fix_ok
        checks["fix"] = {
            "expected": SignalStatus.PASS.value,
            "trial_policy": replay_pol,
            "trials_run": replay_n,
            "passed": fix_ok,
            "trials": RegressionSearch._summarize_trial_signals(fix_runs),
        }

        if parent_commit:
            par_runs: List[SignalResult] = []
            for _ in range(replay_n):
                par_runs.append(
                    self._evaluate_at_commit(
                        evaluated_commit=parent_commit,
                        fixing_commit=fixing_commit,
                        fix_test_paths=fix_test_paths,
                        signal=signal,
                    )
                )
            par_ok = trials_pass(SignalStatus.FAIL, par_runs, replay_pol)
            ok &= par_ok
            checks["parent"] = {
                "expected": SignalStatus.FAIL.value,
                "trial_policy": replay_pol,
                "trials_run": replay_n,
                "passed": par_ok,
                "trials": RegressionSearch._summarize_trial_signals(par_runs),
            }

        ind_runs: List[SignalResult] = []
        for _ in range(replay_n):
            ind_runs.append(
                self._evaluate_at_commit(
                    evaluated_commit=inducing_commit,
                    fixing_commit=fixing_commit,
                    fix_test_paths=fix_test_paths,
                    signal=signal,
                )
            )
        ind_ok = trials_pass(SignalStatus.FAIL, ind_runs, replay_pol)
        ok &= ind_ok
        checks["inducing"] = {
            "expected": SignalStatus.FAIL.value,
            "trial_policy": replay_pol,
            "trials_run": replay_n,
            "passed": ind_ok,
            "trials": RegressionSearch._summarize_trial_signals(ind_runs),
        }

        wrk_runs: List[SignalResult] = []
        for _ in range(replay_n):
            wrk_runs.append(
                self._evaluate_at_commit(
                    evaluated_commit=working_commit,
                    fixing_commit=fixing_commit,
                    fix_test_paths=fix_test_paths,
                    signal=signal,
                )
            )
        wrk_ok = trials_pass(SignalStatus.PASS, wrk_runs, replay_pol)
        ok &= wrk_ok
        checks["working"] = {
            "expected": SignalStatus.PASS.value,
            "trial_policy": replay_pol,
            "trials_run": replay_n,
            "passed": wrk_ok,
            "trials": RegressionSearch._summarize_trial_signals(wrk_runs),
        }

        return ok, {"replay_ok": ok, "replay_checks": checks}

    def _try_reference_hint(
        self,
        *,
        parsed: ParsedHints,
        fixing_commit: str,
        fix_test_paths: List[str],
        signal: Any,
        min_confidence: float,
        attempts_out: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Tuple[str, str, Dict[str, Any]]]:
        """Probe the SHAs the commit message names directly.

        For each candidate suspect SHA (highest confidence first):

          1. Resolve to full SHA via ``git rev-parse``. Skip on failure
             (commit message references a SHA we don't have locally).
          2. Verify the suspect's parent PASSes (no regression yet).
          3. Verify the suspect itself FAILs (regression introduced).
          4. If both hold: return (inducing=suspect, working=suspect_parent).
             That's the exact boundary, no bisect needed.

        Returns ``None`` when no hint produces a confirmed boundary, in
        which case the caller falls back to the standard phase 3 walk.

        Telemetry: every attempt is recorded in the returned dict's
        ``attempts`` list so JSONL audits can see which hints we tried,
        which resolved, and what the probe outcomes were. Attempts are
        ALSO appended to ``attempts_out`` (when provided) so failed-
        short-circuit attempts can still be surfaced to the caller.
        """
        attempts: List[Dict[str, Any]] = attempts_out if attempts_out is not None else []
        for sha in parsed.ranked_shas:
            # Look up the matching hint to honour confidence threshold.
            matching = [h for h in parsed.hints if h.sha == sha]
            best_conf = max((h.confidence for h in matching), default=0.0)
            if best_conf < min_confidence:
                attempts.append({
                    "sha": sha,
                    "skipped": True,
                    "reason": "below_confidence_threshold",
                    "confidence": best_conf,
                    "min_confidence": min_confidence,
                })
                continue

            full_sha = self._resolve_sha(sha)
            if not full_sha:
                attempts.append({"sha": sha, "skipped": True, "reason": "unresolvable"})
                continue

            suspect_parent = self.repo.get_parent(full_sha)
            if not suspect_parent:
                attempts.append({"sha": sha, "resolved_sha": full_sha, "skipped": True,
                                 "reason": "no_parent"})
                continue

            suspect_result = self._evaluate_at_commit(
                evaluated_commit=full_sha,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
            )
            attempt: Dict[str, Any] = {
                "sha": sha,
                "resolved_sha": full_sha,
                "suspect_status": suspect_result.status.value,
                "confidence": best_conf,
            }
            if suspect_result.status != SignalStatus.FAIL:
                attempt["skipped"] = True
                attempt["reason"] = "suspect_did_not_fail"
                attempts.append(attempt)
                continue

            parent_result = self._evaluate_at_commit(
                evaluated_commit=suspect_parent,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
            )
            attempt["suspect_parent"] = suspect_parent
            attempt["suspect_parent_status"] = parent_result.status.value

            if parent_result.status != SignalStatus.PASS:
                attempt["skipped"] = True
                attempt["reason"] = "suspect_parent_did_not_pass"
                attempts.append(attempt)
                continue

            attempt["confirmed"] = True
            attempts.append(attempt)
            meta = {
                "matched_sha": full_sha,
                "matched_confidence": best_conf,
                "attempts": list(attempts),
            }
            return full_sha, suspect_parent, meta

        # No hint confirmed. The caller's ``attempts_out`` list (if it
        # passed one) still carries every attempt so failed-short-circuit
        # attempts can be surfaced in JSONL evidence.
        return None

    def _resolve_sha(self, ref: str) -> Optional[str]:
        """Resolve a possibly-short SHA via ``git rev-parse <ref>``.

        Returns the full 40-char SHA on success, None on any failure
        (ambiguous prefix, unknown ref, git error).
        """
        try:
            completed = self.repo._run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], check=False)
        except Exception:
            return None
        if completed.returncode != 0:
            return None
        full = (completed.stdout or "").strip()
        if not full or len(full) < 40:
            return None
        return full

    def _ancestor_chain_forward(self, start: str, max_hops: int) -> List[str]:
        """First-parent hops from start: `[start~1], [start~2], ...`, at most max_hops."""
        chain: List[str] = []
        cur = start
        for _ in range(max_hops):
            nxt = self.repo.get_parent(cur)
            if not nxt:
                break
            chain.append(nxt)
            cur = nxt
        return chain

    @staticmethod
    def _use_reference_hints(profile: dict) -> bool:
        """Whether to short-circuit bisect when commit message names the inducer.

        On by default for any profile -- the worst case is a probe that
        ends up FAILing or being INCONCLUSIVE, in which case we fall back
        to the regular bisect/linear walk. The savings are huge (1-2
        probes vs ~9 for log2(500) on Mastodon) and the risk is low.

        Disable with ``search.reference_hints: false`` if you ever see the
        hint mislead the search (e.g. the commit message says "fixes
        regression introduced in X" but the actual inducer is Y).
        """
        return bool(profile.get("search", {}).get("reference_hints", True))

    @staticmethod
    def _hint_min_confidence(profile: dict) -> float:
        """Floor for how confident a hint must be before we trust it.

        Default 0.5 = ignore "fixes #1234" issue references (which need
        external resolution) but use any direct SHA reference. Bump to
        0.9 to demand "regression in <sha>" or stronger; lower if you
        wire up a PR-to-SHA resolver and want to follow issue refs.
        """
        try:
            return float(profile.get("search", {}).get("reference_hint_min_confidence", 0.5))
        except (TypeError, ValueError):
            return 0.5

    @staticmethod
    def _use_isolated_workspaces(profile: dict) -> bool:
        """When True, ancestor probes run inside a throwaway ``git worktree``.

        Off by default (the historical, single-checkout behaviour). Turn on
        with ``search.isolated_workspaces: true`` when you need:

          - Parallel probes (a thread pool stomping a shared checkout
            corrupts state; per-worker worktrees do not).
          - Crash recovery (a probe killed mid-run leaves the main
            checkout dirty; a killed isolated worktree is just gc'd).

        Note: when the runtime is Docker, the worktree must live INSIDE
        the bind-mounted repo path so the container sees it. The default
        location ``<repo>/.payhorizon-worktrees/`` satisfies that.
        Adapters get the per-probe path; their ``runner.run`` still uses
        the container's view of it via the bind mount.
        """
        return bool(profile.get("search", {}).get("isolated_workspaces", False))

    @staticmethod
    def _use_strict_overlay(profile: dict) -> bool:
        """Profile opt-out for the resilient ``transplant_files`` overlay.

        Default: False -- use the resilient transplant which skips paths
        that don't exist at the fix commit, so a single missing file
        doesn't kill the whole probe. Set ``search.strict_overlay: true``
        to fall back to ``restore_paths_from`` (hard-fails on first missing
        path); useful when you want any missing-overlay condition to be a
        loud error rather than a silent skip.
        """
        return bool(profile.get("search", {}).get("strict_overlay", False))

    def _checkout_with_fix_tests(
        self,
        commit: str,
        fix_commit: str,
        fix_test_paths: Iterable[str],
    ) -> Dict[str, Any]:
        """Check out `commit`, then overlay the fix commit's test files.

        Returns a small telemetry dict describing the overlay outcome -- mostly
        interesting on probes where some test files only exist at the fix
        commit (the common frontend case where the test was added alongside
        the source change). Empty when no overlay was performed.
        """
        self.repo.checkout(commit, force=True)
        paths = [p for p in (fix_test_paths or []) if p]
        if not paths or commit == fix_commit:
            return {}

        if RegressionSearch._use_strict_overlay(self.profile):
            self.repo.restore_paths_from(fix_commit, paths)
            return {"mode": "strict", "paths": list(paths)}

        report = self.repo.transplant_files(fix_commit, paths)
        return {"mode": "resilient", "transplant": report.as_dict()}

    @staticmethod
    def _signal_command(signal: Any) -> str:
        """Stable string representation of the signal's command.

        Used for cache keying. For dict signals (the common case) we lift
        ``command``; for string signals we use the signal name itself --
        the actual command lives in the profile and is part of the
        ``profile`` fingerprint baked into the cache key.
        """
        if isinstance(signal, dict):
            return str(signal.get("command") or "")
        return str(signal)

    @staticmethod
    def _signal_cache_kind(signal: Any) -> str:
        """Categorize the signal for cache-key purposes.

        Ensures heuristic ``generated_source_check`` rows can never
        collide with test-based rows that happen to share a name+command
        string. See ``make_cache_key`` for the rationale.
        """
        if RegressionSearch._is_generated_source_check_signal(signal):
            return "generated_source_check"
        return "command"

    @staticmethod
    def _signal_cache_extra(signal: Any) -> Dict[str, Any]:
        """Per-kind extra inputs that affect the probe outcome.

        For heuristic signals the ``source_checks`` list is the *whole*
        inputs (paths + marker text), so it must be in the key. For test
        signals there's nothing extra (command + fix_test_paths already
        cover it).
        """
        if not isinstance(signal, dict):
            return {}
        if RegressionSearch._is_generated_source_check_signal(signal):
            checks = signal.get("source_checks") or []
            normalized = []
            for c in checks:
                if not isinstance(c, dict):
                    continue
                normalized.append({
                    "path": str(c.get("path") or ""),
                    "markers": [str(m) for m in (c.get("markers") or []) if isinstance(m, str)],
                })
            normalized.sort(key=lambda c: c["path"])
            return {"source_checks": normalized}
        return {}

    def _cache_get(
        self,
        *,
        evaluated_commit: str,
        signal: Any,
        fix_test_paths: List[str],
    ) -> Tuple[Optional[str], Optional[SignalResult]]:
        """Return ``(cache_key, hit_or_None)`` for the configured eval cache.

        Returns ``(None, None)`` when no cache is wired -- callers can then
        skip the cache code path entirely. When a cache *is* wired, returns
        the key (always set, useful for storing on miss) and the cached
        result if present.
        """
        if self._eval_cache is None:
            return None, None
        signal_name = self._signal_name(signal)
        signal_command = self._signal_command(signal)
        # Fold adapter-contributed inconclusive patterns into the key so
        # updates to RailsAdapter's built-ins (e.g. a new Bundler error
        # marker) correctly invalidate older cache rows that classified
        # the same output under a smaller pattern set.
        try:
            builtin_patterns = list(self.adapter.builtin_inconclusive_patterns() or [])
        except Exception:
            builtin_patterns = []
        key = make_cache_key(
            repo_path=str(self.repo.repo_path),
            commit_hash=evaluated_commit,
            signal_name=signal_name,
            signal_command=signal_command,
            profile=self.profile,
            fix_test_paths=fix_test_paths,
            adapter_builtin_patterns=builtin_patterns,
            signal_kind=RegressionSearch._signal_cache_kind(signal),
            signal_extra=RegressionSearch._signal_cache_extra(signal),
        )
        return key, self._eval_cache.get(key)

    def _evaluate_at_commit(
        self,
        *,
        evaluated_commit: str,
        fixing_commit: str,
        fix_test_paths: List[str],
        signal: Any,
    ) -> SignalResult:
        """Checkout cherry-picked state, recover environment if configured, run signal.

        Four execution modes, selected by signal kind + profile:

          - **Heuristic** (signal ``kind`` is ``generated_source_check``):
            short-circuit to a direct git-blob marker check. Never touches
            Docker, never runs ``bundle`` / ``yarn``, never invokes the
            adapter. ~1ms per probe vs ~30s for a real test. Designed for
            the case where the runtime container can't reproduce the
            historical commit's environment (e.g. Mastodon's Ruby 4.0.2
            image vs older commits' Gemfile). Result carries
            ``metadata.heuristic = True`` so dataset readers can
            distinguish blob-based finds from test-based ones.

          - **Default** (shared main checkout): mutate ``self.repo`` directly.
            Backwards compatible, single-threaded.

          - **Cache hit**: stored ``SignalResult`` returned verbatim with
            ``cache_hit=True`` in metadata. Saves the full probe cost.

          - **Isolated workspace** (``search.isolated_workspaces: true``):
            create a throwaway ``git worktree`` at ``evaluated_commit``,
            transplant fix files into it, run recovery + evaluate against
            the worktree path, then remove the worktree on exit. Required
            for any parallel probing.
        """
        cache_key, cached = self._cache_get(
            evaluated_commit=evaluated_commit,
            signal=signal,
            fix_test_paths=fix_test_paths,
        )
        if cached is not None:
            return cached

        if RegressionSearch._is_generated_source_check_signal(signal):
            result = self._evaluate_generated_source_check(
                evaluated_commit=evaluated_commit,
                signal=signal,
            )
        elif RegressionSearch._use_isolated_workspaces(self.profile):
            result = self._evaluate_in_isolated_workspace(
                evaluated_commit=evaluated_commit,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
            )
        else:
            result = self._evaluate_in_main_checkout(
                evaluated_commit=evaluated_commit,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
            )

        if self._eval_cache is not None and cache_key is not None:
            self._eval_cache.put(cache_key, result)
        return result

    @staticmethod
    def _is_generated_source_check_signal(signal: Any) -> bool:
        """True when the signal opts into the heuristic git-blob path.

        Recognised opt-ins (any of these makes the signal heuristic):
          - ``signal["kind"] == "generated_source_check"``
          - ``signal["type"] == "generated_source_check"`` (A-compatible)
          - ``signal["source_checks"]`` is a non-empty list (implicit opt-in)

        We accept the implicit form so a profile can define a heuristic
        signal by just providing ``source_checks`` -- no extra ``kind``
        boilerplate required.
        """
        if not isinstance(signal, dict):
            return False
        if signal.get("kind") == "generated_source_check":
            return True
        if signal.get("type") == "generated_source_check":
            return True
        checks = signal.get("source_checks")
        return isinstance(checks, list) and len(checks) > 0

    def _evaluate_generated_source_check(
        self,
        *,
        evaluated_commit: str,
        signal: Dict[str, Any],
    ) -> SignalResult:
        """Run the direct git-blob marker check for a heuristic signal.

        This path bypasses the adapter entirely -- no checkout, no
        recovery, no Docker. Just ``git show <commit>:<path>`` for each
        configured source-check, normalize the text, and look for any
        marker. See ``payhorizon.core.mining.generated_source_check`` for the
        algorithm and rationale.

        On a malformed signal (no ``source_checks``) we return an
        INCONCLUSIVE result rather than raising -- the search caller
        treats INCONCLUSIVE as "we couldn't tell" and recovers gracefully.
        """
        from .generated_source_check import (
            evaluate_source_checks,
            evaluation_to_signal_result,
        )

        signal_name = self._signal_name(signal)
        source_checks = signal.get("source_checks") or []
        evaluation = evaluate_source_checks(
            repo=self.repo,
            commit_hash=evaluated_commit,
            source_checks=source_checks,
        )
        result = evaluation_to_signal_result(
            commit_hash=evaluated_commit,
            signal_name=signal_name,
            evaluation=evaluation,
            source_checks=source_checks,
        )
        # Record the per-step timing in the same shape as the test path
        # so JSONL readers don't have to special-case heuristic rows.
        if result.metadata is None:
            result.metadata = {}
        result.metadata["step_seconds"] = {
            "checkout": 0.0,
            "recovery": 0.0,
            "signal": evaluation.duration_seconds,
        }
        result.metadata["workspace"] = "git_blob_only"
        return result

    def _evaluate_in_main_checkout(
        self,
        *,
        evaluated_commit: str,
        fixing_commit: str,
        fix_test_paths: List[str],
        signal: Any,
    ) -> SignalResult:
        """Legacy path: mutate the main checkout. NOT thread-safe."""
        t_checkout = time.perf_counter()
        overlay_meta = self._checkout_with_fix_tests(evaluated_commit, fixing_commit, fix_test_paths)
        checkout_seconds = round(time.perf_counter() - t_checkout, 4)

        t_recovery = time.perf_counter()
        self.adapter.recovery_prepare(self.repo.repo_path, self.profile)
        recovery_seconds = round(time.perf_counter() - t_recovery, 4)

        t_signal = time.perf_counter()
        result = self.adapter.evaluate(self.repo.repo_path, evaluated_commit, signal, self.profile)
        signal_seconds = round(time.perf_counter() - t_signal, 4)

        if result.metadata is None:
            result.metadata = {}
        result.metadata["step_seconds"] = {
            "checkout": checkout_seconds,
            "recovery": recovery_seconds,
            "signal": signal_seconds,
        }
        result.metadata["workspace"] = "main"
        if overlay_meta:
            result.metadata["overlay"] = overlay_meta
        return result

    def _evaluate_in_isolated_workspace(
        self,
        *,
        evaluated_commit: str,
        fixing_commit: str,
        fix_test_paths: List[str],
        signal: Any,
    ) -> SignalResult:
        """Per-probe ``git worktree``: thread-safe, crash-resistant.

        On worktree creation failure (rare; corrupt registry, disk full)
        we fall back to the main-checkout path so a single bad probe
        doesn't kill the whole scan. The fallback is logged in metadata.
        """
        t_checkout = time.perf_counter()
        try:
            ws = IsolatedWorkspace(self.repo, evaluated_commit)
            ws.__enter__()
        except IsolatedWorkspaceError as exc:
            # Surface the failure but degrade gracefully so the scan
            # continues. The fallback uses the main checkout, which is
            # only safe under sequential execution -- which is exactly
            # what we have when isolated workspaces FAIL to construct
            # (the parallel pool would never reach this case for a
            # workspace it couldn't make).
            result = self._evaluate_in_main_checkout(
                evaluated_commit=evaluated_commit,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
            )
            if result.metadata is None:
                result.metadata = {}
            result.metadata["workspace"] = "main_fallback"
            result.metadata["isolated_workspace_error"] = str(exc)
            return result

        try:
            overlay_meta: Dict[str, Any] = {}
            paths = [p for p in (fix_test_paths or []) if p]
            if paths and evaluated_commit != fixing_commit:
                if RegressionSearch._use_strict_overlay(self.profile):
                    self.repo.restore_paths_from(fixing_commit, paths)
                    overlay_meta = {"mode": "strict", "paths": list(paths)}
                else:
                    report = self.repo.transplant_files(
                        fixing_commit, paths, dest_root=ws.path,
                    )
                    overlay_meta = {"mode": "resilient", "transplant": report.as_dict()}
            checkout_seconds = round(time.perf_counter() - t_checkout, 4)

            t_recovery = time.perf_counter()
            self.adapter.recovery_prepare(ws.path, self.profile)
            recovery_seconds = round(time.perf_counter() - t_recovery, 4)

            t_signal = time.perf_counter()
            result = self.adapter.evaluate(ws.path, evaluated_commit, signal, self.profile)
            signal_seconds = round(time.perf_counter() - t_signal, 4)

            if result.metadata is None:
                result.metadata = {}
            result.metadata["step_seconds"] = {
                "checkout": checkout_seconds,
                "recovery": recovery_seconds,
                "signal": signal_seconds,
            }
            result.metadata["workspace"] = "isolated"
            result.metadata["workspace_path"] = str(ws.path)
            if overlay_meta:
                result.metadata["overlay"] = overlay_meta
            return result
        finally:
            ws.__exit__(None, None, None)

    def _linear_phase3(
        self,
        chain: List[str],
        *,
        parent_commit: str,
        probe: Callable[[str], SignalResult],
    ) -> Tuple[Optional[str], Optional[str], Dict[str, int]]:
        """Walk the chain looking for the first PASS; record its predecessor as inducing.

        Returns ``(working_commit, inducing_commit, walk_stats)``. ``inducing``
        is set only if ``working`` is. ``walk_stats`` always exposes
        ``inconclusive_seen`` so the outer caller can distinguish "no PASS in
        window because every probe was a real FAIL" (long-standing bug) from
        "no PASS in window because too many probes were INCONCLUSIVE"
        (environmental noise -- caller may emit
        ``INCONCLUSIVE_BISECT_BLOCKED`` instead of ``EXCEEDED_SEARCH_DEPTH``).
        """
        last_fail = parent_commit
        working_commit: Optional[str] = None
        inconclusive_seen = 0
        fail_seen = 0

        for commit in chain:
            result = probe(commit)
            if result.status == SignalStatus.PASS:
                working_commit = commit
                break
            if result.status == SignalStatus.FAIL:
                last_fail = commit
                fail_seen += 1
            else:  # INCONCLUSIVE -- skip, try next ancestor.
                inconclusive_seen += 1

        stats = {"inconclusive_seen": inconclusive_seen, "fail_seen": fail_seen}
        if working_commit is None:
            return None, None, stats

        return working_commit, last_fail, stats

    @staticmethod
    def _scan_for_usable_probe(
        chain: List[str],
        *,
        start: int,
        direction: int,
        bound_inclusive: int,
        probe: Callable[[str], SignalResult],
    ) -> Optional[Tuple[int, SignalResult]]:
        """Find a non-INCONCLUSIVE probe in ``direction`` from ``start``.

        Mirrors the Payhorizon ``_probe_left_for_usable`` /
        ``_probe_right_for_usable`` helpers, but uses **exponential jumps**
        rather than unit stepping. Why exponential:
        the failure mode that motivated this scan is large *contiguous*
        INCONCLUSIVE regions at one end of the chain (e.g. Mastodon's
        Ruby-version boundary at ~depth 175 of a 500-commit chain). Linear
        stepping from the tail toward the head exhausts the probe budget
        without ever escaping the region. Exponential jumps reach the
        boundary in O(log n) probes -- 9 probes covers a 500-commit chain
        instead of needing 326.

        Algorithm:
          1. Probe at start, start+/-1, start+/-2, start+/-4, ... doubling
             the jump each step until we find a usable probe OR overshoot
             ``bound_inclusive``.
          2. If we find usable at jump distance D (>= 2), the boundary
             between INCONCLUSIVE and usable is somewhere in the gap we
             skipped. Binary-search inward from the last-known
             INCONCLUSIVE position toward the usable hit to pin the
             nearest usable commit. Without this refinement, callers
             would get a usable commit much further out than necessary,
             which biases the bisect window incorrectly.
          3. If we never find usable, return None as before.

        ``direction`` is +1 (toward higher / older indices) or -1 (toward
        lower / newer indices). ``bound_inclusive`` clamps how far we'll
        wander; we never probe past it.
        """
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or +1")

        def in_range(i: int) -> bool:
            if direction > 0:
                return i <= bound_inclusive and i < len(chain)
            return i >= bound_inclusive and i >= 0

        # Phase 1: exponential probing. ``last_inconclusive_at`` tracks
        # the furthest position we've confirmed as INCONCLUSIVE so phase 2
        # can binary-search the gap.
        jump = 1
        last_inconclusive_at: Optional[int] = None
        i = start
        usable: Optional[Tuple[int, SignalResult]] = None
        while in_range(i):
            result = probe(chain[i])
            if result.status != SignalStatus.INCONCLUSIVE:
                usable = (i, result)
                break
            last_inconclusive_at = i
            i = i + direction * jump
            jump *= 2

        if usable is None:
            # Exponential overshot ``bound_inclusive`` without finding a
            # usable probe. This is the failure mode that bit Mastodon
            # ccf5c09a: the chain has a dense FAIL region at the head
            # (depths 1-39) and a dense INCONCLUSIVE region at the tail
            # (depths 244+, Ruby version mismatch). Doubling jumps from
            # depth 498 toward the head ends at index -13 *without ever
            # probing the head*, so the entire usable FAIL region was
            # invisible to bisect, which then fell through to a 60-probe
            # linear walk burning 30 minutes of fresh probes for no answer.
            #
            # Final attempt: probe at ``bound_inclusive`` itself. If that's
            # usable, fall into phase-2 binary refinement using the
            # last-known INCONCLUSIVE position as the far anchor and the
            # bound as the near one. If the bound is also INCONCLUSIVE,
            # the entire window between ``start`` and ``bound`` really is
            # an environmental dead-zone; return None as before.
            if last_inconclusive_at is None or last_inconclusive_at == bound_inclusive:
                return None
            bound_result = probe(chain[bound_inclusive])
            if bound_result.status == SignalStatus.INCONCLUSIVE:
                return None
            usable = (bound_inclusive, bound_result)

        # Phase 2: refine. If we jumped far (jump >= 4 -> at least one
        # commit got skipped), there may be a *closer* usable commit
        # between ``last_inconclusive_at`` and ``usable``. Binary-search
        # the gap to find it. This keeps the bisect window tight; without
        # it, the caller might bisect an unnecessarily wide window.
        if last_inconclusive_at is None:
            return usable
        usable_idx, usable_result = usable
        # Distance the exponential phase skipped over (excluding endpoints).
        # If <= 1, the gap is trivial -- usable IS the closest one.
        gap = abs(usable_idx - last_inconclusive_at)
        if gap <= 1:
            return usable
        # Search for the first usable index strictly between
        # last_inconclusive_at (known INCONCLUSIVE) and usable_idx (known usable).
        lo_known_incon = last_inconclusive_at
        hi_known_usable = usable_idx
        while abs(hi_known_usable - lo_known_incon) > 1:
            # Midpoint of the gap, in the right direction.
            mid = (lo_known_incon + hi_known_usable) // 2
            r = probe(chain[mid])
            if r.status == SignalStatus.INCONCLUSIVE:
                lo_known_incon = mid
            else:
                hi_known_usable = mid
                usable_result = r
        return hi_known_usable, usable_result

    def _bisect_min_pass_index(
        self,
        chain: List[str],
        *,
        probe: Callable[[str], SignalResult],
    ) -> Tuple[Optional[int], Dict[str, int]]:
        """Smallest ``i`` with ``probe(chain[i]) == PASS``, INCONCLUSIVE-tolerant.

        Returns ``(index_or_sentinel, stats)``:
          - ``(idx, stats)``: ``chain[idx]`` is the earliest usable PASS
            (working commit candidate).
          - ``(-1, stats)``: chain tail FAILs -> the bug exists at the bottom
            of the search window; no working commit was found.
          - ``(None, stats)``: bisect could not progress because too many
            probes were INCONCLUSIVE. The outer walk should fall back to
            linear so the inconclusive_seen telemetry can drive an honest
            ``INCONCLUSIVE_BISECT_BLOCKED`` outcome.

        ``stats`` reports ``inconclusive_seen`` / ``fail_seen`` / ``pass_seen``
        across all probes performed, including tail probes and adjacency
        rescans. Probe results are returned by value via the ``probe``
        callable, which is expected to memoize so adjacency walks stay cheap.
        """
        stats = {"inconclusive_seen": 0, "fail_seen": 0, "pass_seen": 0}

        def record(status: SignalStatus) -> None:
            if status == SignalStatus.PASS:
                stats["pass_seen"] += 1
            elif status == SignalStatus.FAIL:
                stats["fail_seen"] += 1
            else:
                stats["inconclusive_seen"] += 1

        if not chain:
            return None, stats

        far_status = probe(chain[-1]).status
        record(far_status)
        if far_status == SignalStatus.FAIL:
            return -1, stats  # whole window looks failing at the tail
        if far_status == SignalStatus.INCONCLUSIVE:
            # Tail unprobable; walk *toward* the head looking for first usable.
            rescue = RegressionSearch._scan_for_usable_probe(
                chain,
                start=len(chain) - 2,
                direction=-1,
                bound_inclusive=0,
                probe=probe,
            )
            if rescue is None:
                return None, stats  # entire window environmental dead-zone
            tail_idx, tail_result = rescue
            record(tail_result.status)
            if tail_result.status == SignalStatus.FAIL:
                return -1, stats
            # tail_result is PASS. Anchor the upper bound there and bisect to
            # the LEFT (newer) half hunting for an earlier PASS.
            ans = tail_idx
            hi = tail_idx - 1
        else:
            # tail PASSes. Bisect normally on full window.
            ans = len(chain) - 1
            hi = len(chain) - 2

        lo = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            st = probe(chain[mid]).status
            record(st)
            if st == SignalStatus.PASS:
                ans = mid
                hi = mid - 1
                continue
            if st == SignalStatus.FAIL:
                lo = mid + 1
                continue

            # INCONCLUSIVE midpoint. Walk LEFT (toward newer / lo) first
            # because that's the side that matters for "first PASS"; then
            # RIGHT. Whichever we land on, restart bisect halves accordingly.
            left = RegressionSearch._scan_for_usable_probe(
                chain,
                start=mid - 1,
                direction=-1,
                bound_inclusive=lo,
                probe=probe,
            )
            right = RegressionSearch._scan_for_usable_probe(
                chain,
                start=mid + 1,
                direction=1,
                bound_inclusive=hi,
                probe=probe,
            )
            if left is not None:
                record(left[1].status)
            if right is not None:
                record(right[1].status)

            if left is not None and left[1].status == SignalStatus.PASS:
                ans = left[0]
                hi = left[0] - 1
                continue
            if right is not None and right[1].status == SignalStatus.FAIL:
                lo = right[0] + 1
                continue
            if left is not None and left[1].status == SignalStatus.FAIL:
                # Whole left half looks FAIL; first PASS (if any) is right of
                # current midpoint. Move lo just past mid and continue.
                lo = mid + 1
                continue
            if right is not None and right[1].status == SignalStatus.PASS:
                ans = right[0]
                hi = right[0] - 1
                continue

            if ans is not None and ans < len(chain) - 1:
                # ans was tightened to a real PASS (smaller than the initial
                # fallback of `len(chain)-1`). Trust it and exit.
                return ans, stats
            return None, stats

        return ans, stats

    _PHASE3_INCONCLUSIVE_BLOCKED_FLOOR = 1
    _PHASE3_INCONCLUSIVE_SATURATION_CUTOFF = 25

    def _phase3_walk(
        self,
        *,
        parent_commit: str,
        fixing_commit: str,
        fix_test_paths: List[str],
        signal: Any,
        max_back_steps: int,
        use_bisect: bool,
    ) -> Tuple[Optional[str], Optional[str], str, Dict[str, Any]]:
        """Return ``(working_commit, inducing_commit_or_none, mode, probe_stats)``.

        ``mode`` is one of:
          - ``empty_chain`` -- no first-parent ancestors to walk
          - ``bisect`` / ``bisect_reconciled_to_linear`` -- bisect found a
            PASS boundary
          - ``bisect_tail_fail`` -- bisect found no PASS in the window
            (terminator ``no_pass_in_window`` → outer status ``FIX_VALIDATED``)
          - ``bisect_fallback_linear`` / ``linear`` -- linear walk found a
            boundary
          - ``inconclusive_blocked`` -- every probe (or all bisect midpoints)
            were INCONCLUSIVE; we cannot answer the question. The outer
            caller emits ``INCONCLUSIVE_BISECT_BLOCKED`` so users see env
            failures distinctly from "bug is older than chain"
          - ``probe_budget_exhausted`` -- ran out of fresh probes mid-walk
        """
        chain = self._ancestor_chain_forward(parent_commit, max_back_steps)
        probe_cache: Dict[str, SignalResult] = {}
        phase3_steps: List[Dict[str, Any]] = []
        budget = RegressionSearch._max_boundary_evaluations(self.profile)

        # Probe-status counters live on `tally` so multiple sub-phases (bisect
        # tail, bisect adjacency, linear fallback) all contribute. Surface
        # the totals to the JSONL so users can see *why* a search ended -- a
        # 0/0/0 tally means we never even started, vs 0 PASS / 5 INCONCLUSIVE
        # means the env was the problem.
        #
        # CRUCIAL: increment the tally HERE (per-probe) rather than after
        # sub-functions return. Otherwise a `_BudgetExceeded` mid-bisect
        # discards all stats and the budget-exhausted handler can't
        # distinguish "bug at tail" from "60 INCONCLUSIVE Ruby mismatches".
        # That lost-stats case was producing the bogus
        # phase3_probe_tally={pass:0,fail:0,inconclusive:0} we saw on
        # ccf5c09a (60 phase3_steps all INCONCLUSIVE_PATTERN, but tally
        # zeroed because budget killed bisect mid-flight).
        tally = {"pass_seen": 0, "fail_seen": 0, "inconclusive_seen": 0}

        def probe(c: str) -> SignalResult:
            if c not in probe_cache:
                # Fresh probe: enforce the boundary-evaluations budget BEFORE
                # paying the adapter cost. Cached re-queries fall through.
                if budget is not None and len(probe_cache) >= budget:
                    raise _BudgetExceeded()
                result = self._evaluate_at_commit(
                    evaluated_commit=c,
                    fixing_commit=fixing_commit,
                    fix_test_paths=fix_test_paths,
                    signal=signal,
                )
                probe_cache[c] = result
                phase3_steps.append(
                    RegressionSearch._phase3_step_payload(
                        len(phase3_steps) + 1, c, result
                    )
                )
                status_name = getattr(result.status, "value", str(result.status))
                if status_name == "PASS":
                    tally["pass_seen"] += 1
                elif status_name == "FAIL":
                    tally["fail_seen"] += 1
                elif status_name == "INCONCLUSIVE":
                    tally["inconclusive_seen"] += 1
                if (
                    tally["pass_seen"] == 0
                    and tally["inconclusive_seen"]
                        >= RegressionSearch._PHASE3_INCONCLUSIVE_SATURATION_CUTOFF
                ):
                    raise _BudgetExceeded()
            return probe_cache[c]

        def merge_stats(extra: Dict[str, int]) -> None:
            """Legacy fold for sub-functions that still report aggregate
            stats. Kept for back-compat with the bisect/linear shape; in
            the per-probe-tally world this is a no-op for the probe count
            (because ``probe()`` already counted), but we keep the call so
            adding new derived fields later is non-breaking. We deliberately
            do NOT add ``pass_seen``/``fail_seen``/``inconclusive_seen``
            here -- those were already counted in ``probe()``.
            """
            for k, v in extra.items():
                if k in {"pass_seen", "fail_seen", "inconclusive_seen"}:
                    continue
                tally[k] = tally.get(k, 0) + int(v)

        def stats(mode: str, terminator: str = "boundary_found") -> Dict[str, Any]:
            s: Dict[str, Any] = {
                "phase3_unique_commits_probed": len(probe_cache),
                "search_phase3_mode": mode,
                "phase3_steps": list(phase3_steps),
                "phase3_chain": [
                    {"depth": i + 1, "commit": h, "commit_short": h[:12]}
                    for i, h in enumerate(chain)
                ],
                "phase3_terminator": terminator,
                "phase3_probe_tally": dict(tally),
            }
            if budget is not None:
                s["phase3_probe_budget"] = budget
                s["phase3_budget_exhausted"] = (
                    terminator == "probe_budget_exhausted"
                )
            return s

        if not chain:
            return None, None, "empty_chain", stats("empty_chain", "empty_chain")

        attempted_bisect = False
        try:
            if use_bisect and len(chain) > 1:
                attempted_bisect = True
                idx, bstats = self._bisect_min_pass_index(chain, probe=probe)
                merge_stats(bstats)
                if idx == -1:
                    # Bisect saw no PASS in the window. Three cases:
                    #
                    #   1) fail_seen > 0 and inconclusive_seen == 0
                    #      -> honest "no PASS in window" (markers absent /
                    #         test FAIL throughout). Emit bisect_tail_fail;
                    #         outer caller maps terminator ``no_pass_in_window``
                    #         to status ``FIX_VALIDATED`` (project A:
                    #         sandwich ok, boundary not localized).
                    #
                    #   2) fail_seen > 0 and inconclusive_seen > 0
                    #      -> AMBIGUOUS: the regression *might* exist
                    #         throughout the window, OR it might be older
                    #         than the window and the boundary lives in
                    #         a region we couldn't probe (e.g. Ruby version
                    #         mismatch beyond a `.ruby-version` boundary).
                    #         We cannot honestly call this depth-exceeded;
                    #         emit INCONCLUSIVE_BISECT_BLOCKED so users see
                    #         the real failure mode (env blocked further
                    #         search) and can fix the env (multi-Ruby,
                    #         wider compat) instead of bumping back-steps.
                    #
                    #   3) fail_seen == 0 and inconclusive_seen > 0
                    #      -> entirely env-blocked; same answer as (2).
                    inconclusive_seen = tally.get("inconclusive_seen", 0)
                    fail_seen = tally.get("fail_seen", 0)
                    if fail_seen > 0 and inconclusive_seen == 0:
                        return None, None, "bisect_tail_fail", stats(
                            "bisect_tail_fail", "no_pass_in_window"
                        )
                    if inconclusive_seen >= RegressionSearch._PHASE3_INCONCLUSIVE_BLOCKED_FLOOR:
                        return None, None, "inconclusive_blocked", stats(
                            "inconclusive_blocked", "inconclusive_blocked"
                        )
                if idx is not None and idx >= 0:
                    working_b = chain[idx]
                    inducing_b = chain[idx - 1] if idx > 0 else parent_commit
                    mode_tag = "bisect"
                    if self._bisect_confirm_with_linear(self.profile):
                        w_lin, lf_lin, lstats = self._linear_phase3(
                            chain,
                            parent_commit=parent_commit,
                            probe=probe,
                        )
                        merge_stats(lstats)
                        if w_lin != working_b or lf_lin != inducing_b:
                            working_b, inducing_b = w_lin, lf_lin
                            mode_tag = "bisect_reconciled_to_linear"
                    return working_b, inducing_b, mode_tag, stats(mode_tag)
                if idx is None:
                    # Bisect couldn't progress -- the rescue scan saw only
                    # INCONCLUSIVE results. Falling through to a full linear
                    # walk here is a budget catastrophe: every probe in the
                    # chain costs ~30s and we'd spend the entire 60-probe
                    # ceiling (30 min) re-confirming the same env block bisect
                    # already proved. Cut the line; emit inconclusive_blocked
                    # immediately so the user sees the env-tooling answer
                    # in seconds, not half an hour.
                    inconclusive_seen = tally.get("inconclusive_seen", 0)
                    pass_seen = tally.get("pass_seen", 0)
                    if (
                        pass_seen == 0
                        and inconclusive_seen
                            >= RegressionSearch._PHASE3_INCONCLUSIVE_BLOCKED_FLOOR
                    ):
                        return None, None, "inconclusive_blocked", stats(
                            "inconclusive_blocked", "inconclusive_blocked"
                        )

            working, inducing, lstats = self._linear_phase3(
                chain,
                parent_commit=parent_commit,
                probe=probe,
            )
            merge_stats(lstats)
            mode = "bisect_fallback_linear" if attempted_bisect else "linear"
            if working:
                return working, inducing, mode, stats(mode, "boundary_found")
            # No PASS found. Distinguish "bug is genuinely older than window"
            # from "couldn't probe enough commits cleanly to know."
            if (
                tally.get("inconclusive_seen", 0)
                >= RegressionSearch._PHASE3_INCONCLUSIVE_BLOCKED_FLOOR
                and tally.get("pass_seen", 0) == 0
            ):
                return None, None, "inconclusive_blocked", stats(
                    "inconclusive_blocked", "inconclusive_blocked"
                )
            return None, None, mode, stats(mode, "no_pass_in_window")
        except _BudgetExceeded:
            # Budget hit mid-walk. Two distinct cases here, and they want
            # different terminal statuses:
            #
            #   (a) we genuinely ran out of probes while making real progress
            #       (saw FAILs in the chain, no PASS yet). Emit
            #       ``probe_budget_exhausted`` -> EXCEEDED_SEARCH_DEPTH.
            #       The user's right action is to bump
            #       ``search.max_boundary_evaluations`` or
            #       ``search.max_back_steps``.
            #
            #   (b) every probe in the budget came back INCONCLUSIVE
            #       (typical: 60/60 Bundler::RubyVersionMismatch beyond a
            #       .ruby-version boundary). Bumping the budget here would
            #       just burn more wall time on the same INCONCLUSIVE
            #       answers. Emit ``inconclusive_blocked`` ->
            #       INCONCLUSIVE_BISECT_BLOCKED so the user sees the
            #       env-tooling root cause instead of a misleading
            #       "ran out of search depth."
            inconclusive_seen = tally.get("inconclusive_seen", 0)
            pass_seen = tally.get("pass_seen", 0)
            fail_seen = tally.get("fail_seen", 0)
            if (
                pass_seen == 0
                and inconclusive_seen >= RegressionSearch._PHASE3_INCONCLUSIVE_BLOCKED_FLOOR
                and inconclusive_seen >= fail_seen
            ):
                return None, None, "inconclusive_blocked", stats(
                    "inconclusive_blocked", "inconclusive_blocked"
                )
            return None, None, "probe_budget_exhausted", stats(
                "probe_budget_exhausted", "probe_budget_exhausted"
            )

    def deep_search_from_triage(
        self,
        candidate: CandidateFix,
        signal: Any,
        max_back_steps: int,
    ) -> RegressionResult:
        """Run the phase-3 walk for a candidate that already passed triage.

        Equivalent to ``localize_regression(triage_only=False)`` but skips
        the redundant fix+parent re-probes (those become cache hits anyway
        when an EvaluationCache is wired). The split exists so the CLI
        can run cheap triage across many candidates first, then queue
        only confirmed regressions for the expensive walk -- ideal for a
        two-pool worker model.

        Returns the same status set as ``localize_regression`` (minus
        ``LIKELY_REGRESSION_FIX`` -- this method always completes the walk).
        """
        return self.localize_regression(
            candidate,
            signal,
            max_back_steps=max_back_steps,
            triage_only=False,
        )

    @staticmethod
    def _terminal_status_after_phase3(phase3_terminator: str) -> str:
        """Map ``_phase3_walk`` terminator to the user-facing JSONL ``status``.

        Aligns with Payhorizon (project A): ``FIX_VALIDATED`` is the outcome
        when the fix-vs-parent sandwich succeeded but no earlier PASS/GOOD
        state exists inside the configured search window (project A's
        ``search_terminator_from_evaluation`` → ``no_good_found_in_window``).
        ``EXCEEDED_SEARCH_DEPTH`` is reserved for **probe budget** exhaustion
        (``probe_budget_exhausted``) -- the actionable knob is
        ``max_boundary_evaluations``, not ``max_back_steps``.

        Any terminator other than ``probe_budget_exhausted`` maps to
        ``FIX_VALIDATED``, including ``no_pass_in_window``, ``empty_chain``,
        and legacy/unknown values (sandwich validation still ran).
        """
        if phase3_terminator == "probe_budget_exhausted":
            return "EXCEEDED_SEARCH_DEPTH"
        return "FIX_VALIDATED"

    def localize_regression(
        self,
        candidate: CandidateFix,
        signal: Any,
        max_back_steps: int,
        *,
        triage_only: bool = False,
    ) -> RegressionResult:
        """Confirm a regression around `candidate` and localize where it was introduced.

        Two-phase: first verify the regression actually exists (test PASSes
        at the fix and FAILs at the parent), then walk further back through
        ancestors until the test PASSes again -- that PASS is the
        `working_commit`, and the last FAIL we saw before it is the
        `inducing_commit`.

        Returns a RegressionResult whose `status` field is one of:
          - REGRESSION_FOUND (optionally gated by replay; see evidence)
          - REGRESSION_REPLAY_FAILED
          - EXCEEDED_SEARCH_DEPTH (only when phase-3 stops on **probe budget**
            exhaustion, ``phase3_terminator: probe_budget_exhausted`` --
            mirrors Project A's "boundary evaluation budget exhausted")
          - FIX_VALIDATED (sandwich passed but no PASS/GOOD baseline was found
            in the configured window without hitting the probe budget --
            mirrors Project A's ``FIX_VALIDATED`` + ``no_good_found_in_window``)
          - INCONCLUSIVE_BISECT_BLOCKED
          - SKIPPED_TEST_FAILED_AT_FIX
          - SKIPPED_NO_REGRESSION_AT_PARENT
          - SKIPPED_NO_PARENT
          - LIKELY_REGRESSION_FIX (only when triage_only=True; means the
            sandwich confirmed but the deep walk hasn't run yet)

        ``triage_only=True`` short-circuits after the sandwich (fix +
        parent) probes. Use this when you want to cheaply filter a large
        candidate set to "real regressions worth deep-searching" without
        paying phase-3 walk costs upfront. Reference-hint short-circuits
        still apply (a confirmed hint returns REGRESSION_FOUND straight
        away; useful for when triage and deep are happening on different
        worker pools).
        """
        signal_name = self._signal_name(signal)
        fixing_commit = candidate.commit_hash
        parent_commit = candidate.parent_hash
        fix_test_paths = self._overlay_paths_for_localization(signal, fixing_commit)
        use_bisect = RegressionSearch._effective_use_bisect(self.profile)

        timeline: Dict[str, float] = {}
        t_wall0 = time.perf_counter()

        sandwich_n = RegressionSearch._sandwich_trials(self.profile)
        sand_pol = RegressionSearch._sandwich_policy(self.profile)

        lineage_info: Dict[str, Any] = {}
        if RegressionSearch._record_lineage(self.profile):
            fps = self.repo.parent_hashes(fixing_commit)
            lineage_info["lineage"] = {
                "fix_commit_parents": fps,
                "merge_commit": len(fps) > 1,
                "traversal": "first_parent_only",
                "note": "Localization walks first-parent ancestry only.",
            }

        # 1. PASS at fixing commit -- optional sandwich trials.
        # Sub-step timings stamped into result.metadata so JSONL consumers see
        # the same breakdown they get from phase3 probes (Payhorizon #3b).
        # Cache fast-path applies here too: if we already evaluated this
        # exact fix commit in a prior run, skip straight to a hit.
        fix_runs: List[SignalResult] = []
        t_a = time.perf_counter()
        # Fix-commit cache key uses the SIGNAL's own fix_test_paths -- which
        # for the fix commit is empty (we never overlay the fix's own files
        # onto themselves). Mirror what _evaluate_at_commit would compute
        # for an ancestor commit so re-runs hit the cache symmetrically.
        cache_key_fix, cached_fix = self._cache_get(
            evaluated_commit=fixing_commit,
            signal=signal,
            fix_test_paths=[],  # never cherry-picked onto itself
        )
        for _ in range(sandwich_n):
            if cached_fix is not None:
                fix_runs.append(cached_fix)
                continue
            fr = self._evaluate_signal_at_fix(
                fixing_commit=fixing_commit,
                signal=signal,
            )
            if self._eval_cache is not None and cache_key_fix is not None:
                self._eval_cache.put(cache_key_fix, fr)
                # Subsequent sandwich trials in this loop become cache hits.
                cached_fix = fr
            fix_runs.append(fr)
        timeline["sandwich_fix_seconds"] = round(time.perf_counter() - t_a, 4)

        if not trials_pass(SignalStatus.PASS, fix_runs, sand_pol):
            evid = {
                "fix_result": RegressionSearch._truncate_signal_dict(fix_runs[-1]),
                "sandwich_validation": {
                    "fix_trials": RegressionSearch._summarize_trial_signals(fix_runs),
                    "trial_policy": sand_pol,
                    "sandwich_trials": sandwich_n,
                },
                "candidate_message": candidate.message,
                "signal": signal if isinstance(signal, dict) else {"name": signal_name},
                "telemetry": {
                    "phases_seconds": dict(timeline),
                    "total_seconds": round(time.perf_counter() - t_wall0, 4),
                },
            }
            evid.update(lineage_info)
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=None,
                working_commit=None,
                signal_name=signal_name,
                status="SKIPPED_TEST_FAILED_AT_FIX",
                evidence=evid,
                fix_parent_commit=parent_commit,
            )

        if not parent_commit:
            evid = {
                "candidate_message": candidate.message,
                "signal": signal if isinstance(signal, dict) else {"name": signal_name},
                "telemetry": {
                    "phases_seconds": dict(timeline),
                    "total_seconds": round(time.perf_counter() - t_wall0, 4),
                },
            }
            evid.update(lineage_info)
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=None,
                working_commit=None,
                signal_name=signal_name,
                status="SKIPPED_NO_PARENT",
                evidence=evid,
                fix_parent_commit=parent_commit,
            )

        # 2. FAIL at parent -- optional sandwich trials. ``_evaluate_at_commit``
        # already consults the EvaluationCache for the parent commit (with
        # the fix's test files transplanted on top), so re-runs are free.
        par_runs: List[SignalResult] = []
        t_b = time.perf_counter()
        for _ in range(sandwich_n):
            par_runs.append(
                self._evaluate_at_commit(
                    evaluated_commit=parent_commit,
                    fixing_commit=fixing_commit,
                    fix_test_paths=fix_test_paths,
                    signal=signal,
                )
            )
        timeline["sandwich_parent_seconds"] = round(time.perf_counter() - t_b, 4)

        if not trials_pass(SignalStatus.FAIL, par_runs, sand_pol):
            evid = {
                "parent_result": RegressionSearch._truncate_signal_dict(par_runs[-1]),
                "fix_result": RegressionSearch._truncate_signal_dict(fix_runs[-1]),
                "sandwich_validation": {
                    "parent_trials": RegressionSearch._summarize_trial_signals(par_runs),
                    "trial_policy": sand_pol,
                    "sandwich_trials": sandwich_n,
                },
                "candidate_message": candidate.message,
                "changed_files": candidate.changed_files,
                "fix_test_paths": fix_test_paths,
                "signal": signal if isinstance(signal, dict) else {"name": signal_name},
                "telemetry": {
                    "phases_seconds": dict(timeline),
                    "total_seconds": round(time.perf_counter() - t_wall0, 4),
                },
            }
            evid.update(lineage_info)
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=None,
                working_commit=None,
                signal_name=signal_name,
                status="SKIPPED_NO_REGRESSION_AT_PARENT",
                evidence=evid,
                fix_parent_commit=parent_commit,
            )

        # Triage-only mode: sandwich confirmed (fix PASS, parent FAIL). We're
        # done. The CLI's deep-search pass will pick this candidate up later
        # for the expensive phase-3 walk. Status `LIKELY_REGRESSION_FIX` is
        # the explicit "ready for deep search" signal.
        if triage_only:
            evid: Dict[str, Any] = {
                "candidate_message": candidate.message,
                "changed_files": candidate.changed_files,
                "fix_test_paths": fix_test_paths,
                "signal": signal if isinstance(signal, dict) else {"name": signal_name},
                "fix_result": RegressionSearch._truncate_signal_dict(fix_runs[-1]),
                "parent_result": RegressionSearch._truncate_signal_dict(par_runs[-1]),
                "sandwich_validation": {
                    "fix_trials": RegressionSearch._summarize_trial_signals(fix_runs),
                    "parent_trials": RegressionSearch._summarize_trial_signals(par_runs),
                    "trial_policy": sand_pol,
                    "sandwich_trials": sandwich_n,
                },
                "telemetry": {
                    "phases_seconds": dict(timeline),
                    "total_seconds": round(time.perf_counter() - t_wall0, 4),
                    "sandwich_trials_used": sandwich_n,
                    "triage_only": True,
                },
            }
            evid.update(lineage_info)
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=None,
                working_commit=None,
                signal_name=signal_name,
                status="LIKELY_REGRESSION_FIX",
                evidence=evid,
                fix_parent_commit=parent_commit,
            )

        # Reference-hint short-circuit. If the fix commit message names the
        # regression-introducing commit explicitly ("regression in <sha>",
        # "reverts <sha>", etc.), try probing that commit directly: if its
        # parent PASSes and it FAILs we have an exact boundary in 2 probes
        # instead of bisect's ~9. On any miss (PASS at suspect, FAIL at
        # parent of suspect, INCONCLUSIVE) we fall through to bisect.
        hint_evidence: Dict[str, Any] = {}
        hint_short_circuit_result: Optional[Tuple[str, str, Dict[str, Any]]] = None
        hint_attempts: List[Dict[str, Any]] = []
        if RegressionSearch._use_reference_hints(self.profile):
            parsed = parse_reference_hints(candidate.message or "")
            hint_evidence = {"parsed_hints": parsed.to_dict()} if parsed else {}
            min_conf = RegressionSearch._hint_min_confidence(self.profile)
            t_h = time.perf_counter()
            hint_short_circuit_result = self._try_reference_hint(
                parsed=parsed,
                fixing_commit=fixing_commit,
                fix_test_paths=fix_test_paths,
                signal=signal,
                min_confidence=min_conf,
                attempts_out=hint_attempts,
            )
            timeline["reference_hint_seconds"] = round(time.perf_counter() - t_h, 4)
            if hint_short_circuit_result is not None:
                hint_evidence["matched"] = hint_short_circuit_result[2]
            elif hint_attempts:
                hint_evidence["attempts"] = list(hint_attempts)
                hint_evidence["matched"] = None

        if hint_short_circuit_result is not None:
            inducing_commit_h, working_commit_h, hint_meta = hint_short_circuit_result
            evidence: Dict[str, Any] = {
                "candidate_message": candidate.message,
                "changed_files": candidate.changed_files,
                "fix_test_paths": fix_test_paths,
                "signal": signal if isinstance(signal, dict) else {"name": signal_name},
                "fix_result": RegressionSearch._truncate_signal_dict(fix_runs[-1]),
                "parent_result": RegressionSearch._truncate_signal_dict(par_runs[-1]),
                "sandwich_validation": {
                    "fix_trials": RegressionSearch._summarize_trial_signals(fix_runs),
                    "parent_trials": RegressionSearch._summarize_trial_signals(par_runs),
                    "trial_policy": sand_pol,
                    "sandwich_trials": sandwich_n,
                },
                "telemetry": {
                    "phases_seconds": dict(timeline),
                    "total_seconds": round(time.perf_counter() - t_wall0, 4),
                    "sandwich_trials_used": sandwich_n,
                    "reference_hint": True,
                },
                "reference_hint": hint_evidence,
            }
            evidence.update(lineage_info)
            evidence["search_phase3_mode"] = "reference_hint"
            evidence["phase3_terminator"] = "reference_hint"
            evidence["phase3_steps"] = []  # no phase3 walk happened
            evidence["phase3_chain"] = []
            evidence["phase3_unique_commits_probed"] = 0
            sw = evidence.setdefault("search_window", {})
            sw["max_back_steps"] = max_back_steps
            sw["bisect_requested"] = use_bisect
            sw["short_circuited_by_reference_hint"] = True
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=inducing_commit_h,
                working_commit=working_commit_h,
                signal_name=signal_name,
                status="REGRESSION_FOUND",
                evidence=evidence,
                fix_parent_commit=parent_commit,
            )

        t_c = time.perf_counter()
        working_commit, inducing_commit, phase3_mode, probe_stats = self._phase3_walk(
            parent_commit=parent_commit,
            fixing_commit=fixing_commit,
            fix_test_paths=fix_test_paths,
            signal=signal,
            max_back_steps=max_back_steps,
            use_bisect=use_bisect,
        )
        timeline["phase3_walk_seconds"] = round(time.perf_counter() - t_c, 4)

        evidence: Dict[str, Any] = {
            "candidate_message": candidate.message,
            "changed_files": candidate.changed_files,
            "fix_test_paths": fix_test_paths,
            "signal": signal if isinstance(signal, dict) else {"name": signal_name},
            # Always include sandwich-probe evidence on REGRESSION_FOUND,
            # FIX_VALIDATED, EXCEEDED, and INCONCLUSIVE_BISECT_BLOCKED paths too.
            # SKIPPED_TEST_FAILED_AT_FIX / SKIPPED_NO_REGRESSION_AT_PARENT,
            # which made it impossible to audit *why* a sandwich confirmed a
            # regression that then exceeded depth -- maybe parent FAILed for
            # an environmental reason we should have classified as
            # INCONCLUSIVE. Truncate stdout/stderr via the same tail helper
            # used for phase3 steps so the JSONL stays a reasonable size.
            "fix_result": RegressionSearch._truncate_signal_dict(fix_runs[-1]),
            "parent_result": RegressionSearch._truncate_signal_dict(par_runs[-1]),
            "sandwich_validation": {
                "fix_trials": RegressionSearch._summarize_trial_signals(fix_runs),
                "parent_trials": RegressionSearch._summarize_trial_signals(par_runs),
                "trial_policy": sand_pol,
                "sandwich_trials": sandwich_n,
            },
            "telemetry": {
                "phases_seconds": dict(timeline),
                "total_seconds": round(time.perf_counter() - t_wall0, 4),
                "sandwich_trials_used": sandwich_n,
            },
        }
        if hint_evidence:
            evidence["reference_hint"] = hint_evidence
        evidence.update(lineage_info)
        evidence.update(probe_stats)

        sw = evidence.setdefault("search_window", {})
        sw["max_back_steps"] = max_back_steps
        sw["bisect_requested"] = use_bisect
        sw["certify_phase3_linear"] = RegressionSearch._certify_phase3_linear(self.profile)
        # Mirror the boundary-evaluations cap (if configured) onto search_window
        # so the row is self-describing without callers having to dig into
        # phase3_* keys to know what budget the search ran under.
        budget_cap = RegressionSearch._max_boundary_evaluations(self.profile)
        if budget_cap is not None:
            sw["max_boundary_evaluations"] = budget_cap

        if working_commit:
            if inducing_commit is None and parent_commit:
                inducing_commit = parent_commit

            if RegressionSearch._replay_validate_enabled(self.profile):
                assert inducing_commit is not None
                replay_ok, replay_detail = self._replay_validate_boundary(
                    fixing_commit=fixing_commit,
                    parent_commit=parent_commit,
                    inducing_commit=inducing_commit,
                    working_commit=working_commit,
                    fix_test_paths=fix_test_paths,
                    signal=signal,
                )
                evidence["replay_validation"] = replay_detail
                if not replay_ok:
                    return RegressionResult(
                        fixing_commit=fixing_commit,
                        inducing_commit=inducing_commit,
                        working_commit=working_commit,
                        signal_name=signal_name,
                        status="REGRESSION_REPLAY_FAILED",
                        evidence=evidence,
                        fix_parent_commit=parent_commit,
                    )

            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=inducing_commit,
                working_commit=working_commit,
                signal_name=signal_name,
                status="REGRESSION_FOUND",
                evidence=evidence,
                fix_parent_commit=parent_commit,
            )

        sw["phase3_primary_chain_exhausted"] = True
        terminator = probe_stats.get("phase3_terminator", "unknown")
        sw["phase3_terminator"] = terminator

        # ``inconclusive_blocked`` mode means the search literally couldn't
        # answer the question because every probe (or every bisect midpoint)
        # tripped a profile-declared inconclusive_pattern -- typically a
        # Bundler / Ruby / DB version skew between the historical commit and
        # our modern container. Surface that as its own status so users don't
        # confuse it with "bug is older than max_back_steps." ``EXCEEDED`` is
        # strictly for probe-budget exhaustion; ``FIX_VALIDATED`` is for
        # "sandwich ok but no PASS in window" (project A naming).
        if phase3_mode == "inconclusive_blocked":
            return RegressionResult(
                fixing_commit=fixing_commit,
                inducing_commit=None,
                working_commit=None,
                signal_name=signal_name,
                status="INCONCLUSIVE_BISECT_BLOCKED",
                evidence=evidence,
                fix_parent_commit=parent_commit,
            )

        terminal_status = RegressionSearch._terminal_status_after_phase3(terminator)
        if terminal_status == "EXCEEDED_SEARCH_DEPTH":
            evidence["search_terminator"] = "probe_budget_exhausted"
        else:
            evidence["search_terminator"] = "no_good_found_in_window"

        return RegressionResult(
            fixing_commit=fixing_commit,
            inducing_commit=None,
            working_commit=None,
            signal_name=signal_name,
            status=terminal_status,
            evidence=evidence,
            fix_parent_commit=parent_commit,
        )
