"""Tests for the two-phase candidate pipeline.

We mock triage_fn / deep_fn / signal_for so the tests exercise the
*orchestration* (which work happens in which phase, in which order) and
not any real probe.
"""

import threading
import time
from unittest.mock import MagicMock

import pytest

from payhorizon.core.base.models import (
    CandidateFix,
    RegressionResult,
)
from payhorizon.core.mining.scan_pipeline import (
    CandidatePipeline,
    PipelineConfig,
    PipelineEvent,
)


def _candidate(sha: str) -> CandidateFix:
    return CandidateFix(
        commit_hash=sha,
        parent_hash=f"{sha}-parent",
        message="x",
        changed_files=[f"spec/{sha}_spec.rb"],
    )


def _triage_result(commit, status="LIKELY_REGRESSION_FIX"):
    return RegressionResult(
        fixing_commit=commit,
        inducing_commit=None,
        working_commit=None,
        signal_name="changed_tests",
        status=status,
        evidence={},
    )


def _deep_result(commit, status="REGRESSION_FOUND"):
    return RegressionResult(
        fixing_commit=commit,
        inducing_commit=f"{commit}-induce",
        working_commit=f"{commit}-work",
        signal_name="changed_tests",
        status=status,
        evidence={"signal": {"test_files": [f"spec/{commit}_spec.rb"]}},
    )


# ---------------------------------------------------------------------------
# PipelineConfig
# ---------------------------------------------------------------------------


def test_pipeline_config_defaults_to_single_pass():
    cfg = PipelineConfig.from_profile({})
    assert cfg.pipeline == "single_pass"
    assert cfg.triage_workers == 1
    assert cfg.deep_workers == 1
    assert cfg.parallel is False


def test_pipeline_config_reads_mining_block():
    cfg = PipelineConfig.from_profile({
        "mining": {"pipeline": "triage_deep", "triage_workers": 4, "deep_workers": 2},
    })
    assert cfg.pipeline == "triage_deep"
    assert cfg.triage_workers == 4
    assert cfg.deep_workers == 2
    assert cfg.parallel is True


def test_pipeline_config_clamps_workers_to_minimum_one():
    cfg = PipelineConfig.from_profile({"mining": {"triage_workers": 0, "deep_workers": -3}})
    assert cfg.triage_workers == 1
    assert cfg.deep_workers == 1


# ---------------------------------------------------------------------------
# Single-pass pipeline (legacy)
# ---------------------------------------------------------------------------


def test_single_pass_runs_each_candidate_once_through_deep_fn_only():
    triage = MagicMock()
    deep = MagicMock(side_effect=lambda c, s: _deep_result(c.commit_hash))

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="single_pass"),
        triage_fn=triage,
        deep_fn=deep,
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    results = pipeline.run([_candidate("a"), _candidate("b")])

    assert len(results) == 2
    assert deep.call_count == 2
    assert triage.call_count == 0  # triage skipped entirely in single_pass


def test_single_pass_skip_when_signal_for_returns_none():
    triage = MagicMock()
    deep = MagicMock()

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="single_pass"),
        triage_fn=triage,
        deep_fn=deep,
        signal_for=lambda c: None,
    )
    results = pipeline.run([_candidate("a")])

    assert results[0].status == "SKIPPED_NO_CHANGED_TESTS"
    deep.assert_not_called()


# ---------------------------------------------------------------------------
# Triage->Deep pipeline
# ---------------------------------------------------------------------------


def test_triage_deep_runs_triage_first_then_deep_for_likely_only():
    """Two candidates: one passes triage (LIKELY_REGRESSION_FIX), one is
    SKIPPED_NO_REGRESSION_AT_PARENT in triage. Deep should run only for
    the LIKELY one."""
    deep_calls = []

    def triage(c, s):
        if c.commit_hash == "a":
            return _triage_result("a", "LIKELY_REGRESSION_FIX")
        return _triage_result("b", "SKIPPED_NO_REGRESSION_AT_PARENT")

    def deep(c, s):
        deep_calls.append(c.commit_hash)
        return _deep_result(c.commit_hash)

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep"),
        triage_fn=triage,
        deep_fn=deep,
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    results = pipeline.run([_candidate("a"), _candidate("b")])

    assert deep_calls == ["a"]
    statuses = [r.status for r in results]
    # Order preserved (a then b).
    assert statuses == ["REGRESSION_FOUND", "SKIPPED_NO_REGRESSION_AT_PARENT"]


