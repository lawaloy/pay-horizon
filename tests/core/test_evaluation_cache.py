"""Tests for EvaluationCache: persistence, key derivation, and ResultSearch wiring.

The unit tests stay in-process: we drive the cache directly with synthetic
``SignalResult`` snapshots, then assert that:
  - identical inputs collide on the same key (cache hit)
  - any change to a keyed input forces a miss
  - JSON file is written, re-loadable, and survives the process
  - corrupt / wrong-version files degrade gracefully (silent treat-as-miss)
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.mining.evaluation_cache import (
    CACHE_FORMAT_VERSION,
    EvaluationCache,
    make_cache_key,
)
from payhorizon.core.base.models import (
    CandidateFix,
    SignalResult,
    SignalStatus,
)
from payhorizon.core.mining.regression_search import RegressionSearch


def _result(status=SignalStatus.PASS, commit="abc123", duration=12.34):
    return SignalResult(
        status=status,
        commit_hash=commit,
        signal_name="changed_tests",
        command="bundle exec rspec spec/foo_spec.rb",
        exit_code=0 if status == SignalStatus.PASS else 1,
        stdout="ok",
        stderr="",
        duration_seconds=duration,
        metadata={"step_seconds": {"checkout": 0.1, "recovery": 0.2, "signal": 12.04}},
    )


def _profile():
    return {
        "runtime": {
            "type": "docker",
            "container": "payhorizon-mastodon-runtime",
            "workspace_path": "/workspace",
            "command_timeout_seconds": 600,
        },
        "env": {"RAILS_ENV": "test"},
        "classification": {
            "good_exit_codes": [0],
            "bad_exit_codes": [1],
            "inconclusive_patterns": ["Bundler::RubyVersionMismatch"],
        },
    }


# ---------------------------------------------------------------------------
# make_cache_key
# ---------------------------------------------------------------------------


def test_cache_key_is_stable_for_identical_inputs():
    profile = _profile()
    k1 = make_cache_key(
        repo_path="/repo",
        commit_hash="abc",
        signal_name="changed_tests",
        signal_command="bundle exec rspec spec/foo_spec.rb",
        profile=profile,
        fix_test_paths=["spec/foo_spec.rb"],
    )
    k2 = make_cache_key(
        repo_path="/repo",
        commit_hash="abc",
        signal_name="changed_tests",
        signal_command="bundle exec rspec spec/foo_spec.rb",
        profile=profile,
        fix_test_paths=["spec/foo_spec.rb"],
    )
    assert k1 == k2
    assert len(k1) == 64  # sha256 hex


def test_cache_key_differs_when_commit_changes():
    p = _profile()
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t", signal_command="rspec", profile=p
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="def", signal_name="t", signal_command="rspec", profile=p
    )
    assert k1 != k2


def test_cache_key_differs_when_multi_ruby_config_changes():
    base = _profile()
    multi = {
        **base,
        "runtime": {
            **base["runtime"],
            "multi_ruby": {"enabled": True, "known_versions": ["3.3.7", "4.0.2"]},
        },
    }
    k1 = make_cache_key(
        repo_path="/repo",
        commit_hash="abc",
        signal_name="changed_tests",
        signal_command="bundle exec rspec spec/foo_spec.rb",
        profile=base,
        fix_test_paths=["spec/foo_spec.rb"],
    )
    k2 = make_cache_key(
        repo_path="/repo",
        commit_hash="abc",
        signal_name="changed_tests",
        signal_command="bundle exec rspec spec/foo_spec.rb",
        profile=multi,
        fix_test_paths=["spec/foo_spec.rb"],
    )
    assert k1 != k2


def test_cache_key_differs_when_signal_command_changes():
    p = _profile()
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="bundle exec rspec spec/foo_spec.rb", profile=p,
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="bundle exec rspec spec/bar_spec.rb", profile=p,
    )
    assert k1 != k2


def test_cache_key_differs_when_inconclusive_patterns_change():
    """A new pattern would re-classify a previously-FAIL probe as INCONCLUSIVE,
    so the cached row is no longer a valid answer for the new question."""
    p1 = _profile()
    p2 = _profile()
    p2["classification"]["inconclusive_patterns"].append("PG::ConnectionBad")
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p1,
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p2,
    )
    assert k1 != k2


def test_cache_key_differs_when_adapter_builtin_patterns_change():
    """The adapter's built-in inconclusive patterns (e.g. RailsAdapter
    adding a new Bundler error marker) must be folded into the cache key.
    Otherwise, after the adapter learns a new pattern, we would serve
    cached FAIL rows for outputs that the current classifier would now
    correctly mark INCONCLUSIVE -- the exact stale-classification failure
    that produced the Bundler::RubyVersionMismatch FAIL at depth 500 in
    older outputs/rails/mastodon/changed_tests.jsonl.
    """
    profile = _profile()
    # Baseline: no adapter builtins
    k0 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=profile,
        adapter_builtin_patterns=[],
    )
    # Simulating adapter rev that adds built-in patterns
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=profile,
        adapter_builtin_patterns=["Bundler::GemNotFound", "PG::ConnectionBad"],
    )
    assert k0 != k1, (
        "Adding adapter built-in patterns must invalidate old cache rows."
    )
    # Same set in different order must produce the same key (sorted before hash)
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=profile,
        adapter_builtin_patterns=["PG::ConnectionBad", "Bundler::GemNotFound"],
    )
    assert k1 == k2, "Built-in pattern ordering must not affect the cache key."


def test_cache_key_dedupes_profile_and_adapter_builtin_overlap():
    """If a profile lists a pattern that the adapter ALSO ships as a
    built-in (common during migration), we should produce the same key as
    listing it only once -- otherwise every profile would get a different
    key than an equivalent profile that relies on the adapter default.
    """
    base = _profile()
    base["classification"]["inconclusive_patterns"] = ["Bundler::RubyVersionMismatch"]
    # Scenario A: profile owns the pattern, adapter has no builtins
    kA = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=base,
        adapter_builtin_patterns=[],
    )
    # Scenario B: profile AND adapter both list the same pattern
    kB = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=base,
        adapter_builtin_patterns=["Bundler::RubyVersionMismatch"],
    )
    # Scenario C: different casing in adapter builtin (classifier matches
    # case-insensitively so the key should dedupe these too)
    kC = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=base,
        adapter_builtin_patterns=["bundler::rubyversionmismatch"],
    )
    assert kA == kB == kC, (
        "Overlapping profile/adapter patterns must be de-duplicated in the key."
    )


def test_cache_key_partitions_by_signal_kind():
    """A heuristic ``generated_source_check`` signal MUST never share a
    cache slot with a test-based signal even if their name+command happen
    to collide. The historical bug: a frontend candidate's heuristic
    signal was once routed through ``adapter.evaluate`` (before the
    dispatcher existed) and got cached as ``INCONCLUSIVE_AMBIGUOUS_EXIT``.
    After we wired the dispatcher correctly, re-runs kept serving that
    bogus row instead of running the heuristic. Keying by ``signal_kind``
    quarantines the bad rows so honest answers can be cached afresh.
    """
    profile = _profile()
    k_command = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="cmd", profile=profile,
        signal_kind="command",
    )
    k_heuristic = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="cmd", profile=profile,
        signal_kind="generated_source_check",
    )
    assert k_command != k_heuristic, (
        "Heuristic and command signals must occupy disjoint cache slots."
    )


def test_cache_key_changes_with_source_checks_content():
    """Changing the markers in a heuristic signal's ``source_checks``
    must invalidate the cache row -- otherwise an updated marker set
    (e.g. a smarter auto-suggester) would keep returning answers based
    on the old markers."""
    profile = _profile()
    k_a = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="cmd", profile=profile,
        signal_kind="generated_source_check",
        signal_extra={"source_checks": [{"path": "x.ts", "markers": ["m1"]}]},
    )
    k_b = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="cmd", profile=profile,
        signal_kind="generated_source_check",
        signal_extra={"source_checks": [{"path": "x.ts", "markers": ["m2"]}]},
    )
    k_c = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="cmd", profile=profile,
        signal_kind="generated_source_check",
        signal_extra={"source_checks": [{"path": "y.ts", "markers": ["m1"]}]},
    )
    assert k_a != k_b
    assert k_a != k_c
    assert k_b != k_c


def test_cache_key_differs_when_runtime_container_changes():
    p1 = _profile()
    p2 = _profile()
    p2["runtime"]["container"] = "payhorizon-something-else"
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p1,
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p2,
    )
    assert k1 != k2


def test_cache_key_invariant_to_cosmetic_runtime_fields():
    """Cosmetic fields (framework name, prewarm flag, telemetry options)
    must NOT change the key -- otherwise turning telemetry on/off would
    invalidate every cached row for no reason.
    """
    p1 = _profile()
    p2 = _profile()
    p2["runtime"]["framework"] = "rails-extra-cosmetic-name"
    p2["runtime"]["prewarm_rails"] = True
    p2["runtime"]["auto_generate_secrets"] = [{"name": "FOO", "bytes": 16}]
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p1,
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t",
        signal_command="rspec", profile=p2,
    )
    assert k1 == k2


def test_cache_key_invariant_to_test_paths_order():
    """Identical sets in different order must collide -- otherwise a
    re-run that happens to glob in a different order would miss every row.
    """
    p = _profile()
    k1 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t", signal_command="rspec", profile=p,
        fix_test_paths=["a.rb", "b.rb", "c.rb"],
    )
    k2 = make_cache_key(
        repo_path="/repo", commit_hash="abc", signal_name="t", signal_command="rspec", profile=p,
        fix_test_paths=["c.rb", "a.rb", "b.rb"],
    )
    assert k1 == k2


# ---------------------------------------------------------------------------
# EvaluationCache get/put
# ---------------------------------------------------------------------------


def test_cache_get_miss_increments_misses(tmp_path):
    cache = EvaluationCache(tmp_path / "cache.json")
    assert cache.get("nonexistent") is None
    assert cache.stats["misses"] == 1
    assert cache.stats["hits"] == 0


def test_cache_put_then_get_hits(tmp_path):
    cache = EvaluationCache(tmp_path / "cache.json")
    result = _result()
    cache.put("k1", result)
    fetched = cache.get("k1")
    assert fetched is not None
    assert fetched.status == result.status
    assert fetched.commit_hash == result.commit_hash
    assert fetched.metadata["cache_hit"] is True
    assert fetched.metadata["cache_key"] == "k1"
    # Original metadata preserved.
    assert fetched.metadata["step_seconds"]["signal"] == pytest.approx(12.04)


def test_cache_persists_across_instances(tmp_path):
    path = tmp_path / "cache.json"
    c1 = EvaluationCache(path)
    c1.put("k1", _result())
    assert path.is_file()

    c2 = EvaluationCache(path)
    fetched = c2.get("k1")
    assert fetched is not None
    assert fetched.status == SignalStatus.PASS


def test_cache_corrupt_file_treats_as_empty(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text("not-json{")
    cache = EvaluationCache(path)
    assert cache.get("anything") is None
    # Putting still works -- cache rebuilds the file cleanly.
    cache.put("k1", _result())
    assert EvaluationCache(path).get("k1") is not None


def test_cache_wrong_version_treats_as_empty(tmp_path):
    path = tmp_path / "cache.json"
    import json
    path.write_text(json.dumps({"format_version": CACHE_FORMAT_VERSION + 99, "entries": {"k1": {}}}))
    cache = EvaluationCache(path)
    assert cache.get("k1") is None


def test_cache_corrupt_entry_drops_silently(tmp_path):
    path = tmp_path / "cache.json"
    import json
    path.write_text(json.dumps({
        "format_version": CACHE_FORMAT_VERSION,
        "entries": {
            "k1": {"signal_result": {"status": "BOGUS_STATUS"}},  # invalid status
        },
    }))
    cache = EvaluationCache(path)
    assert cache.get("k1") is None
    # Cache evicted the corrupt row instead of raising.
    assert len(cache) == 0


def test_cache_disabled_when_path_is_none(tmp_path):
    """Pass path=None to keep the cache fully in-memory (no disk writes)."""
    cache = EvaluationCache(path=None)
    cache.put("k1", _result())
    fetched = cache.get("k1")
    assert fetched is not None
    assert cache.path is None


# ---------------------------------------------------------------------------
# RegressionSearch x EvaluationCache integration
# ---------------------------------------------------------------------------


def _build_search_with_cache(tmp_path, eval_side_effect):
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": "ggp01", "ggp01": None}.get(c)

    adapter = MagicMock()
    adapter.evaluate.side_effect = eval_side_effect
    adapter.recovery_prepare = MagicMock()

    cache = EvaluationCache(tmp_path / "cache.json")
    profile = {
        "runtime": {"type": "docker", "container": "x", "workspace_path": "/workspace"},
        "env": {},
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
        "search": {"use_bisect": False},
    }
    return RegressionSearch(repo, adapter, profile, evaluation_cache=cache), repo, adapter, cache


def test_regression_search_uses_cache_on_second_call(tmp_path):
    """Two scans with identical inputs -- the second scan must hit the cache
    for every probe and avoid invoking adapter.evaluate.
    """
    call_count = {"n": 0}

    def evaluate(repo_path, commit_hash, signal, profile):
        call_count["n"] += 1
        return _result(SignalStatus.PASS if commit_hash == "fix01" else SignalStatus.FAIL,
                       commit=commit_hash)

    search, repo, adapter, cache = _build_search_with_cache(tmp_path, evaluate)
    candidate = CandidateFix(commit_hash="fix01", parent_hash="par01",
                             message="fix bug", changed_files=["spec/x_spec.rb"])
    signal = {
        "name": "changed_tests",
        "command": "bundle exec rspec spec/x_spec.rb",
        "test_files": ["spec/x_spec.rb"],
    }

    out1 = search.localize_regression(candidate, signal, max_back_steps=2)
    first_pass_count = call_count["n"]
    assert out1.status in {"REGRESSION_FOUND", "EXCEEDED_SEARCH_DEPTH", "FIX_VALIDATED",
                           "INCONCLUSIVE_BISECT_BLOCKED"}

    # Second run with the SAME search instance: cache should serve every probe.
    out2 = search.localize_regression(candidate, signal, max_back_steps=2)
    assert call_count["n"] == first_pass_count, (
        f"adapter.evaluate was called {call_count['n']-first_pass_count} extra "
        "times on the second scan -- cache miss. Expected zero new calls."
    )

    # Stats reflect the activity.
    stats = cache.stats
    assert stats["hits"] >= 1
    assert stats["stores"] == first_pass_count


def test_regression_search_caches_across_processes(tmp_path):
    """A second RegressionSearch instance loading the same on-disk cache
    must reuse the first's stored probe results (mirrors a CLI re-run).
    """
    call_count = {"n": 0}

    def evaluate(repo_path, commit_hash, signal, profile):
        call_count["n"] += 1
        return _result(SignalStatus.PASS if commit_hash == "fix01" else SignalStatus.FAIL,
                       commit=commit_hash)

    search1, repo, adapter, cache1 = _build_search_with_cache(tmp_path, evaluate)
    candidate = CandidateFix(commit_hash="fix01", parent_hash="par01",
                             message="fix bug", changed_files=["spec/x_spec.rb"])
    signal = {
        "name": "changed_tests",
        "command": "bundle exec rspec spec/x_spec.rb",
        "test_files": ["spec/x_spec.rb"],
    }
    search1.localize_regression(candidate, signal, max_back_steps=2)
    first = call_count["n"]

    # Fresh instance, same on-disk cache file.
    search2, repo2, adapter2, cache2 = _build_search_with_cache(tmp_path, evaluate)
    search2.localize_regression(candidate, signal, max_back_steps=2)
    assert call_count["n"] == first
    assert cache2.stats["hits"] >= 1
