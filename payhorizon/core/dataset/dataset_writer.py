from __future__ import annotations

import json
import re
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

from ..base.models import RegressionResult


_EVIDENCE_AUDIT_SCHEMA_VERSION = 1


def _jsonl_row_evidence_omit_changed_paths(evidence: Any) -> Any:
    """Remove bulky path lists from JSONL ``evidence`` — large commits and wide
    test selections can list many paths per line. Stripped keys:

    - ``changed_files`` / ``changed_files_more`` (diff paths)
    - ``fix_test_paths`` (selected tests / touched paths; duplicates ``signal``)
    - ``signal.source_check_paths`` (if present; counts stay via
      :func:`_brief_signal` ``source_check_count``)

    Full payloads remain in ``cache/evidence_audits/*.json`` when audit
    persistence is enabled.
    """
    if not isinstance(evidence, dict):
        return evidence
    ev = dict(evidence)
    ev.pop("changed_files_more", None)
    ev.pop("changed_files", None)
    ev.pop("fix_test_paths", None)
    sig = ev.get("signal")
    if isinstance(sig, dict):
        sig = dict(sig)
        sig.pop("source_check_paths", None)
        ev["signal"] = sig
    return ev


def _load_written_keys_from_jsonl(path: Path) -> Set[Tuple[str, str]]:
    """(fixing_commit, signal_name) pairs already on disk for append/resume dedup."""

    keys: Set[Tuple[str, str]] = set()
    if not path.is_file():
        return keys
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return keys
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        fc = obj.get("fixing_commit")
        sn = obj.get("signal_name")
        if isinstance(fc, str) and fc and isinstance(sn, str) and sn:
            keys.add((fc, sn))
    return keys


def _safe_audit_filename_segment(name: str, *, max_len: int = 160) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "").strip()).strip("_")
    if not slug:
        slug = "signal"
    return slug[:max_len]


def _posix_relative(path: Path) -> str:
    """Normalize to forward slashes for JSON consumers (POSIX relative path)."""

    parts = path.as_posix().split("/")
    return "/".join(p for p in parts if p and p != ".")


def atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomic replace (tmp in same dir) — safe for concurrent readers."""

    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        delete=False,
        dir=str(path.parent),
        prefix=path.name + ".",
        suffix=".tmp",
    ) as fh:
        fh.write(encoded)
        tmp_name = fh.name
    Path(tmp_name).replace(path)


def compact_evidence(evidence: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Shrink JSONL ``evidence`` for human review and smaller git diffs.

    Drops captured ``stdout``/``stderr`` from nested probe payloads (while
    keeping exit codes, durations, and metadata), replaces bulky
    ``generated_source_check`` signals with a count-only summary (path lists
    are not emitted on JSONL rows), and keeps only high-signal ``telemetry``
    keys (e.g. ``total_seconds``).
    """
    if not evidence:
        return {}
    data = deepcopy(evidence)
    data = _strip_stdout_stderr_recursive(data)
    if "signal" in data:
        data["signal"] = _brief_signal(data["signal"])
    if "telemetry" in data and isinstance(data["telemetry"], dict):
        tel = data["telemetry"]
        keep_keys = ("total_seconds", "sandwich_trials_used", "triage_only")
        slim = {k: tel[k] for k in keep_keys if k in tel}
        if slim:
            data["telemetry"] = slim
        else:
            del data["telemetry"]
    return data


