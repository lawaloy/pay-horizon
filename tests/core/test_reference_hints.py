"""Tests for reference_hints: parsing + RegressionSearch short-circuit wiring."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.vcs.git_repository import TransplantReport
from payhorizon.core.base.models import (
    CandidateFix,
    SignalResult,
    SignalStatus,
)
from payhorizon.core.mining.reference_hints import (
    ParsedHints,
    parse_reference_hints,
)
from payhorizon.core.mining.regression_search import RegressionSearch


# ---------------------------------------------------------------------------
# Pure parsing tests
# ---------------------------------------------------------------------------


def test_parse_long_form_has_highest_confidence():
    parsed = parse_reference_hints(
        "Fix nasty bug.\n\nFixes regression introduced in deadbeefcafe1234"
    )
    assert parsed.ranked_shas == ["deadbeefcafe1234"]
    [hint] = parsed.hints
    assert hint.kind == "long_form"
    assert hint.confidence == 1.0


def test_parse_regression_in_recognises_short_sha():
    parsed = parse_reference_hints("Followup: regression in abc1234 broke profiles.")
    assert parsed.ranked_shas == ["abc1234"]
    assert parsed.hints[0].kind == "regression_in"
    assert 0.85 < parsed.hints[0].confidence < 0.95


def test_parse_introduced_in_recognised():
    parsed = parse_reference_hints("Bug introduced in commit 1234567abcd that broke X.")
    assert "1234567abcd" in parsed.ranked_shas


def test_parse_revert_extracts_sha():
    parsed = parse_reference_hints("Reverts deadbeef1234 because of regression.")
    assert parsed.ranked_shas == ["deadbeef1234"]
    assert parsed.hints[0].kind == "revert"


def test_parse_issue_number():
    parsed = parse_reference_hints("Fixes #38854 and resolves #38855.")
    assert parsed.ranked_issues == [38854, 38855]
    # Issue refs have lower confidence (need external resolver).
    for h in parsed.hints:
        assert h.kind == "issue"
        assert h.confidence < 0.5


def test_parse_returns_falsy_when_no_hints():
    parsed = parse_reference_hints("Generic bug fix with no references.")
    assert not parsed
    assert parsed.ranked_shas == []
    assert parsed.ranked_issues == []


def test_parse_dedupes_ranked_shas_keeping_highest_confidence():
    """Same SHA mentioned twice -- in long_form (1.0) and regression_in (0.9).
    The long_form should win and the SHA appears once."""
    msg = (
        "Fixes regression introduced in deadbeefcafe.\n"
        "(Original regression in deadbeefcafe -- broken since.)"
    )
    parsed = parse_reference_hints(msg)
    assert parsed.ranked_shas == ["deadbeefcafe"]
    # Both hints recorded for transparency, but ranked_shas dedupes.
    assert len(parsed.hints) == 2


def test_parse_lowercases_sha_for_consistency():
    parsed = parse_reference_hints("Regression in DeadBeefCAFE1234")
    assert parsed.ranked_shas == ["deadbeefcafe1234"]


def test_parse_ignores_non_sha_hex_inside_words():
    """7+ hex chars must be a standalone word, not part of a longer token."""
    parsed = parse_reference_hints("regression in xfoo1234567xyz")
    # Not a clean SHA word boundary -> no match.
    assert parsed.ranked_shas == []


def test_to_dict_round_trip():
    parsed = parse_reference_hints("Fixes regression introduced in abcdef0")
    d = parsed.to_dict()
    assert d["ranked_shas"] == ["abcdef0"]
    assert d["ranked_issues"] == []
    assert d["hints"][0]["kind"] == "long_form"


# ---------------------------------------------------------------------------
# RegressionSearch x reference hints integration
# ---------------------------------------------------------------------------


def _result(status, commit="x"):
    return SignalResult(
        status=status,
        commit_hash=commit,
        signal_name="changed_tests",
        command="bundle exec rspec spec/foo_spec.rb",
        exit_code=0 if status == SignalStatus.PASS else 1,
    )


def _candidate(message: str = "Fixes regression introduced in dead0001"):
    return CandidateFix(
        commit_hash="fix01",
        parent_hash="par01",
        message=message,
        changed_files=["spec/foo_spec.rb"],
    )


def _signal():
    return {
        "name": "changed_tests",
        "command": "bundle exec rspec spec/foo_spec.rb",
        "test_files": ["spec/foo_spec.rb"],
    }


def _build_search(*, eval_side_effect, parent_map=None, profile_extra=None):
    """Helper: a RegressionSearch with controllable adapter / git."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.transplant_files.return_value = TransplantReport()

    full = parent_map or {"par01": "ggp01", "ggp01": None,
                          "dead0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa": "wrk0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa"}
    repo.get_parent.side_effect = lambda c: full.get(c)

    # rev-parse: short SHA -> full SHA (40 chars).
    def _rev_parse(args, check=True):
        import subprocess as sp
        if args[0] == "rev-parse":
            ref = args[-1].split("^")[0]
            mapping = {
                "dead0001": "dead0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "wrk0001": "wrk0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
            if ref in mapping:
                return sp.CompletedProcess(args=args, returncode=0, stdout=mapping[ref] + "\n", stderr="")
            return sp.CompletedProcess(args=args, returncode=128, stdout="", stderr="unknown ref")
        return sp.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    repo._run_git = MagicMock(side_effect=_rev_parse)

    adapter = MagicMock()
    adapter.evaluate.side_effect = eval_side_effect
    adapter.recovery_prepare = MagicMock()

    profile = {"search": {"use_bisect": False, "reference_hints": True}}
    if profile_extra:
        profile["search"].update(profile_extra)

    return RegressionSearch(repo, adapter, profile), repo, adapter


def test_reference_hint_short_circuits_when_suspect_confirms():
    """Commit message: "regression in dead0001". The hint resolves to a real
    SHA; suspect FAILs and its parent PASSes -> short-circuit, no phase 3.
    """
    eval_seq = []

    def evaluate(rp, commit, signal, profile):
        eval_seq.append(commit)
        # fix01 PASS, par01 FAIL (sandwich confirms regression),
        # dead0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa FAIL,
        # wrk0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa PASS.
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit=commit)
        if commit.startswith("dead0001"):
            return _result(SignalStatus.FAIL, commit=commit)
        if commit.startswith("wrk0001"):
            return _result(SignalStatus.PASS, commit=commit)
        return _result(SignalStatus.INCONCLUSIVE, commit=commit)

    search, repo, adapter = _build_search(eval_side_effect=evaluate)
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=50)

    assert out.status == "REGRESSION_FOUND"
    assert out.inducing_commit == "dead0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert out.working_commit == "wrk0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert out.evidence["search_phase3_mode"] == "reference_hint"
    assert out.evidence["search_window"]["short_circuited_by_reference_hint"] is True
    # Probes: fix + parent + suspect + suspect_parent = 4. Crucially NOT
    # the linear/bisect walk (which would have hit ggp01).
    assert len([c for c in eval_seq if c.startswith("ggp")]) == 0
    # Hint evidence shape.
    matched = out.evidence["reference_hint"]["matched"]
    assert matched["matched_sha"] == "dead0001fullshaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert matched["matched_confidence"] == 1.0  # long_form


