"""Tests for scan exclusive lock (one process per output JSONL)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from payhorizon.core.lifecycle.scan_lock import (
    ScanLockError,
    drop_scan_lock,
    take_scan_lock,
)


def test_take_and_drop_scan_lock_roundtrip(tmp_path):
    out = tmp_path / "out" / "run.jsonl"
    lock = take_scan_lock(str(out), str(tmp_path / "p.yaml"), tmp_path / "repo")
    assert lock.is_file()
    data = json.loads(lock.read_text(encoding="utf-8"))
    assert data["pid"] == os.getpid()
    drop_scan_lock(lock)
    assert not lock.is_file()


def test_second_scan_raises_when_lock_holder_alive(tmp_path):
    out = tmp_path / "out" / "run.jsonl"
    other_pid = os.getpid() + 999999
    out.parent.mkdir(parents=True)
    lock_path = out.parent / ".payhorizon_scan.lock"
    lock_path.write_text(
        json.dumps(
            {
                "pid": other_pid,
                "started": "x",
                "profile": "p.yaml",
                "output": str(out.resolve()),
                "repo": str(tmp_path / "repo"),
                "executable": "fake-python",
            }
        ),
        encoding="utf-8",
    )

    with patch(
        "payhorizon.core.lifecycle.scan_lock._process_exists",
        return_value=True,
    ):
        with pytest.raises(ScanLockError) as ei:
            take_scan_lock(str(out), str(tmp_path / "p.yaml"), tmp_path / "repo")
        assert "Another scan is already running" in str(ei.value)


def test_stale_lock_stolen_when_pid_dead(tmp_path):
    out = tmp_path / "out" / "run.jsonl"
    out.parent.mkdir(parents=True)
    lock_path = out.parent / ".payhorizon_scan.lock"
    lock_path.write_text(
        json.dumps(
            {
                "pid": 999999001,
                "started": "x",
                "profile": "old.yaml",
                "output": str(out.resolve()),
                "repo": str(tmp_path / "repo"),
                "executable": "x",
            }
        ),
        encoding="utf-8",
    )
    with patch(
        "payhorizon.core.lifecycle.scan_lock._process_exists",
        return_value=False,
    ):
        lp = take_scan_lock(str(out), str(tmp_path / "fresh.yaml"), tmp_path / "repo")
    payload = json.loads(lp.read_text(encoding="utf-8"))
    assert payload["pid"] == os.getpid()
    assert "fresh.yaml" in payload["profile"]
    drop_scan_lock(lp)
