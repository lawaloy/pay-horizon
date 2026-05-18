from pathlib import Path

import yaml

from payhorizon.core.base.models import RegressionResult, SignalResult, SignalStatus
from payhorizon.core.base.trial_utils import trials_pass
from payhorizon.evaluation import result_matches_expectation


ROOT = Path(__file__).resolve().parent.parent / "fixtures" / "regression_closed_world.yaml"


def test_closed_world_fixture_matches_synthetic_ROW():
    spec = yaml.safe_load(ROOT.read_text(encoding="utf-8"))["scenarios"][0]["expectation"]

    synth = RegressionResult(
        fixing_commit="fix01",
        inducing_commit="par01",
        working_commit="wk",
        signal_name="s",
        status="REGRESSION_FOUND",
        evidence={"lineage": {"traversal": "first_parent_only"}},
    )

    ok, msg = result_matches_expectation(synth, spec)
    assert ok, msg


def test_trials_pass_all_pass_requires_unanimous():
    runs = [
        SignalResult(SignalStatus.PASS, "", "s", "c", 0),
        SignalResult(SignalStatus.PASS, "", "s", "c", 0),
    ]
    assert trials_pass(SignalStatus.PASS, runs, "all_pass")


def test_trials_pass_majority_requires_strict_gt_half():
    two_pass_one_fail = [
        SignalResult(SignalStatus.PASS, "", "s", "c", 0),
        SignalResult(SignalStatus.PASS, "", "s", "c", 0),
        SignalResult(SignalStatus.FAIL, "", "s", "c", 1),
    ]
    assert trials_pass(SignalStatus.PASS, two_pass_one_fail, "majority")
    assert not trials_pass(SignalStatus.PASS, two_pass_one_fail, "all_pass")

    twofail_onepass = [
        SignalResult(SignalStatus.FAIL, "", "s", "c", 1),
        SignalResult(SignalStatus.FAIL, "", "s", "c", 1),
        SignalResult(SignalStatus.PASS, "", "s", "c", 0),
    ]
    assert trials_pass(SignalStatus.FAIL, twofail_onepass, "majority")
