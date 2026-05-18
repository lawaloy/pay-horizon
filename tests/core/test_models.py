from payhorizon.core.base.models import SignalStatus


def test_status_values():
    assert SignalStatus.PASS.value == "PASS"
    assert SignalStatus.FAIL.value == "FAIL"
    assert SignalStatus.INCONCLUSIVE.value == "INCONCLUSIVE"
