"""Two-phase candidate pipeline: triage then deep, with optional parallelism.

The legacy scan loop runs each candidate end-to-end (sandwich → walk) before
moving on. That's fine for tiny candidate sets, but makes feedback latency
proportional to the *slowest* candidate in the queue: a long EXCEEDED walk
on candidate #1 blocks candidates #2..N from being even *triaged*.

This module splits the work into:

  - **Triage**: cheap probes (fix + parent sandwich, with reference-hint
    short-circuits). Sub-second to a few minutes per candidate. Output is
    one of:
        ``REGRESSION_FOUND`` (hint short-circuited) / ``LIKELY_REGRESSION_FIX``
        (sandwich confirmed; needs deep) / a SKIPPED status (we already
        know the answer; no deep needed).
  - **Deep search**: phase-3 walk for the LIKELY_REGRESSION_FIX subset.
    Expensive (10-30 min on Mastodon). Runs only on confirmed regressions
    so the wall time isn't wasted on unrelated bug fixes.

Each phase has its own ThreadPoolExecutor with configurable concurrency.
Defaults are 1/1 (sequential, identical to legacy behaviour). The pool
work units are independent ``RegressionSearch`` calls; the caller is
responsible for ensuring the search is thread-safe -- which currently
means ``search.isolated_workspaces: true`` in the profile so probes
don't stomp the main checkout.

Results are streamed to the caller's writer in the order they complete
(NOT submission order). For deterministic JSONL output, run with
triage_workers=deep_workers=1.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..base.models import CandidateFix, RegressionResult


@dataclass
class PipelineConfig:
    """Tunables for the two-phase pipeline.

    ``triage_workers`` and ``deep_workers`` are the parallelism levels.
    Anything > 1 requires ``search.isolated_workspaces: true`` in the
    profile or workers will corrupt each other's checkout state.

    ``pipeline`` is the mode selector:
      - ``"triage_deep"`` (recommended): explicit two-phase pipeline.
      - ``"single_pass"`` (default for back-compat): legacy single
        ``localize_regression`` call per candidate.
    """

    pipeline: str = "single_pass"
    triage_workers: int = 1
    deep_workers: int = 1
    require_isolated_for_parallel: bool = True

    @classmethod
    def from_profile(cls, profile: Dict[str, Any]) -> "PipelineConfig":
        mining = profile.get("mining") or {}
        return cls(
            pipeline=str(mining.get("pipeline", "single_pass")),
            triage_workers=max(1, int(mining.get("triage_workers", 1))),
            deep_workers=max(1, int(mining.get("deep_workers", 1))),
        )

    @property
    def parallel(self) -> bool:
        return max(self.triage_workers, self.deep_workers) > 1


@dataclass
class PipelineEvent:
    """One streamed update from the pipeline.

    ``phase`` is "triage" or "deep". ``stage`` is "started", "completed",
    or "failed". ``result`` carries the RegressionResult on completion.
    """

    phase: str
    stage: str
    candidate: CandidateFix
    index: int
    total: int
    result: Optional[RegressionResult] = None
    error: Optional[str] = None
    duration_seconds: float = 0.0


class CandidatePipeline:
    """Drives the triage / deep two-phase candidate pipeline.

    ``triage_fn(candidate, signal)`` and ``deep_fn(candidate, signal)``
    are caller-supplied closures that perform one probe each. They must
    be thread-safe (typically via per-call ``RegressionSearch`` invocation
    on a shared search instance using ``isolated_workspaces``).

    ``signal_for(candidate)`` builds the per-candidate signal dict (paths,
    command). Separated so the pipeline can compute it once per candidate
    instead of twice (triage + deep).
    """

    def __init__(
        self,
        config: PipelineConfig,
        *,
        triage_fn: Callable[[CandidateFix, Dict[str, Any]], RegressionResult],
        deep_fn: Callable[[CandidateFix, Dict[str, Any]], RegressionResult],
        signal_for: Callable[[CandidateFix], Optional[Dict[str, Any]]],
        emit: Optional[Callable[[PipelineEvent], None]] = None,
    ):
        self.config = config
        self._triage_fn = triage_fn
        self._deep_fn = deep_fn
        self._signal_for = signal_for
        self._emit = emit or (lambda evt: None)
        self._lock = threading.Lock()

    def run(
        self,
        candidates: List[CandidateFix],
    ) -> List[RegressionResult]:
        """Execute the configured pipeline; return all final results."""
        if self.config.pipeline == "triage_deep":
            return self._run_triage_deep(candidates)
        return self._run_single_pass(candidates)

    # ----- Pipeline strategies ---------------------------------------------

    def _run_single_pass(self, candidates: List[CandidateFix]) -> List[RegressionResult]:
        """Legacy: each candidate runs sandwich + walk in one shot."""
        results: List[RegressionResult] = []
        total = len(candidates)
        # In single-pass mode we consult triage_workers as the overall pool
        # size (we never split into deep). Sequential by default.
        pool_size = self.config.triage_workers
        if pool_size <= 1:
            for i, cand in enumerate(candidates, start=1):
                results.append(self._run_one_deep(cand, i, total))
            return results

        with ThreadPoolExecutor(max_workers=pool_size) as ex:
            futures = {
                ex.submit(self._run_one_deep, cand, i, total): cand
                for i, cand in enumerate(candidates, start=1)
            }
            for fut in as_completed(futures):
                try:
                    results.append(fut.result())
                except Exception as exc:  # pragma: no cover -- defensive
                    cand = futures[fut]
                    err = self._error_result(cand, str(exc))
                    results.append(err)
        return results

    def _run_triage_deep(self, candidates: List[CandidateFix]) -> List[RegressionResult]:
        """Two-phase: triage all, then deep-search the LIKELY_REGRESSION_FIX subset."""
        triaged: List[Tuple[CandidateFix, RegressionResult]] = []
        total = len(candidates)

        if self.config.triage_workers <= 1:
            for i, cand in enumerate(candidates, start=1):
                triaged.append((cand, self._run_one_triage(cand, i, total)))
        else:
            with ThreadPoolExecutor(max_workers=self.config.triage_workers) as ex:
                future_to_cand: Dict[Future, Tuple[CandidateFix, int]] = {
                    ex.submit(self._run_one_triage, cand, i, total): (cand, i)
                    for i, cand in enumerate(candidates, start=1)
                }
                for fut in as_completed(future_to_cand):
                    cand, _ = future_to_cand[fut]
                    try:
                        triaged.append((cand, fut.result()))
                    except Exception as exc:  # pragma: no cover -- defensive
                        triaged.append((cand, self._error_result(cand, str(exc))))

        # Triaged in completion order; sort back to submission order so the
        # downstream JSONL is deterministic for a given candidate set.
        # (Submission order matches `candidates` list order.)
        cand_index = {id(c): i for i, c in enumerate(candidates)}
        triaged.sort(key=lambda pair: cand_index.get(id(pair[0]), 0))

        # Pull deep-eligible candidates out and queue them for phase 2.
        deep_queue: List[Tuple[CandidateFix, RegressionResult]] = [
            pair for pair in triaged if pair[1].status == "LIKELY_REGRESSION_FIX"
        ]
        immediate_results: List[Tuple[CandidateFix, RegressionResult]] = [
            pair for pair in triaged if pair[1].status != "LIKELY_REGRESSION_FIX"
        ]

        if not deep_queue:
            return [r for _, r in immediate_results]

        deep_total = len(deep_queue)
        deep_results: Dict[int, RegressionResult] = {}
        if self.config.deep_workers <= 1:
            for i, (cand, _triage_result) in enumerate(deep_queue, start=1):
                deep_results[id(cand)] = self._run_one_deep(cand, i, deep_total, phase="deep")
        else:
            with ThreadPoolExecutor(max_workers=self.config.deep_workers) as ex:
                future_to_cand: Dict[Future, CandidateFix] = {
                    ex.submit(self._run_one_deep, cand, i, deep_total, phase="deep"): cand
                    for i, (cand, _) in enumerate(deep_queue, start=1)
                }
                for fut in as_completed(future_to_cand):
                    cand = future_to_cand[fut]
                    try:
                        deep_results[id(cand)] = fut.result()
                    except Exception as exc:  # pragma: no cover -- defensive
                        deep_results[id(cand)] = self._error_result(cand, str(exc))

        # Stitch deep results into the triage list, preserving original order.
        final: List[RegressionResult] = []
        for cand, triage_result in triaged:
            if id(cand) in deep_results:
                final.append(deep_results[id(cand)])
            else:
                final.append(triage_result)
        return final

    # ----- One unit of work ------------------------------------------------

    def _run_one_triage(
        self,
        candidate: CandidateFix,
        index: int,
        total: int,
    ) -> RegressionResult:
        signal = self._signal_for(candidate)
        if signal is None:
            return self._skip_no_signal(candidate)
        evt = PipelineEvent(phase="triage", stage="started",
                            candidate=candidate, index=index, total=total)
        self._emit(evt)
        t0 = time.perf_counter()
        try:
            result = self._triage_fn(candidate, signal)
        except Exception as exc:
            err = self._error_result(candidate, str(exc))
            self._emit(PipelineEvent(phase="triage", stage="failed",
                                     candidate=candidate, index=index, total=total,
                                     error=str(exc),
                                     duration_seconds=round(time.perf_counter() - t0, 4)))
            return err
        self._emit(PipelineEvent(phase="triage", stage="completed",
                                 candidate=candidate, index=index, total=total,
                                 result=result,
                                 duration_seconds=round(time.perf_counter() - t0, 4)))
        return result

    def _run_one_deep(
        self,
        candidate: CandidateFix,
        index: int,
        total: int,
        *,
        phase: str = "single_pass",
    ) -> RegressionResult:
        signal = self._signal_for(candidate)
        if signal is None:
            return self._skip_no_signal(candidate)
        evt = PipelineEvent(phase=phase, stage="started",
                            candidate=candidate, index=index, total=total)
        self._emit(evt)
        t0 = time.perf_counter()
        try:
            result = self._deep_fn(candidate, signal)
        except Exception as exc:
            err = self._error_result(candidate, str(exc))
            self._emit(PipelineEvent(phase=phase, stage="failed",
                                     candidate=candidate, index=index, total=total,
                                     error=str(exc),
                                     duration_seconds=round(time.perf_counter() - t0, 4)))
            return err
        self._emit(PipelineEvent(phase=phase, stage="completed",
                                 candidate=candidate, index=index, total=total,
                                 result=result,
                                 duration_seconds=round(time.perf_counter() - t0, 4)))
        return result

    @staticmethod
    def _skip_no_signal(candidate: CandidateFix) -> RegressionResult:
        return RegressionResult(
            fixing_commit=candidate.commit_hash,
            inducing_commit=None,
            working_commit=None,
            signal_name="changed_tests",
            status="SKIPPED_NO_CHANGED_TESTS",
            evidence={
                "candidate_message": candidate.message,
                "changed_files": candidate.changed_files,
                "reason": "test_selector returned no test files for this candidate",
            },
            fix_parent_commit=candidate.parent_hash,
        )

    @staticmethod
    def _error_result(candidate: CandidateFix, message: str) -> RegressionResult:
        return RegressionResult(
            fixing_commit=candidate.commit_hash,
            inducing_commit=None,
            working_commit=None,
            signal_name="changed_tests",
            status="PIPELINE_ERROR",
            evidence={
                "candidate_message": candidate.message,
                "changed_files": candidate.changed_files,
                "error": message,
            },
            fix_parent_commit=candidate.parent_hash,
        )
