"""Tests for RegressionSearch.

We mock the GitRepository and ProjectAdapter so each test exercises the
*algorithm* (which checkout/restore calls happen, in which order, with
which arguments) rather than git or any real signal command.
"""

from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

from payhorizon.core.vcs.git_repository import TransplantReport
from payhorizon.core.base.models import (
    CandidateFix,
    SignalResult,
    SignalStatus,
)
from payhorizon.core.mining.regression_search import RegressionSearch


def _empty_transplant():
    return TransplantReport()


def _transplant_all(paths):
    rep = TransplantReport()
    rep.copied = list(paths)
    return rep


def _candidate(commit="fix01", parent="par01", changed=("spec/foo_spec.rb",)):
    return CandidateFix(
        commit_hash=commit,
        parent_hash=parent,
        message="fix bug in foo",
        changed_files=list(changed),
    )


def _signal(test_files=("spec/foo_spec.rb",)):
    """Mirror the canonical (batched) signal shape produced by cli.py:
    one signal per candidate, with a list of test files."""
    test_files = list(test_files)
    return {
        "name": "changed_tests",
        "command": "bundle exec rspec " + " ".join(test_files),
        "test_files": test_files,
    }


def _legacy_signal(test_file="spec/foo_spec.rb"):
    """Old shape (single `test_file`). Still supported by the search; kept
    here so backwards-compat tests can lock the behaviour in place."""
    return {
        "name": f"changed_test:{test_file}",
        "command": f"bundle exec rspec {test_file}",
        "test_file": test_file,
    }


def _result(status: SignalStatus, commit: str = "x") -> SignalResult:
    return SignalResult(
        status=status,
        commit_hash=commit,
        signal_name="s",
        command="c",
        exit_code=0 if status == SignalStatus.PASS else 1,
    )


def _build(repo_mock=None, adapter_mock=None):
    repo = repo_mock or MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": "ggp01", "ggp01": "ggp02"}.get(c)
    # Default: every transplanted path is reported as copied (i.e. the
    # modern test exists at the fix commit, as is normally the case).
    repo.transplant_files.side_effect = lambda fix, paths, **kw: _transplant_all(paths)

    adapter = adapter_mock or MagicMock()
    profile = {"search": {"use_bisect": False}}
    return RegressionSearch(repo, adapter, profile=profile), repo, adapter


# ---------------------------------------------------------------------------
# _extract_test_paths: signal -> list[path]
# ---------------------------------------------------------------------------


def test_extract_test_paths_from_signal_dict_with_test_file():
    paths = RegressionSearch._extract_test_paths({"test_file": "spec/foo_spec.rb"})
    assert paths == ["spec/foo_spec.rb"]


def test_extract_test_paths_from_signal_dict_with_test_files_list():
    paths = RegressionSearch._extract_test_paths(
        {"test_files": ["spec/a_spec.rb", "spec/b_spec.rb"]}
    )
    assert paths == ["spec/a_spec.rb", "spec/b_spec.rb"]


def test_extract_test_paths_from_str_signal_returns_empty():
    assert RegressionSearch._extract_test_paths("some_signal_name") == []


def test_extract_test_paths_from_static_signal_dict_returns_empty():
    """Static profile signals without a test_file key -- common for
    smoke-test-style profiles -- must skip the cherry-pick step."""
    assert RegressionSearch._extract_test_paths({"name": "git_status", "command": "git status"}) == []


def test_overlay_paths_merges_literals_and_globs_dedupes():
    repo = MagicMock()
    repo.list_files_at.return_value = ["spec/root_spec.rb", "spec/other_spec.rb", "app/x.rb"]
    adapter = MagicMock()
    profile = {
        "search": {
            "use_bisect": False,
            "extra_paths_from_fix": ["config/schema.rb"],
            "extra_path_globs_from_fix": ["spec/*_spec.rb"],
        },
    }
    search = RegressionSearch(repo, adapter, profile)
    signal = {"test_files": ["spec/root_spec.rb"]}
    paths = search._overlay_paths_for_localization(signal, "beef")
    assert paths == [
        "spec/root_spec.rb",
        "config/schema.rb",
        "spec/other_spec.rb",
    ]


def test_overlay_paths_handles_string_extra_literals():
    repo = MagicMock()
    repo.list_files_at.return_value = []
    search = RegressionSearch(repo, MagicMock(), {"search": {"extra_paths_from_fix": "  one.rb  "}})
    paths = search._overlay_paths_for_localization({"test_files": ["a.rb"]}, "beef")
    assert paths == ["a.rb", "one.rb"]


# ---------------------------------------------------------------------------
# Skipping paths: test fails at fix, no parent
# ---------------------------------------------------------------------------


def test_fix_failing_returns_skipped_and_does_not_touch_parent():
    search, repo, adapter = _build()
    adapter.evaluate.return_value = _result(SignalStatus.FAIL)

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert out.status == "SKIPPED_TEST_FAILED_AT_FIX"
    repo.checkout.assert_called_once_with("fix01", force=True)
    repo.restore_paths_from.assert_not_called()


def test_no_parent_returns_skipped_no_parent():
    search, repo, adapter = _build()
    adapter.evaluate.return_value = _result(SignalStatus.PASS)

    out = search.localize_regression(
        _candidate(parent=None), _signal(), max_back_steps=5
    )

    assert out.status == "SKIPPED_NO_PARENT"