def test_reference_hint_falls_through_when_suspect_does_not_fail():
    """Commit message names a SHA but probing it shows PASS -> hint is wrong;
    fall back to phase 3."""
    eval_seq = []

    def evaluate(rp, commit, signal, profile):
        eval_seq.append(commit)
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit=commit)
        if commit.startswith("dead0001"):
            return _result(SignalStatus.PASS, commit=commit)  # suspect does NOT fail
        if commit == "ggp01":
            return _result(SignalStatus.PASS, commit=commit)  # phase3 finds working at ggp01
        return _result(SignalStatus.INCONCLUSIVE, commit=commit)

    search, repo, adapter = _build_search(eval_side_effect=evaluate)
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=50)

    assert out.status == "REGRESSION_FOUND"
    # Phase 3 (linear) found the boundary.
    assert out.evidence["search_phase3_mode"] in {"linear", "bisect_fallback_linear"}
    # Hint attempts surfaced even though it didn't short-circuit.
    rh = out.evidence["reference_hint"]
    assert rh["matched"] is None
    assert any(a.get("reason") == "suspect_did_not_fail" for a in rh["attempts"])


def test_reference_hint_disabled_via_profile_flag():
    eval_seq = []

    def evaluate(rp, commit, signal, profile):
        eval_seq.append(commit)
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit=commit)
        if commit == "ggp01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit.startswith("dead0001"):
            return _result(SignalStatus.FAIL, commit=commit)
        return _result(SignalStatus.INCONCLUSIVE, commit=commit)

    search, repo, adapter = _build_search(
        eval_side_effect=evaluate,
        profile_extra={"reference_hints": False},
    )
    out = search.localize_regression(_candidate(), _signal(), max_back_steps=50)

    # When disabled, we go straight to phase 3 -- never probe the SHA.
    suspect_probes = [c for c in eval_seq if c.startswith("dead0001")]
    assert suspect_probes == []
    # No reference_hint evidence at all.
    assert "reference_hint" not in out.evidence


