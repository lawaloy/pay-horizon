import json
from pathlib import Path

from payhorizon.core.dataset.dataset_writer import (
    DatasetWriter,
    compact_evidence,
    minimal_evidence,
)
from payhorizon.core.base.models import RegressionResult


def _row(status="SKIPPED"):
    return RegressionResult(
        fixing_commit="abc",
        inducing_commit=None,
        working_commit=None,
        signal_name="s",
        status=status,
        evidence={"k": "v"},
    )


def test_dataset_writer_truncates_by_default(tmp_path):
    outp = tmp_path / "out.jsonl"
    outp.write_text("stale line\n", encoding="utf-8")
    DatasetWriter(str(outp))
    assert outp.read_text(encoding="utf-8") == ""


def test_dataset_writer_resume_appends_without_truncating(tmp_path):
    outp = tmp_path / "out.jsonl"
    outp.write_text('{"pre": true}\n', encoding="utf-8")
    w = DatasetWriter(str(outp), append=True)
    w.write(_row())
    lines = outp.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == {"pre": True}
    assert json.loads(lines[1])["status"] == "SKIPPED"


def test_dataset_writer_resume_skips_duplicate_fixing_commit_and_signal(tmp_path):
    outp = tmp_path / "r.jsonl"
    outp.write_text(
        json.dumps(
            {
                "fixing_commit": "a" * 40,
                "inducing_commit": None,
                "working_commit": None,
                "signal_name": "changed_tests",
                "status": "OLD",
                "evidence": {},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    w = DatasetWriter(str(outp), append=True)
    w.write(
        RegressionResult(
            fixing_commit="a" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="changed_tests",
            status="NEW_SHOULD_NOT_APPEAR",
            evidence={"k": "v"},
        )
    )
    lines = outp.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["status"] == "OLD"


def test_compact_evidence_strips_streams_and_slims_signal():
    ev = {
        "fix_result": {
            "status": "PASS",
            "exit_code": 0,
            "stdout": "lots of rspec\n" * 100,
            "stderr": "",
            "command": "rspec",
        },
        "signal": {
            "name": "generated_source_check_x",
            "kind": "generated_source_check",
            "source_checks": [
                {"path": "app/a.tsx", "markers": ["x" * 200, "y" * 200]},
            ],
        },
        "telemetry": {
            "phases_seconds": {"a": 1, "b": 2},
            "total_seconds": 99.5,
        },
    }
    out = compact_evidence(ev)
    assert "stdout" not in out["fix_result"]
    assert "stderr" not in out["fix_result"]
    assert out["fix_result"]["exit_code"] == 0
    assert out["signal"]["source_check_count"] == 1
    assert "source_check_paths" not in out["signal"]
    assert "markers" not in str(out["signal"])
    assert out["telemetry"] == {"total_seconds": 99.5}


def test_minimal_evidence_drops_phase3_bulk():
    ev = compact_evidence(
        {
            "candidate_message": "x" * 600,
            "phase3_chain": [{"depth": 1, "commit_short": "abc"}] * 100,
            "phase3_steps": [{"index": 1, "status": "PASS"}],
            "lineage": {"fix_commit_parents": ["p1"]},
            "fix_result": {
                "status": "PASS",
                "exit_code": 0,
                "duration_seconds": 1.0,
                "metadata": {
                    "matched_paths": ["a", "b"],
                    "missing_paths": [],
                    "outcome_kind": "PASS_BLOB_MARKERS_FOUND",
                },
            },
            "replay_validation": {
                "replay_ok": True,
                "replay_checks": {
                    "fix": {"passed": True, "trials": [{"status": "PASS"}]},
                },
            },
            "telemetry": {"total_seconds": 12.3},
        }
    )
    out = minimal_evidence(ev)
    assert "phase3_steps" not in out
    assert out.get("phase3_chain_length") == 100
    assert "lineage" not in out
    assert out["candidate_message_truncated"] is True
    assert out["fix_result"]["matched_path_count"] == 2
    assert out["replay_validation"] == {"replay_ok": True, "fix_passed": True}


def test_dataset_writer_compact_mode(tmp_path):
    outp = tmp_path / "c.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="compact",
        persist_evidence_audit="false",
    )
    w.write(
        RegressionResult(
            fixing_commit="abc",
            inducing_commit=None,
            working_commit=None,
            signal_name="s",
            status="OK",
            evidence={
                "fix_result": {
                    "status": "PASS",
                    "exit_code": 0,
                    "stdout": "noise",
                    "stderr": "",
                },
            },
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "stdout" not in row["evidence"]["fix_result"]


def test_dataset_writer_minimal_mode(tmp_path):
    outp = tmp_path / "m.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="minimal",
        persist_evidence_audit="false",
    )
    w.write(
        RegressionResult(
            fixing_commit="abc",
            inducing_commit=None,
            working_commit=None,
            signal_name="s",
            status="REGRESSION_FOUND",
            evidence={
                "phase3_steps": [{"i": 1}],
                "phase3_chain": [{"commit_short": "c0"}],
                "fix_result": {"status": "PASS", "exit_code": 0},
            },
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "phase3_steps" not in row["evidence"]
    assert row["evidence"].get("phase3_step_count") == 1
    assert "evidence_audit_path" not in row


def test_evidence_audit_minimal_auto_writes_sidecar(tmp_path):
    scan = "ab12cd34ef"
    fix = "d" * 40
    outp = tmp_path / "mine.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="minimal",
        persist_evidence_audit="auto",
        scan_id=scan,
    )
    ev = {"phase3_steps": [{"probe": True}], "fix_result": {"status": "PASS"}}
    w.write(
        RegressionResult(
            fixing_commit=fix,
            inducing_commit=None,
            working_commit=None,
            signal_name="sig/x",
            status="REGRESSION_FOUND",
            evidence=ev,
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "evidence_audit_path" in row
    ap = (outp.parent / row["evidence_audit_path"]).resolve()
    assert ap.is_file()
    audit = json.loads(ap.read_text(encoding="utf-8"))
    assert audit["schema_version"] == 1
    assert audit["scan_id"] == scan
    assert audit["evidence"]["phase3_steps"] == [{"probe": True}]


def test_jsonl_omits_changed_files(tmp_path):
    """JSONL rows must not embed ``changed_files`` lists (large commits)."""
    outp = tmp_path / "x.jsonl"
    w = DatasetWriter(str(outp), evidence_detail="full", persist_evidence_audit="false")
    files = [f"f{i}.rb" for i in range(50)]
    w.write(
        RegressionResult(
            fixing_commit="a" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="sig",
            status="OK",
            evidence={"changed_files": files, "note": "keep"},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "changed_files" not in row["evidence"]
    assert "changed_files_count" not in row["evidence"]
    assert row["evidence"]["note"] == "keep"


def test_jsonl_omits_fix_test_paths(tmp_path):
    """JSONL rows must not embed ``fix_test_paths`` (wide test selections)."""
    outp = tmp_path / "ftp.jsonl"
    w = DatasetWriter(str(outp), evidence_detail="full", persist_evidence_audit="false")
    paths = [f"spec/x_{i}_spec.rb" for i in range(30)]
    w.write(
        RegressionResult(
            fixing_commit="a" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="changed_tests",
            status="OK",
            evidence={"fix_test_paths": paths, "note": "k"},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "fix_test_paths" not in row["evidence"]
    assert row["evidence"]["note"] == "k"


def test_jsonl_omits_source_check_paths_in_signal(tmp_path):
    """JSONL must not embed ``signal.source_check_paths`` (full evidence_detail)."""
    outp = tmp_path / "scp.jsonl"
    w = DatasetWriter(str(outp), evidence_detail="full", persist_evidence_audit="false")
    w.write(
        RegressionResult(
            fixing_commit="a" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="generated_source_check_x",
            status="OK",
            evidence={
                "signal": {
                    "name": "generated_source_check_x",
                    "kind": "generated_source_check",
                    "source_check_paths": ["a.tsx", "b.tsx"],
                    "source_check_count": 2,
                }
            },
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "source_check_paths" not in row["evidence"]["signal"]
    assert row["evidence"]["signal"]["source_check_count"] == 2


def test_evidence_audit_retains_changed_files_list(tmp_path):
    scan = "scan1"
    fix = "b" * 40
    outp = tmp_path / "mine.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="minimal",
        persist_evidence_audit="auto",
        scan_id=scan,
    )
    files = ["a.rb", "b.rb"]
    w.write(
        RegressionResult(
            fixing_commit=fix,
            inducing_commit=None,
            working_commit=None,
            signal_name="s",
            status="OK",
            evidence={"changed_files": files},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "changed_files" not in row["evidence"]
    assert "changed_files_count" not in row["evidence"]
    ap = (outp.parent / row["evidence_audit_path"]).resolve()
    audit = json.loads(ap.read_text(encoding="utf-8"))
    assert audit["evidence"]["changed_files"] == files


def test_evidence_audit_retains_fix_test_paths(tmp_path):
    scan = "scan_ftp"
    fix = "c" * 40
    outp = tmp_path / "mine.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="minimal",
        persist_evidence_audit="auto",
        scan_id=scan,
    )
    paths = ["spec/a_spec.rb", "spec/b_spec.rb"]
    w.write(
        RegressionResult(
            fixing_commit=fix,
            inducing_commit=None,
            working_commit=None,
            signal_name="changed_tests",
            status="OK",
            evidence={"fix_test_paths": paths},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "fix_test_paths" not in row["evidence"]
    ap = (outp.parent / row["evidence_audit_path"]).resolve()
    audit = json.loads(ap.read_text(encoding="utf-8"))
    assert audit["evidence"]["fix_test_paths"] == paths


def test_evidence_audit_full_auto_skips_sidecar(tmp_path):
    outp = tmp_path / "f.jsonl"
    w = DatasetWriter(str(outp), evidence_detail="full", persist_evidence_audit="auto")
    w.write(
        RegressionResult(
            fixing_commit="e" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="t",
            status="OK",
            evidence={"phase3_steps": [1, 2]},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert "evidence_audit_path" not in row
    assert row["evidence"]["phase3_steps"] == [1, 2]
    assert not (outp.parent / "cache" / "evidence_audits").exists()


def test_evidence_audit_true_duplicates_full_jsonl(tmp_path):
    outp = tmp_path / "dup.jsonl"
    w = DatasetWriter(
        str(outp),
        evidence_detail="full",
        persist_evidence_audit="true",
        scan_id="runz",
    )
    w.write(
        RegressionResult(
            fixing_commit="c" * 40,
            inducing_commit=None,
            working_commit=None,
            signal_name="sn",
            status="OK",
            evidence={"heavy": [1, 2, 3]},
        )
    )
    row = json.loads(outp.read_text(encoding="utf-8").strip())
    assert row["evidence"]["heavy"] == [1, 2, 3]
    assert row["evidence_audit_path"].startswith("cache/evidence_audits/runz/")