# ---------------------------------------------------------------------------
# The cherry-pick: at every ancestor checkout, restore the fix's test files.
# ---------------------------------------------------------------------------


def test_parent_check_cherry_picks_fix_tests():
    """Verify the order: checkout(parent) -> transplant_files(fix, paths)
    -> evaluate. Without this order, the parent's own version of the spec
    file would mask the regression. The default overlay is the resilient
    transplant (handles missing paths gracefully); legacy strict mode is
    covered separately."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.PASS),  # parent (still good -> SKIPPED_NO_REGRESSION_AT_PARENT)
    ]

    search.localize_regression(_candidate(), _signal(), max_back_steps=0)

    assert call("fix01", force=True) in repo.checkout.mock_calls
    assert call("par01", force=True) in repo.checkout.mock_calls
    repo.transplant_files.assert_called_once_with("fix01", ["spec/foo_spec.rb"])
    repo.restore_paths_from.assert_not_called()


def test_cherry_pick_skipped_when_signal_has_no_test_file():
    """Static signals (no test_file) -- the cherry-pick step must be a no-op."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.PASS),
    ]

    static_signal = {"name": "git_status", "command": "git status"}
    search.localize_regression(_candidate(), static_signal, max_back_steps=0)

    repo.transplant_files.assert_not_called()
    repo.restore_paths_from.assert_not_called()


def test_cherry_pick_not_applied_when_evaluating_fix_commit_itself():
    """No need to transplant from fix_commit onto fix_commit; would be a no-op
    anyway, but we explicitly skip to keep git history clean and tests
    predictable."""
    search, repo, adapter = _build()
    adapter.evaluate.return_value = _result(SignalStatus.FAIL)  # fix not good, stops early

    search.localize_regression(_candidate(), _signal(), max_back_steps=0)

    repo.transplant_files.assert_not_called()
    repo.restore_paths_from.assert_not_called()


# ---------------------------------------------------------------------------
# Backward search: walk ancestors with cherry-pick at each step.
# ---------------------------------------------------------------------------


def test_backward_search_cherry_picks_at_every_step():
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix01
        _result(SignalStatus.FAIL),   # par01 (with cherry-pick)
        _result(SignalStatus.FAIL),   # ggp01 (with cherry-pick)
        _result(SignalStatus.PASS),  # ggp02 -> stop, working_commit=ggp02
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    # transplant_files called at every ancestor checkout (par01, ggp01, ggp02)
    expected_paths = ["spec/foo_spec.rb"]
    assert repo.transplant_files.mock_calls == [
        call("fix01", expected_paths),
        call("fix01", expected_paths),
        call("fix01", expected_paths),
    ]


def test_terminal_status_after_phase3_splits_budget_vs_natural_stop():
    assert (
        RegressionSearch._terminal_status_after_phase3("probe_budget_exhausted")
        == "EXCEEDED_SEARCH_DEPTH"
    )
    assert RegressionSearch._terminal_status_after_phase3("no_pass_in_window") == "FIX_VALIDATED"
    assert RegressionSearch._terminal_status_after_phase3("empty_chain") == "FIX_VALIDATED"


