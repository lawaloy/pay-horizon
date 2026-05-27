"""`payhorizon dataset` subcommands."""

from __future__ import annotations

from pathlib import Path

from payhorizon.core.dataset.dataset_catalog import merge_jsonl_files, summarize_dataset, validate_dataset_file


def dataset_validate_cli(jsonl_path: str, max_messages: int) -> int:
    ok, bad, msgs = validate_dataset_file(jsonl_path)
    shown = msgs[:max_messages]
    for m in shown:
        print(m)
    print(f"valid_lines={ok} invalid_lines={bad}")
    if bad or any("no such file" in m for m in msgs):
        return 1
    return 0


def dataset_summarize_cli(jsonl_path: str) -> int:
    path = Path(jsonl_path).expanduser()
    if not path.is_file():
        print(f"no such file: {path}")
        return 1
    try:
        n, counts = summarize_dataset(str(path))
    except ValueError as exc:
        print(exc)
        return 1
    print(f"rows={n}")
    for label, ct in counts.most_common():
        print(f"  {label}: {ct}")
    return 0


def dataset_merge_cli(dest: str, inputs: list[str], truncate: bool) -> int:
    out = Path(dest)
    n = merge_jsonl_files(out, [Path(i) for i in inputs], truncate=truncate)
    print(f"wrote {n} non-empty lines -> {out.expanduser().resolve()}")
    return 0
