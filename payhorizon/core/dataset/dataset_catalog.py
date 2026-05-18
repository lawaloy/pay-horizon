"""JSONL dataset helpers for ``scan`` outputs."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple


REQUIRED_FIELDS = ("fixing_commit", "signal_name", "status")


def validate_regression_row(obj: Any) -> List[str]:
    """Return validation issue strings for one decoded JSON row (non-empty iff invalid)."""
    errs: List[str] = []
    if not isinstance(obj, dict):
        return ["record is not a JSON object"]

    for key in REQUIRED_FIELDS:
        val = obj.get(key)
        if not isinstance(val, str) or not val.strip():
            errs.append(f"missing or invalid {key!r}")

    if "evidence" in obj and not isinstance(obj["evidence"], dict):
        errs.append("evidence must be an object when present")

    for opt_key in ("inducing_commit", "working_commit"):
        if opt_key not in obj:
            continue
        val = obj[opt_key]
        if val is not None and (not isinstance(val, str)):
            errs.append(f"{opt_key} must be string or null")

    return errs


def iterate_json_objects(path: Path) -> Iterable[Tuple[int, Dict[str, Any]]]:
    """Yield (line_number, parsed_object) skipping blank lines."""
    raw = path.read_text(encoding="utf-8").splitlines()
    for lineno, line in enumerate(raw, start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {lineno}: invalid JSON: {exc}") from exc
        yield lineno, obj


def validate_dataset_file(path_str: str) -> Tuple[int, int, List[str]]:
    """Return (ok_lines, bad_lines, error_messages describing first issues)."""
    path = Path(path_str).expanduser()
    messages: List[str] = []
    ok = bad = 0
    try:
        for lineno, obj in iterate_json_objects(path):
            errs = validate_regression_row(obj)
            if errs:
                bad += 1
                if len(messages) < 20:
                    messages.append(f"line {lineno}: " + "; ".join(errs))
            else:
                ok += 1
    except FileNotFoundError:
        messages.append(f"no such file: {path}")
    except ValueError as exc:
        messages.append(str(exc))
    except OSError as exc:
        messages.append(str(exc))

    return ok, bad, messages


def summarize_dataset(path_str: str) -> Tuple[int, Counter]:
    """Return (total_rows, Counter by status field). Blank lines skipped."""
    path = Path(path_str).expanduser()
    statuses: Counter = Counter()
    n = 0
    for _, obj in iterate_json_objects(path):
        n += 1
        s = obj.get("status") if isinstance(obj, dict) else None
        if isinstance(s, str) and s:
            statuses[s] += 1
        else:
            statuses["__missing_status__"] += 1
    return n, statuses


def merge_jsonl_files(
    destination: Path, sources: Iterable[Path], *, truncate: bool = False
) -> int:
    """Copy non-empty lines from ``sources`` into ``destination`` (append unless truncate).

    Returns the number of lines written.
    """
    dest = destination.expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if truncate else "a"
    total = 0
    with dest.open(mode, encoding="utf-8") as out:
        for src_path in sources:
            sp = Path(src_path).expanduser()
            for line in sp.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    out.write(line + "\n")
                    total += 1
    return total