def test_triage_deep_skips_deep_when_no_likely_candidates():
    """Every candidate fails triage -> deep is never called."""
    deep = MagicMock()

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep"),
        triage_fn=lambda c, s: _triage_result(c.commit_hash, "SKIPPED_TEST_FAILED_AT_FIX"),
        deep_fn=deep,
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    pipeline.run([_candidate("a"), _candidate("b")])
    deep.assert_not_called()


def test_triage_deep_preserves_candidate_order_in_results():
    """Even when triage runs in parallel and finishes out of order, the
    final result list must be in submission order so JSONL output is
    deterministic for a given candidate set."""
    triage_durations = {"a": 0.05, "b": 0.01, "c": 0.03}

    def triage(c, s):
        time.sleep(triage_durations[c.commit_hash])
        return _triage_result(c.commit_hash, "LIKELY_REGRESSION_FIX")

    def deep(c, s):
        return _deep_result(c.commit_hash)

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep", triage_workers=3, deep_workers=3),
        triage_fn=triage,
        deep_fn=deep,
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    results = pipeline.run([_candidate("a"), _candidate("b"), _candidate("c")])
    assert [r.fixing_commit for r in results] == ["a", "b", "c"]


def test_pipeline_emits_events_for_each_phase_completion():
    events: list[PipelineEvent] = []

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep"),
        triage_fn=lambda c, s: _triage_result(c.commit_hash, "LIKELY_REGRESSION_FIX"),
        deep_fn=lambda c, s: _deep_result(c.commit_hash),
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
        emit=events.append,
    )
    pipeline.run([_candidate("a")])

    completed = [e for e in events if e.stage == "completed"]
    phases = [e.phase for e in completed]
    assert "triage" in phases
    assert "deep" in phases
    started = [e for e in events if e.stage == "started"]
    assert len(started) == 2  # one for triage, one for deep


def test_pipeline_handles_exception_in_triage_gracefully():
    """A triage exception must not kill the whole pipeline; the candidate
    gets a PIPELINE_ERROR result and the others continue."""
    def triage(c, s):
        if c.commit_hash == "boom":
            raise RuntimeError("kaboom")
        return _triage_result(c.commit_hash, "LIKELY_REGRESSION_FIX")

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep"),
        triage_fn=triage,
        deep_fn=lambda c, s: _deep_result(c.commit_hash),
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    results = pipeline.run([_candidate("ok"), _candidate("boom"), _candidate("ok2")])
    statuses = {r.fixing_commit: r.status for r in results}
    assert statuses["boom"] == "PIPELINE_ERROR"
    assert statuses["ok"] == "REGRESSION_FOUND"
    assert statuses["ok2"] == "REGRESSION_FOUND"


def test_parallel_triage_actually_runs_in_parallel():
    """Probe N triage tasks each sleeping 100ms with workers=N. Wall time
    should be < N*100ms (i.e. the pool is honoured, not silently serialized)."""
    n = 4
    sleep_per = 0.1

    def triage(c, s):
        time.sleep(sleep_per)
        return _triage_result(c.commit_hash, "SKIPPED_TEST_FAILED_AT_FIX")

    pipeline = CandidatePipeline(
        PipelineConfig(pipeline="triage_deep", triage_workers=n),
        triage_fn=triage,
        deep_fn=lambda c, s: _deep_result(c.commit_hash),
        signal_for=lambda c: {"name": "x", "command": "y", "test_files": ["z"]},
    )
    t0 = time.perf_counter()
    pipeline.run([_candidate(f"c{i}") for i in range(n)])
    elapsed = time.perf_counter() - t0
    # Sequential would be n * sleep_per = 0.4s. Parallel should be ~sleep_per.
    # Generous bound for slow CI: must be < 60% of sequential time.
    assert elapsed < (n * sleep_per) * 0.6, f"pipeline appears serial: {elapsed:.3f}s"
