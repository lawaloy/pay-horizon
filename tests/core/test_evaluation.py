"""Tests for `payhorizon.evaluation` label-matching helpers."""

from payhorizon.core.base.models import RegressionResult
from payhorizon.evaluation import result_matches_expectation


def _row(*, status="REGRESSION_FOUND", working="w1", inducing="i1"):
    return RegressionResult(
        fixing_commit="fx",
        inducing_commit=inducing,
        working_commit=working,
        signal_name="s",
        status=status,
        evidence={},
    )


def test_result_matches_expectation_status_and_commits():
    r = _row()

    ok, err = result_matches_expectation(
        r,
        {
            "status": "REGRESSION_FOUND",
            "working_commit": "w1",
            "inducing_commit": "i1",
        },
    )

    assert ok and err == ""


def test_result_matches_expectation_reports_mismatch():
    r = _row(status="EXCEEDED_SEARCH_DEPTH")

    ok, err = result_matches_expectation(r, {"status": "REGRESSION_FOUND"})

    assert not ok
    assert "status" in err