def test_backward_search_finds_inducing_and_working_commits():
    """The classic happy path: parent FAIL, grandparent FAIL, great-grandparent
    PASS. Inducing commit is the *last* FAIL seen (= grandparent in this
    setup), working commit is the PASS."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix01
        _result(SignalStatus.FAIL),   # par01
        _result(SignalStatus.FAIL),   # ggp01
        _result(SignalStatus.PASS),  # ggp02 -> working
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert out.status == "REGRESSION_FOUND"
    assert out.working_commit == "ggp02"
    assert out.inducing_commit == "ggp01"


def test_backward_search_not_found_when_max_back_steps_exhausted():
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.FAIL),   # par
        _result(SignalStatus.FAIL),   # ggp01 (max_back_steps=1 -> stop)
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=1)

    assert out.status == "FIX_VALIDATED"
    assert out.working_commit is None
    assert out.inducing_commit is None


def test_evidence_includes_phase3_steps_and_chain_linear():
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.FAIL),
        _result(SignalStatus.FAIL),
        _result(SignalStatus.PASS),
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert out.status == "REGRESSION_FOUND"
    steps = out.evidence["phase3_steps"]
    assert len(steps) == 2
    assert steps[0]["commit"] == "ggp01" and steps[0]["status"] == "FAIL"
    assert steps[1]["commit"] == "ggp02" and steps[1]["status"] == "PASS"
    chain = out.evidence["phase3_chain"]
    assert [c["commit"] for c in chain] == ["ggp01", "ggp02"]
    assert chain[0]["depth"] == 1


def test_evidence_phase3_steps_when_bisect_entire_tail_fails():
    """Farthest hop FAIL ⇒ bisect returns tail sentinel; steps log that probe."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": "ggp01", "ggp01": "ggp02", "ggp02": None}.get(c)

    def _evaluate(rp, commit_hash, s, p):
        if commit_hash == "fix01":
            return _result(SignalStatus.PASS, commit=commit_hash)
        return _result(SignalStatus.FAIL, commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    search = RegressionSearch(repo, adapter, {"search": {"use_bisect": True}})
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert out.status == "FIX_VALIDATED"
    assert out.evidence["search_phase3_mode"] == "bisect_tail_fail"
    assert len(out.evidence["phase3_steps"]) == 1
    step0 = out.evidence["phase3_steps"][0]
    assert step0["commit"] == "ggp02"
    assert step0["status"] == "FAIL"


def test_inconclusive_does_not_update_inducing_commit():
    """If a step is INCONCLUSIVE we keep walking but don't claim it as the
    inducing commit. The last *real* FAIL wins."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),          # fix
        _result(SignalStatus.FAIL),          # par01 (last_fail = par01)
        _result(SignalStatus.INCONCLUSIVE),  # ggp01 (skip)
        _result(SignalStatus.PASS),          # ggp02 -> working
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert out.status == "REGRESSION_FOUND"
    assert out.working_commit == "ggp02"
    # last_fail stays at par01 because ggp01 was INCONCLUSIVE
    assert out.inducing_commit == "par01"


# ---------------------------------------------------------------------------
# Evidence payload sanity
# ---------------------------------------------------------------------------


def test_evidence_includes_fix_test_paths_for_skipped_parent():
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.PASS),
    ]

    out = search.localize_regression(_candidate(), _signal(), max_back_steps=0)
    assert out.evidence["fix_test_paths"] == ["spec/foo_spec.rb"]


# ---------------------------------------------------------------------------
# Batching: a candidate that touched multiple specs runs them in one signal.
# ---------------------------------------------------------------------------


def test_batched_signal_cherry_picks_all_test_files_in_one_call():
    """When the candidate touches multiple spec files, the cherry-pick
    overlay must transplant all of them in a single transplant_files call --
    so the worktree is consistent before the (single) test invocation."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.FAIL),   # parent
        _result(SignalStatus.PASS),  # grandparent -> working
    ]

    multi = _signal(test_files=[
        "spec/models/foo_spec.rb",
        "spec/models/bar_spec.rb",
        "spec/serializers/foo_serializer_spec.rb",
    ])

    search.localize_regression(_candidate(), multi, max_back_steps=2)

    # transplant_files is called once per ancestor checkout (parent + grandparent)
    # and each call must include ALL three spec files in one shot.
    expected_paths = [
        "spec/models/foo_spec.rb",
        "spec/models/bar_spec.rb",
        "spec/serializers/foo_serializer_spec.rb",
    ]
    assert repo.transplant_files.mock_calls == [
        call("fix01", expected_paths),
        call("fix01", expected_paths),
    ]


