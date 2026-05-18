"""Tests for regression JSONL helpers."""

from pathlib import Path

from payhorizon.core.dataset.dataset_catalog import (
    merge_jsonl_files,
    summarize_dataset,
    validate_dataset_file,
    validate_regression_row,
)


def test_validate_regression_row_ok():
    assert (
        validate_regression_row(
            {"fixing_commit": "a", "signal_name": "s", "status": "REGRESSION_FOUND"}
        )
        == []
    )


def test_validate_regression_row_missing_required():
    errs = validate_regression_row({"fixing_commit": "a"})
    assert any("signal_name" in e for e in errs)


def test_validate_evidence_must_be_object():
    errs = validate_regression_row(
        {
            "fixing_commit": "a",
            "signal_name": "s",
            "status": "x",
            "evidence": "not-a-dict",
        }
    )
    assert errs


def test_validate_dataset_file_counts(tmp_path: Path):
    p = tmp_path / "rows.jsonl"
    p.write_text(
        '{"fixing_commit":"h1","signal_name":"s","status":"A"}\n'
        '{"fixing_commit":"","signal_name":"","status":""}\n',
        encoding="utf-8",
    )
    ok, bad, msgs = validate_dataset_file(str(p))
    assert ok == 1 and bad == 1
    assert msgs


def test_summarize_dataset(tmp_path: Path):
    p = tmp_path / "rows.jsonl"
    p.write_text(
        '{"fixing_commit":"a","signal_name":"s","status":"X"}\n'
        '{"fixing_commit":"b","signal_name":"t","status":"X"}\n'
        '{"n":3}\n',
        encoding="utf-8",
    )
    total, ctr = summarize_dataset(str(p))
    assert total == 3
    assert ctr["X"] == 2
    assert ctr["__missing_status__"] == 1


def test_merge_jsonl_appends_then_truncates(tmp_path: Path):
    dest = tmp_path / "out.jsonl"
    dest.write_text('{"legacy":1}\n', encoding="utf-8")
    a = tmp_path / "a.jsonl"
    a.write_text(
        '{"fixing_commit":"x","signal_name":"y","status":"FOUND"}\n\n',
        encoding="utf-8",
    )
    n1 = merge_jsonl_files(dest, [a], truncate=False)
    assert n1 == 1
    text = dest.read_text(encoding="utf-8")
    assert "legacy" in text and "FOUND" in text

    n2 = merge_jsonl_files(dest, [a], truncate=True)
    assert n2 == 1
    text2 = dest.read_text(encoding="utf-8")
    assert "legacy" not in text2
