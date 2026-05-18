"""Exclusive lock for ``payhorizon scan`` so two processes cannot share one output JSONL."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class ScanLockError(Exception):
    """Another scan already holds the lock for this output path."""


def concurrent_scans_allowed() -> bool:
    v = os.environ.get("PAYHORIZON_ALLOW_CONCURRENT_SCANS", "").strip().lower()
    return v in ("1", "true", "yes")


def _process_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes  # local import: tests patch platform only on some builds

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        ctypes.windll.kernel32.CloseHandle(h)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_lock(lock_path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = lock_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def _steal_if_stale(lock_path: Path) -> bool:
    """Return True if ``lock_path`` was removed so the caller can retry create."""
    data = _read_lock(lock_path)
    if data is None:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            return False
        return True
    try:
        pid = int(data.get("pid", 0))
    except (TypeError, ValueError):
        pid = 0
    if not _process_exists(pid):
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            return False
        return True
    return False


def _busy_message(holder: Dict[str, Any]) -> str:
    pid = holder.get("pid", "?")
    exe = holder.get("executable") or "?"
    out = holder.get("output") or "?"
    started = holder.get("started") or "?"
    return (
        f"Another scan is already running for this output (pid={pid}, started={started}).\n"
        f"  interpreter: {exe}\n"
        f"  output: {out}\n"
        "Stop that process, or set PAYHORIZON_ALLOW_CONCURRENT_SCANS=1 to bypass "
        "(not recommended — you may corrupt JSONL / Git state)."
    )


def take_scan_lock(output_path: str, profile_path: str, repo_path: Path) -> Path:
    """Create ``.payhorizon_scan.lock`` next to the output JSONL.

    Raises:
        ScanLockError: lock is held by a live process.
    """
    out = Path(output_path).expanduser().resolve()
    lock_path = out.parent / ".payhorizon_scan.lock"
    payload = {
        "pid": os.getpid(),
        "started": datetime.now(timezone.utc).isoformat(),
        "profile": str(Path(profile_path).expanduser().resolve()),
        "output": str(out),
        "repo": str(Path(repo_path).expanduser().resolve()),
        "executable": sys.executable,
    }
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            with open(lock_path, "x", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
            return lock_path
        except FileExistsError:
            if attempt == 0 and _steal_if_stale(lock_path):
                continue
            holder = _read_lock(lock_path) or {}
            raise ScanLockError(_busy_message(holder)) from None


def drop_scan_lock(lock_path: Optional[Path]) -> None:
    """Remove lock file if we created it (matching pid)."""
    if lock_path is None or not lock_path.is_file():
        return
    try:
        data = _read_lock(lock_path)
        if data and int(data.get("pid", -1)) == os.getpid():
            lock_path.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError):
        pass