def test_batched_signal_evaluated_once_per_commit_not_per_file():
    """The whole point of batching: N spec files in one signal -> 1 adapter
    evaluation per commit, not N. Multiplied by 3 commits below = 3 calls."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.FAIL),
        _result(SignalStatus.PASS),
    ]

    multi = _signal(test_files=["spec/a_spec.rb", "spec/b_spec.rb", "spec/c_spec.rb"])
    search.localize_regression(_candidate(), multi, max_back_steps=2)

    # 1 fix + 1 parent + 1 grandparent = 3 evaluations, regardless of file count.
    assert adapter.evaluate.call_count == 3


def test_bisect_deep_chain_matches_linear_with_fewer_evaluations():
    """Monotone FAIL→PASS boundary: bisect agrees with linear but evaluates fewer commits."""
    chain = [f"c{i}" for i in range(50)]
    pmap: dict[str | None] = {"par01": chain[0]}
    for i in range(len(chain) - 1):
        pmap[chain[i]] = chain[i + 1]
    pmap[chain[-1]] = None

    def _gp(c: str) -> str | None:
        return pmap.get(c)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch in chain:
            idx = chain.index(ch)
            return SignalStatus.FAIL if idx < 31 else SignalStatus.PASS
        return SignalStatus.INCONCLUSIVE

    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = _gp

    eval_seen: list[str] = []

    def _evaluate(repo_path: Path, commit_hash: str, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    cand = _candidate()

    RegressionSearch(repo, adapter, {"search": {"use_bisect": False}}).localize_regression(
        cand, _signal(), max_back_steps=50
    )
    n_lin = len(eval_seen)

    eval_seen.clear()
    out_bi = RegressionSearch(repo, adapter, {"search": {"use_bisect": True}}).localize_regression(
        cand, _signal(), max_back_steps=50
    )
    n_bi = len(eval_seen)

    assert out_bi.status == "REGRESSION_FOUND"
    assert out_bi.working_commit == "c31"
    assert out_bi.inducing_commit == "c30"
    assert n_bi < n_lin


def test_bisect_inconclusive_tail_walks_inward_to_usable_anchor():
    """INCONCLUSIVE at the farthest hop no longer bails to linear: the bisect
    helper now walks inward from the tail looking for a usable PASS/FAIL
    anchor, so we still get a bisect-mode answer (with cheaper probe count)
    instead of falling back to a linear sweep.

    Before this behaviour: bisect saw INCONCLUSIVE at the tail, returned
    ``None``, and the outer caller restarted with linear -- evidence tag
    ``bisect_fallback_linear``. Now the bisect helper itself does the
    rescue scan, so the tag stays ``bisect``.
    """
    pmap: dict[str | None] = {"par01": "n0", "n0": "n1", "n1": "n2", "n2": "n3", "n3": "n4", "n4": None}

    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: pmap.get(c)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch == "n4":
            return SignalStatus.INCONCLUSIVE
        if ch == "n0":
            return SignalStatus.FAIL
        if ch == "n1":
            return SignalStatus.FAIL
        if ch == "n2":
            return SignalStatus.FAIL
        if ch == "n3":
            return SignalStatus.PASS
        return SignalStatus.INCONCLUSIVE

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, commit_hash, s, p: _result(_stat(commit_hash), commit=commit_hash)
    adapter.recovery_prepare = MagicMock()

    search = RegressionSearch(repo, adapter, {"search": {"use_bisect": True}})
    result = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert result.status == "REGRESSION_FOUND"
    assert result.working_commit == "n3"
    assert result.inducing_commit == "n2"
    assert result.evidence["search_phase3_mode"] == "bisect"
    # The probe tally must surface that we *did* see INCONCLUSIVE and chose
    # to step past it -- otherwise we can't distinguish "search succeeded
    # because there was no env noise" from "search succeeded despite env
    # noise". The latter is the more interesting datapoint for users.
    tally = result.evidence["phase3_probe_tally"]
    assert tally["inconclusive_seen"] >= 1
    assert tally["pass_seen"] >= 1


def test_recovery_prepare_runs_between_checkout_and_evaluate():
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.FAIL),
        _result(SignalStatus.FAIL),
        _result(SignalStatus.PASS),
    ]

    search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    # fix + parent + 2 ancestor probes (linear), each evaluates after recovery_prepare.
    assert adapter.recovery_prepare.call_count >= 4


def test_bisect_confirm_with_linear_agrees_when_chain_non_monotone():
    """When `bisect_confirm_with_linear` is on we re-walk linearly to verify
    bisect's answer. With a chain shape that previously fooled the old
    monotone-only bisect (n0=PASS, n1=FAIL, n2=PASS), the new bisect now
    walks far->near correctly: tail n2 PASSes, mid n1 FAILs, then n0 PASSes
    -- bisect anchors on n0 directly, so the linear pass *agrees* and the
    mode tag stays ``bisect`` (no reconciliation needed).

    We keep this test to lock in correctness on a non-monotone chain shape:
    even with ``bisect_confirm_with_linear`` requested, the answer must
    converge on the same boundary as a linear sweep would.
    """
    pmap = {"par01": "n0", "n0": "n1", "n1": "n2", "n2": None}
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: pmap.get(c)

    def _st(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch == "n0":
            return SignalStatus.PASS
        if ch == "n1":
            return SignalStatus.FAIL
        if ch == "n2":
            return SignalStatus.PASS
        return SignalStatus.INCONCLUSIVE

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, commit_hash, s, p: _result(_st(commit_hash), commit=commit_hash)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True, "bisect_confirm_with_linear": True}}
    search = RegressionSearch(repo, adapter, profile)
    result = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert result.status == "REGRESSION_FOUND"
    assert result.working_commit == "n0"
    assert result.inducing_commit == "par01"
    assert result.evidence["search_phase3_mode"] in {"bisect", "bisect_reconciled_to_linear"}


def test_replay_validation_failure_downgrades_row():
    """Second-pass replay must reconstruct the sandwich."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": "ggp01", "ggp01": None}.get(c)

    # Pass 1 — localization: fix PASS, parent FAIL, ancestor PASS (linear; bisect off)
    seq = [
        _result(SignalStatus.PASS, commit="fix01"),
        _result(SignalStatus.FAIL, commit="par01"),
        _result(SignalStatus.PASS, commit="ggp01"),
        # Replay: fix PASS, parent should FAIL — fail it on purpose instead
        _result(SignalStatus.PASS, commit="fix01"),
        _result(SignalStatus.PASS, commit="par01"),
        _result(SignalStatus.FAIL, commit="par01"),
        _result(SignalStatus.PASS, commit="ggp01"),
    ]

    adapter = MagicMock()
    adapter.evaluate.side_effect = seq
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": False, "replay_validate": True}}
    search = RegressionSearch(repo, adapter, profile)

    result = search.localize_regression(_candidate(), _signal(), max_back_steps=5)

    assert result.status == "REGRESSION_REPLAY_FAILED"
    assert result.working_commit == "ggp01"
    assert result.inducing_commit == "par01"
    assert result.evidence["replay_validation"]["replay_ok"] is False
    checks = result.evidence["replay_validation"]["replay_checks"]
    assert checks["parent"]["passed"] is False


# ---------------------------------------------------------------------------
# Backwards compatibility: the old single-file `test_file` shape still works.
# ---------------------------------------------------------------------------


def test_legacy_single_test_file_signal_still_supported():
    """Profiles or callers that still emit `test_file` (singular) get the
    same cherry-pick behaviour as the canonical batched form."""
    search, repo, adapter = _build()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),
        _result(SignalStatus.PASS),
    ]

    search.localize_regression(_candidate(), _legacy_signal("spec/x_spec.rb"), max_back_steps=0)

    repo.transplant_files.assert_called_once_with("fix01", ["spec/x_spec.rb"])


# ---------------------------------------------------------------------------
# search.strict_overlay -- profile opt-out for the resilient transplant.
# ---------------------------------------------------------------------------


