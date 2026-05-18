"""Helpers for comparing `RegressionResult` rows to labeled expectations (closed-world style)."""

from __future__ import annotations

from typing import Any, Dict, Tuple

from payhorizon.core.base.models import RegressionResult


def result_matches_expectation(result: RegressionResult, expected: Dict[str, Any]) -> Tuple[bool, str]:
    """Return (True, '') if ``result`` satisfies all keys given in ``expected``.

    Supported keys:

      - ``status`` (exact string match)

      - ``working_commit``, ``inducing_commit`` when not None in ``expected``

    Useful for tiny golden checks and future benchmark drivers.
    """
    if not expected:
        return True, ""
    exp_status = expected.get("status")
    if exp_status is not None and result.status != exp_status:
        return False, f"status wanted {exp_status!r}; got {result.status!r}"
    if "working_commit" in expected and expected["working_commit"] != result.working_commit:
        return (
            False,
            f"working_commit wanted {expected['working_commit']!r}; got {result.working_commit!r}",
        )
    if "inducing_commit" in expected and expected["inducing_commit"] != result.inducing_commit:
        return (
            False,
            f"inducing_commit wanted {expected['inducing_commit']!r}; got {result.inducing_commit!r}",
        )
    return True, ""