def _strip_stdout_stderr_recursive(obj: Any) -> Any:
    if isinstance(obj, dict):
        if "stdout" in obj and "stderr" in obj and "status" in obj:
            return {
                k: _strip_stdout_stderr_recursive(v)
                for k, v in obj.items()
                if k not in ("stdout", "stderr")
            }
        return {k: _strip_stdout_stderr_recursive(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_strip_stdout_stderr_recursive(v) for v in obj]
    return obj


def _brief_signal(signal: Any) -> Any:
    if not isinstance(signal, dict):
        return signal
    kind = signal.get("kind") or signal.get("type")
    name = signal.get("name")
    if kind == "generated_source_check":
        raw = signal.get("source_checks")
        checks = raw if isinstance(raw, list) else []
        return {
            "name": name,
            "kind": "generated_source_check",
            "source_check_count": len(checks),
        }
    out: Dict[str, Any] = {}
    if name is not None:
        out["name"] = name
    cmd = signal.get("command")
    if isinstance(cmd, str):
        out["command"] = cmd
    tf = signal.get("test_files")
    if isinstance(tf, list) and tf:
        out["test_files"] = tf
    elif isinstance(signal.get("test_file"), str) and signal["test_file"]:
        out["test_file"] = signal["test_file"]
    return out


def minimal_evidence(evidence: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Very small ``evidence`` object for JSONL — comparable to summary exports.

    Builds on :func:`compact_evidence` (no raw streams, brief ``signal``),
    then drops voluminous internals: ``phase3_steps``, ``phase3_chain``,
    ``lineage``, nested ``replay_validation.replay_checks`` trials,
    heavyweight ``sandwich_validation`` / ``reference_hint.attempts`` payloads,
    ``fix_result`` / ``parent_result`` keep only ``status``, exit/duration SHAs,
    heuristic flags, path counts—not ``command``, ``outcome_kind``,
    ``step_seconds``, or overlay mode (those live in ``cache/evidence_audits``
    when enabled).

    Use ``output.evidence_detail: minimal`` when the dataset feed should look
    like a flat regression table rather than an audit bundle. For full phase-3
    step logs and replay trial traces, keep ``compact`` or ``full``.
    """
    if not evidence:
        return {}
    base = compact_evidence(evidence)
    out: Dict[str, Any] = {}

    for key in ("reason", "error"):
        if key in base:
            out[key] = base[key]

    msg = base.get("candidate_message")
    if isinstance(msg, str):
        if len(msg) > 480:
            out["candidate_message"] = msg[:480] + "…"
            out["candidate_message_truncated"] = True
        else:
            out["candidate_message"] = msg

    if isinstance(base.get("signal"), dict):
        out["signal"] = base["signal"]

    tel = base.get("telemetry")
    if isinstance(tel, dict):
        if "total_seconds" in tel:
            out["total_seconds"] = tel["total_seconds"]
        if "sandwich_trials_used" in tel:
            out["sandwich_trials_used"] = tel["sandwich_trials_used"]
        if "triage_only" in tel:
            out["triage_only"] = tel["triage_only"]

    for key in (
        "search_terminator",
        "phase3_terminator",
        "search_phase3_mode",
        "phase3_probe_budget",
        "phase3_budget_exhausted",
        "phase3_unique_commits_probed",
        "phase3_probe_tally",
    ):
        if key in base:
            out[key] = base[key]

    steps = base.get("phase3_steps")
    if isinstance(steps, list):
        out["phase3_step_count"] = len(steps)

    chain = base.get("phase3_chain")
    if isinstance(chain, list) and chain:
        out["phase3_chain_length"] = len(chain)
        first, last = chain[0], chain[-1]
        if isinstance(first, dict) and first.get("commit_short"):
            out["phase3_chain_head_short"] = first.get("commit_short")
        if isinstance(last, dict) and last.get("commit_short"):
            out["phase3_chain_tail_short"] = last.get("commit_short")

    sw = base.get("search_window")
    if isinstance(sw, dict):
        slim_sw: Dict[str, Any] = {}
        for k in (
            "max_back_steps",
            "max_boundary_evaluations",
            "bisect_requested",
            "certify_phase3_linear",
            "short_circuited_by_reference_hint",
            "phase3_primary_chain_exhausted",
            "phase3_terminator",
        ):
            if k in sw:
                slim_sw[k] = sw[k]
        if slim_sw:
            out["search_window"] = slim_sw

    fr = base.get("fix_result")
    if isinstance(fr, dict):
        out["fix_result"] = _minimal_signal_result(fr)
    pr = base.get("parent_result")
    if isinstance(pr, dict):
        out["parent_result"] = _minimal_signal_result(pr)

    sv = base.get("sandwich_validation")
    if isinstance(sv, dict):
        n = sv.get("sandwich_trials")
        if n is not None:
            out["sandwich_trials"] = n

    rv = base.get("replay_validation")
    if isinstance(rv, dict):
        mr = _minimal_replay_validation(rv)
        if mr:
            out["replay_validation"] = mr

    rh = base.get("reference_hint")
    if isinstance(rh, dict):
        matched = rh.get("matched")
        if isinstance(matched, dict) and matched.get("matched_sha"):
            out["reference_hint_matched_sha"] = matched["matched_sha"]
        elif rh.get("attempts"):
            out["reference_hint_attempted"] = True

    return out


def _minimal_signal_result(d: Dict[str, Any]) -> Dict[str, Any]:
    """Surface only what summary tables need; full ``command`` / ``outcome_kind`` /
    ``step_seconds`` / transplant overlay detail stay in the audit sidecar
    (``cache/evidence_audits/``).
    """
    row: Dict[str, Any] = {}
    for k in ("status", "exit_code", "duration_seconds", "commit_hash", "signal_name"):
        if k in d and d[k] is not None:
            row[k] = d[k]
    md = d.get("metadata")
    if isinstance(md, dict):
        for k in ("heuristic", "signal_kind"):
            if k in md:
                row[k] = md[k]
        mp = md.get("matched_paths")
        if isinstance(mp, list):
            row["matched_path_count"] = len(mp)
        mpp = md.get("missing_paths")
        if isinstance(mpp, list):
            row["missing_path_count"] = len(mpp)
    return row


def _minimal_replay_validation(rv: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    if "replay_ok" in rv:
        summary["replay_ok"] = rv["replay_ok"]
    checks = rv.get("replay_checks")
    if not isinstance(checks, dict):
        return summary
    for role in ("fix", "parent", "inducing", "working"):
        c = checks.get(role)
        if isinstance(c, dict) and "passed" in c:
            summary[f"{role}_passed"] = c["passed"]
    return summary


class DatasetWriter:
    def __init__(
        self,
        output_path: str,
        *,
        append: bool = False,
        evidence_detail: str = "full",
        persist_evidence_audit: str = "auto",
        scan_id: Optional[str] = None,
    ):
        self.output_path = Path(output_path).expanduser().resolve()
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        # Parent of *.jsonl: used for resolving ``cache/evidence_audits`` paths.
        self._output_parent = self.output_path.parent

        self._persist_mode = (
            str(persist_evidence_audit).strip().lower()
            if persist_evidence_audit
            else "auto"
        )
        if self._persist_mode not in ("auto", "true", "false"):
            self._persist_mode = "auto"

        # Default: truncate so repeated scans do not append stale results.
        # ``append=True`` keeps existing lines (checkpoint / resumed scans).
        if not append:
            self.output_path.write_text("", encoding="utf-8")
            self._written_keys: Set[Tuple[str, str]] = set()
        else:
            self._written_keys = _load_written_keys_from_jsonl(self.output_path)
        mode = str(evidence_detail).strip().lower() if evidence_detail else "full"
        self._evidence_detail = mode if mode in ("full", "compact", "minimal") else "full"
        self._scan_id = scan_id.strip() if isinstance(scan_id, str) and scan_id.strip() else "unknown-scan"

    def _persist_audits_requested(self) -> bool:
        if self._persist_mode == "true":
            return True
        if self._persist_mode == "false":
            return False
        return self._evidence_detail in ("compact", "minimal")

    def _write_evidence_audit_file(
        self,
        *,
        fixing_commit: str,
        signal_name: str,
        status: str,
        evidence_snapshot: Dict[str, Any],
    ) -> Optional[str]:
        audit_base = self._output_parent / "cache" / "evidence_audits" / self._scan_id
        fname = (
            f"{_safe_audit_filename_segment(signal_name)}__{fixing_commit}.json"
        )
        audit_file = audit_base / fname

        envelope: Dict[str, Any] = {
            "schema_version": _EVIDENCE_AUDIT_SCHEMA_VERSION,
            "scan_id": self._scan_id,
            "fixing_commit": fixing_commit,
            "signal_name": signal_name,
            "status": status,
            "evidence": evidence_snapshot,
        }

        atomic_write_json(audit_file, envelope)

        try:
            rel = audit_file.resolve().relative_to(self._output_parent.resolve())
            return _posix_relative(rel)
        except ValueError:
            return _posix_relative(Path("cache") / "evidence_audits" / self._scan_id / fname)

    def write(self, result: RegressionResult) -> None:
        row_key = (str(result.fixing_commit), str(result.signal_name))
        if row_key in self._written_keys:
            return
        self._written_keys.add(row_key)

        data: Dict[str, Any] = result.to_dict()
        ev = data.get("evidence")

        audit_rel: Optional[str] = None
        if isinstance(ev, dict):
            audit_snapshot = deepcopy(ev)

            should_audit = self._persist_audits_requested()

            fixing = str(result.fixing_commit)
            sig_nm = str(result.signal_name)

            if should_audit:
                audit_rel = self._write_evidence_audit_file(
                    fixing_commit=fixing,
                    signal_name=sig_nm,
                    status=str(result.status),
                    evidence_snapshot=audit_snapshot,
                )

            if self._evidence_detail == "compact":
                data = {**data, "evidence": compact_evidence(ev)}
            elif self._evidence_detail == "minimal":
                data = {**data, "evidence": minimal_evidence(ev)}

        if audit_rel:
            data = {**data, "evidence_audit_path": audit_rel}

        if isinstance(data.get("evidence"), dict):
            data = {
                **data,
                "evidence": _jsonl_row_evidence_omit_changed_paths(data["evidence"]),
            }

        with self.output_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False) + "\n")