def test_strict_overlay_uses_restore_paths_from_not_transplant():
    """When ``search.strict_overlay: true`` is set, fall back to the legacy
    ``restore_paths_from`` (hard-fails on first missing path). Useful when
    the user wants any missing-overlay condition to be a loud error rather
    than a silent skip."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": None}.get(c)

    adapter = MagicMock()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.PASS),  # parent (not regressed; we only care about the call)
    ]

    profile = {"search": {"use_bisect": False, "strict_overlay": True}}
    search = RegressionSearch(repo, adapter, profile)
    search.localize_regression(_candidate(), _signal(), max_back_steps=0)

    repo.restore_paths_from.assert_called_once_with("fix01", ["spec/foo_spec.rb"])
    repo.transplant_files.assert_not_called()


def test_resilient_overlay_records_missing_paths_in_metadata():
    """The transplant report (which paths copied vs missing vs error) must
    surface on the probe's metadata so JSONL audits can spot a candidate
    where the modern test file simply didn't exist at the historical commit
    -- a common pattern that previously confused users into thinking the
    test FAILED at parent when in fact it was never run there."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": None}.get(c)

    transplant_report = TransplantReport()
    transplant_report.copied = ["spec/present.rb"]
    transplant_report.missing = ["spec/added_in_fix.rb"]
    repo.transplant_files.return_value = transplant_report

    adapter = MagicMock()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.FAIL),  # parent (regression confirmed)
    ]

    profile = {"search": {"use_bisect": False}}
    search = RegressionSearch(repo, adapter, profile)
    multi_signal = _signal(test_files=["spec/present.rb", "spec/added_in_fix.rb"])
    out = search.localize_regression(_candidate(), multi_signal, max_back_steps=0)

    parent_overlay = out.evidence["parent_result"]["metadata"].get("overlay")
    assert parent_overlay is not None
    assert parent_overlay["mode"] == "resilient"
    assert parent_overlay["transplant"]["copied"] == ["spec/present.rb"]
    assert parent_overlay["transplant"]["missing"] == ["spec/added_in_fix.rb"]


# ---------------------------------------------------------------------------
# search.max_boundary_evaluations: probe-count budget for phase 3.
# ---------------------------------------------------------------------------


def _long_chain_repo(n: int):
    """A first-parent chain par01 -> n0 -> n1 -> ... -> n{n-1} -> None."""
    pmap: dict[str, str | None] = {"par01": "n0"}
    for i in range(n - 1):
        pmap[f"n{i}"] = f"n{i + 1}"
    pmap[f"n{n - 1}"] = None

    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: pmap.get(c)
    return repo


def test_max_boundary_evaluations_caps_linear_walk_and_emits_terminator():
    """Linear walk on a long all-FAIL chain should stop after `budget` fresh
    probes -- not run all 50 -- and surface ``probe_budget_exhausted`` in the
    EXCEEDED_SEARCH_DEPTH evidence."""
    repo = _long_chain_repo(50)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        return SignalStatus.FAIL  # every ancestor still failing

    eval_seen: list[str] = []

    def _evaluate(rp, commit_hash, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {
        "search": {
            "use_bisect": False,
            "max_boundary_evaluations": 5,
        },
    }
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=50
    )

    assert result.status == "EXCEEDED_SEARCH_DEPTH"
    # 1 fix probe + 1 parent probe + at most 5 phase-3 fresh probes = 7 calls.
    # Crucially, the chain has 50 commits but we DID NOT walk all of them.
    phase3_evals = [c for c in eval_seen if c.startswith("n")]
    assert len(phase3_evals) == 5, eval_seen
    ev = result.evidence
    assert ev["phase3_terminator"] == "probe_budget_exhausted"
    assert ev["phase3_budget_exhausted"] is True
    assert ev["phase3_probe_budget"] == 5
    assert ev["search_window"]["phase3_terminator"] == "probe_budget_exhausted"
    assert ev["search_window"]["max_boundary_evaluations"] == 5


def test_max_boundary_evaluations_caps_bisect_when_chain_inconclusive():
    """Bisect on a long INCONCLUSIVE chain falls back to linear, which would
    otherwise visit every commit. The probe budget protects that fallback
    path too -- not just the explicit linear-mode path.

    NOTE: with the saturation-cutoff fix the walk now stops *earlier* than
    the explicit ``max_boundary_evaluations`` budget when every probe is
    INCONCLUSIVE (specifically: after 5 cumulative INCONCLUSIVE probes with
    zero PASSes). The status surfaces as INCONCLUSIVE_BISECT_BLOCKED rather
    than EXCEEDED_SEARCH_DEPTH because the env -- not search depth -- is the
    blocker. We keep the budget cap as a backstop and assert no probe past
    it.
    """
    repo = _long_chain_repo(40)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        return SignalStatus.INCONCLUSIVE

    eval_seen: list[str] = []

    def _evaluate(rp, commit_hash, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {
        "search": {
            "use_bisect": True,
            "max_boundary_evaluations": 40,  # generous; saturation cuts earlier
        },
    }
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=40
    )

    # The whole chain is INCONCLUSIVE -- emit the env-blocked status, not
    # depth-exceeded. (Old assertion: EXCEEDED_SEARCH_DEPTH; that misled
    # users into bumping back-steps when the fix is to fix the env.)
    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED"
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"
    # Saturation cutoff stops phase-3 well before the budget. We tolerate
    # extra fresh probes from bisect's exponential rescue scans (which by
    # design walk widely before giving up). The cutoff is generous (25)
    # but the chain only has 40 commits -- so we won't probe all 40.
    phase3_evals = [c for c in eval_seen if c.startswith("n")]
    assert 1 <= len(phase3_evals) < 40, (
        f"saturation cutoff should clamp probes well below chain length; "
        f"got {len(phase3_evals)} probes for a 40-commit chain."
    )


