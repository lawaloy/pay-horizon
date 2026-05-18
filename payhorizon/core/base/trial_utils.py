"""Shared trial / consensus helpers for sandwich and replay validation."""

from __future__ import annotations

from typing import List

from .models import SignalResult, SignalStatus


def trials_pass(expect: SignalStatus, results: List[SignalResult], policy: str) -> bool:
    """Return True if ``results`` meet ``expect`` under ``policy``.

    Policies:
      - ``all_pass`` (default): every trial must equal ``expect``.
      - ``majority``: strictly more than half the trials equal ``expect``.
    """
    if not results:
        return False
    policy = policy or "all_pass"
    if policy == "majority":
        hits = sum(1 for r in results if r.status == expect)
        return hits > len(results) // 2
    return all(r.status == expect for r in results)