def test_reference_hint_skips_unresolvable_sha():
    """SHA in commit message doesn't resolve via rev-parse -> skip and keep
    walking. Other hints (if any) get tried; otherwise fall through to bisect.
    """
    candidate = _candidate(message="Fixes regression introduced in 0123456789abcdef0123456789abcdef01234567")
    eval_seq = []

    def evaluate(rp, commit, signal, profile):
        eval_seq.append(commit)
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit=commit)
        if commit == "ggp01":
            return _result(SignalStatus.PASS, commit=commit)
        return _result(SignalStatus.INCONCLUSIVE, commit=commit)

    search, repo, adapter = _build_search(eval_side_effect=evaluate)
    out = search.localize_regression(candidate, _signal(), max_back_steps=50)

    # Phase 3 ran (linear).
    assert out.evidence["search_phase3_mode"] in {"linear", "bisect_fallback_linear"}
    rh = out.evidence["reference_hint"]
    # The unresolvable SHA was attempted and skipped.
    assert any(a.get("reason") == "unresolvable" for a in rh["attempts"])


def test_reference_hint_min_confidence_skips_low_conf_hints():
    """An "issue" hint (confidence 0.4) must be skipped when min_confidence=0.5."""
    candidate = _candidate(message="Fixes #1234")  # only an issue ref, conf=0.4

    eval_seq = []

    def evaluate(rp, commit, signal, profile):
        eval_seq.append(commit)
        if commit == "fix01":
            return _result(SignalStatus.PASS, commit=commit)
        if commit == "par01":
            return _result(SignalStatus.FAIL, commit=commit)
        if commit == "ggp01":
            return _result(SignalStatus.PASS, commit=commit)
        return _result(SignalStatus.INCONCLUSIVE, commit=commit)

    # min_confidence is 0.5 by default; issue hints are 0.4 -> skipped.
    search, repo, adapter = _build_search(eval_side_effect=evaluate)
    out = search.localize_regression(candidate, _signal(), max_back_steps=5)

    # Phase 3 walked normally.
    assert out.evidence["search_phase3_mode"] in {"linear", "bisect_fallback_linear"}
    # No hint attempts (issue refs have no SHA so nothing to try).
    rh = out.evidence.get("reference_hint", {})
    if rh:
        assert all(a.get("skipped") for a in rh.get("attempts", []))