def test_no_max_boundary_evaluations_means_unlimited_budget():
    """Default (key absent) imposes NO probe cap; algorithm walks until it
    finds a boundary or exhausts the chain. Locks current behaviour."""
    repo = _long_chain_repo(8)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch in {"n0", "n1", "n2"}:
            return SignalStatus.FAIL
        return SignalStatus.PASS  # n3 onward: PASS -> n3 is the working commit.

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    # No max_boundary_evaluations key set -- must NOT cap.
    profile = {"search": {"use_bisect": False}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=8
    )

    assert result.status == "REGRESSION_FOUND"
    assert result.working_commit == "n3"
    assert result.inducing_commit == "n2"
    # No budget key -> must not appear on search_window either.
    assert "max_boundary_evaluations" not in result.evidence["search_window"]


def test_max_boundary_evaluations_zero_or_negative_treated_as_unlimited():
    """Defensive: 0 / -1 are clamped to None so the algorithm doesn't
    immediately raise BudgetExceeded on the first probe."""
    repo = _long_chain_repo(4)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch == "n0":
            return SignalStatus.FAIL
        return SignalStatus.PASS

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    for bad in (0, -5, "not-a-number"):
        profile = {"search": {"use_bisect": False, "max_boundary_evaluations": bad}}
        result = RegressionSearch(repo, adapter, profile).localize_regression(
            _candidate(), _signal(), max_back_steps=4
        )
        assert result.status == "REGRESSION_FOUND", bad
        assert result.working_commit == "n1", bad


def test_bisect_inconclusive_midpoint_walks_left_then_right_for_usable_anchor():
    """Bisect midpoint is INCONCLUSIVE: helper must scan adjacent commits
    looking for a PASS/FAIL anchor instead of giving up. Mirrors the
    Payhorizon ``_probe_left_for_usable`` / ``_probe_right_for_usable``
    behaviour. With a chain where only one commit is INCONCLUSIVE in the
    middle we still find the boundary, never hitting linear fallback.
    """
    repo = _long_chain_repo(7)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        # n0..n2 = FAIL, n3 = INCONCLUSIVE (the midpoint!), n4..n6 = PASS
        idx = int(ch[1:]) if ch.startswith("n") else -1
        if idx < 3:
            return SignalStatus.FAIL
        if idx == 3:
            return SignalStatus.INCONCLUSIVE
        return SignalStatus.PASS

    eval_seen: list[str] = []

    def _evaluate(rp, commit_hash, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=7
    )

    assert result.status == "REGRESSION_FOUND"
    # n4 is the earliest PASS, so working_commit=n4. inducing_commit is
    # whichever ancestor was the most-recent FAIL we proved.
    assert result.working_commit == "n4"
    # The exact inducing commit could be either n2 or n3 depending on which
    # adjacency walk landed first; what matters is bisect didn't bail. Both
    # are valid "first known FAIL after walking past INCONCLUSIVE".
    assert result.inducing_commit in {"n2", "n3"}
    assert result.evidence["search_phase3_mode"] in {"bisect", "bisect_reconciled_to_linear"}
    tally = result.evidence["phase3_probe_tally"]
    assert tally["inconclusive_seen"] >= 1


def test_inconclusive_blocked_emits_distinct_status_when_chain_all_environmental():
    """If every probe in the window is INCONCLUSIVE we cannot answer the
    question; the row must surface as ``INCONCLUSIVE_BISECT_BLOCKED`` so
    users can fix the env (e.g. add Bundler::RubyVersionMismatch to
    inconclusive_patterns, or extend the runtime container's Ruby support)
    rather than confusing it with ``EXCEEDED_SEARCH_DEPTH`` which means
    "the bug is older than max_back_steps."
    """
    repo = _long_chain_repo(5)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        return SignalStatus.INCONCLUSIVE  # whole window environmental

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=5
    )

    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED"
    assert result.working_commit is None
    assert result.inducing_commit is None
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"
    assert result.evidence["phase3_terminator"] == "inconclusive_blocked"
    tally = result.evidence["phase3_probe_tally"]
    assert tally["inconclusive_seen"] >= 1
    assert tally["pass_seen"] == 0


def test_bisect_tail_fail_only_returned_when_real_fail_observed():
    """The previous bisect would emit ``bisect_tail_fail`` (-> EXCEEDED) even
    when the tail probe was INCONCLUSIVE. That misled users into thinking the
    bug was older than the chain when in fact we never proved a single FAIL.
    The new code only emits ``bisect_tail_fail`` when at least one probe was
    a true FAIL.
    """
    repo = _long_chain_repo(4)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        # All ancestors INCONCLUSIVE -- the bug under test isn't observable.
        return SignalStatus.INCONCLUSIVE

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=4
    )

    # Must NOT be bisect_tail_fail (-> EXCEEDED). Must be the new blocked tag.
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"
    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED"


def test_exponential_rescue_finds_head_after_overshooting_bound():
    """Reproduces the exact ccf5c09a failure mode: head of chain is dense
    FAIL, tail is dense INCONCLUSIVE, big unprobed gap in the middle.

    Pre-fix: ``_scan_for_usable_probe`` doubled jumps from the tail toward
    the head, overshot index 0 entirely (-13 was out of range), returned
    None, and bisect emitted *nothing*. ``_phase3_walk`` then fell into a
    full linear walk -- 60 fresh probes burning ~30 minutes of wall time
    on a Mastodon-sized chain.

    Post-fix: when exponential overshoots, we probe ``bound_inclusive``
    (the head) as a final attempt. The cached FAIL there anchors the
    rescue, phase-2 binary refinement narrows the FAIL/INCONCLUSIVE
    boundary, and the run terminates honestly as INCONCLUSIVE_BISECT_BLOCKED
    in O(log n) probes -- not O(n).
    """
    chain_len = 40
    repo = _long_chain_repo(chain_len)

    fail_head = {f"n{i}" for i in range(0, 8)}  # depths 1-8 from parent
    incon_tail = {f"n{i}" for i in range(20, chain_len)}  # depths 21+

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch in fail_head:
            return SignalStatus.FAIL
        if ch in incon_tail:
            return SignalStatus.INCONCLUSIVE
        # Mid-gap (depths 9-20): also FAIL -- the regression really is
        # older than what bisect can prove (this models "the bug is older
        # than the Ruby-compatible window", which is ccf5c09a's reality).
        return SignalStatus.FAIL

    eval_seen: list[str] = []

    def _evaluate(rp, commit_hash, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {
        "search": {
            "use_bisect": True,
            "max_boundary_evaluations": 60,
        },
    }
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=chain_len,
    )

    # The run must terminate with the env-block verdict (head FAIL +
    # tail INCONCLUSIVE means we cannot honestly distinguish "regression
    # older than Ruby boundary" from "boundary exists in the gap"; we
    # report the env block so users know to widen runtime support).
    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED", (
        f"Expected INCONCLUSIVE_BISECT_BLOCKED for ccf5c09a-shaped chain, "
        f"got {result.status} (mode={result.evidence.get('search_phase3_mode')!r})"
    )
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"

    # Critical: probes stay bounded. Pre-fix this would burn the entire
    # 60-probe budget on a linear walk; post-fix bisect terminates after
    # the rescue's exponential phase + the bound-inclusive recovery probe
    # + a few binary-refinement steps. Empirically <= 20 probes for a
    # 40-commit chain.
    phase3_evals = [c for c in eval_seen if c.startswith("n")]
    assert len(phase3_evals) <= 20, (
        f"exponential rescue should converge fast; "
        f"got {len(phase3_evals)} probes (likely fell back to linear walk)."
    )

    # Critical: we must have probed at least one commit from the FAIL
    # head. Pre-fix the rescue overshot -13 and never probed the head
    # at all, leaving fail_seen=0. The bound-inclusive recovery probe
    # is what fixes that.
    head_probed = [c for c in phase3_evals if c in fail_head]
    assert head_probed, (
        f"rescue must probe the head when exponential overshoots; "
        f"fail_head probes={head_probed}, all probes={phase3_evals}"
    )

    tally = result.evidence["phase3_probe_tally"]
    assert tally["fail_seen"] >= 1, "expected at least one FAIL from head probe"
    assert tally["inconclusive_seen"] >= 1, "expected INCONCLUSIVE from tail probes"
    assert tally["pass_seen"] == 0, "no PASS exists in this chain"


def test_phase3_walk_does_not_fall_through_to_linear_when_bisect_returns_none():
    """When ``_bisect_min_pass_index`` returns ``(None, stats)`` because the
    rescue could find no usable probe at all (entire window environmental),
    the previous code fell through to a full linear walk -- burning the
    whole probe budget at ~30s/probe. The fix short-circuits with
    ``inconclusive_blocked`` immediately.

    We force the rescue-returns-None path by making EVERY chain commit
    INCONCLUSIVE (including the head). Pre-fix would probe up to 60
    commits via linear; post-fix probes only the bisect tail + the
    bound-inclusive recovery (a small constant).
    """
    repo = _long_chain_repo(50)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        return SignalStatus.INCONCLUSIVE  # entire window is env-blocked

    eval_seen: list[str] = []

    def _evaluate(rp, commit_hash, signal, profile):
        eval_seen.append(commit_hash)
        return _result(_stat(commit_hash), commit=commit_hash)

    adapter = MagicMock()
    adapter.evaluate.side_effect = _evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {
        "search": {
            "use_bisect": True,
            "max_boundary_evaluations": 60,
        },
    }
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=50,
    )

    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED"
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"

    phase3_evals = [c for c in eval_seen if c.startswith("n")]
    # Pre-fix: would do up to 60 linear probes after bisect returned None.
    # Post-fix: only bisect's exponential rescue + bound-inclusive probe
    # (small constant, definitely well under 20 for a 50-commit chain).
    assert len(phase3_evals) < 20, (
        f"bisect returning None must NOT trigger a linear fallback; "
        f"got {len(phase3_evals)} probes (linear walk wastes budget on "
        f"the same env answer)."
    )


def test_inconclusive_blocked_emits_when_chain_mixes_real_fail_and_environmental():
    """The Mastodon failure mode: probes inside the Ruby-compatible window
    return real FAIL (the regression exists there), probes beyond a
    .ruby-version boundary return INCONCLUSIVE (Bundler::RubyVersionMismatch).

    Pre-fix code: ``fail_seen > 0`` -> bisect_tail_fail -> (old) EXCEEDED_SEARCH_DEPTH
    (misleading). Post-fix: status ``FIX_VALIDATED`` with
    ``search_terminator: no_good_found_in_window`` (project A alignment).
    (telling the user to bump max_back_steps, which doesn't help -- the
    boundary is a tooling boundary, not a depth boundary).

    Post-fix code: ``fail_seen > 0 AND inconclusive_seen > 0`` ->
    INCONCLUSIVE_BISECT_BLOCKED (telling the user the env blocked further
    search, which is actionable -- e.g. add multi-Ruby support).
    """
    repo = _long_chain_repo(8)

    # Half the chain is FAIL (the in-window region), half INCONCLUSIVE
    # (beyond an env boundary). No PASS anywhere.
    real_fail_window = {"n0", "n1", "n2", "n3"}
    env_blocked = {"n4", "n5", "n6", "n7"}

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        if ch in real_fail_window:
            return SignalStatus.FAIL
        if ch in env_blocked:
            return SignalStatus.INCONCLUSIVE
        return SignalStatus.INCONCLUSIVE

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=8
    )

    assert result.status == "INCONCLUSIVE_BISECT_BLOCKED", (
        f"Expected INCONCLUSIVE_BISECT_BLOCKED for mixed FAIL+INCONCLUSIVE "
        f"chain (the Mastodon Ruby-boundary scenario), got {result.status}. "
        f"Evidence: {result.evidence.get('search_phase3_mode')!r}"
    )
    assert result.evidence["search_phase3_mode"] == "inconclusive_blocked"
    assert result.evidence["phase3_terminator"] == "inconclusive_blocked"
    tally = result.evidence["phase3_probe_tally"]
    # Both buckets must have observations -- proves we're testing the *mixed*
    # case, not the all-INCONCLUSIVE case (which is covered by a separate test).
    assert tally["fail_seen"] >= 1
    assert tally["inconclusive_seen"] >= 1
    assert tally["pass_seen"] == 0


def test_triage_only_short_circuits_after_sandwich_with_likely_status():
    """``triage_only=True`` returns LIKELY_REGRESSION_FIX as soon as the
    sandwich (fix PASS, parent FAIL) confirms. No phase-3 walk happens."""
    chain_probes = []

    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.get_parent.side_effect = lambda c: {"par01": "ggp01", "ggp01": "ggp02"}.get(c)
    repo.transplant_files.return_value = TransplantReport()

    def evaluate(rp, commit, signal, profile):
        chain_probes.append(commit)
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit)
        return _result(SignalStatus.PASS, commit)

    adapter = MagicMock()
    adapter.evaluate.side_effect = evaluate
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": True, "reference_hints": False}}
    search = RegressionSearch(repo, adapter, profile)
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5, triage_only=True)

    assert out.status == "LIKELY_REGRESSION_FIX"
    # Only the fix and parent commits were probed; no phase-3 ancestors.
    ancestor_probes = [c for c in chain_probes if c.startswith("ggp")]
    assert ancestor_probes == []
    assert out.evidence["telemetry"]["triage_only"] is True


def test_triage_only_returns_skipped_when_fix_fails():
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.transplant_files.return_value = TransplantReport()
    repo.get_parent.side_effect = lambda c: {"par01": None}.get(c)

    adapter = MagicMock()
    adapter.evaluate.return_value = _result(SignalStatus.FAIL)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"reference_hints": False}}
    search = RegressionSearch(repo, adapter, profile)
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5, triage_only=True)
    assert out.status == "SKIPPED_TEST_FAILED_AT_FIX"


def test_triage_only_returns_skipped_when_parent_does_not_fail():
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.transplant_files.return_value = TransplantReport()
    repo.get_parent.side_effect = lambda c: {"par01": None}.get(c)

    adapter = MagicMock()
    adapter.evaluate.side_effect = [
        _result(SignalStatus.PASS),  # fix
        _result(SignalStatus.PASS),  # parent (no regression)
    ]
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"reference_hints": False}}
    search = RegressionSearch(repo, adapter, profile)
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=5, triage_only=True)
    assert out.status == "SKIPPED_NO_REGRESSION_AT_PARENT"


def test_phase3_terminator_is_no_pass_in_window_when_chain_exhausted_naturally():
    """Without a probe budget, exhausting the chain (every ancestor FAILs)
    surfaces ``no_pass_in_window`` -- distinguishable from a budget-induced
    early termination."""
    repo = _long_chain_repo(3)

    def _stat(ch: str) -> SignalStatus:
        if ch == "fix01":
            return SignalStatus.PASS
        if ch == "par01":
            return SignalStatus.FAIL
        return SignalStatus.FAIL

    adapter = MagicMock()
    adapter.evaluate.side_effect = lambda rp, ch, s, p: _result(_stat(ch), commit=ch)
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": False}}
    result = RegressionSearch(repo, adapter, profile).localize_regression(
        _candidate(), _signal(), max_back_steps=3
    )

    assert result.status == "FIX_VALIDATED"
    assert result.evidence["search_terminator"] == "no_good_found_in_window"
    assert result.evidence["phase3_terminator"] in {
        "no_pass_in_window",
        "bisect_tail_fail",  # if test is later toggled to bisect
    }
    assert result.evidence["search_window"]["phase3_terminator"] != "probe_budget_exhausted"
