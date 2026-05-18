"""Heuristic git-blob marker check used as a fast-path signal.

Reads a commit's blobs directly via ``git show`` (no Docker, no Bundler,
no test runtime), checks for marker strings, and classifies the commit
as PASS / FAIL based on marker presence. Designed for the case where
the runtime container can't reproduce the historical commit's environment
(e.g. Mastodon's Ruby 4.0.2 image vs older commits' Gemfile that requires
a different Ruby).

This signal is deliberately a HEURISTIC, not a test execution. It cannot
distinguish "the line is gone but the bug is still present" from "the
line is gone and so is the bug." It catches the common case where a fix
PR adds a clearly-identifying line of source (a guard clause, a renamed
function, a bug-specific constant) -- "did this commit's source contain
the new line?" is a cheap, runtime-independent proxy for "is this commit
on the post-fix side?". Users see ``metadata.signal_kind =
"heuristic_blob_marker"`` and ``metadata.heuristic = True`` on every
result so the JSONL row clearly distinguishes blob-based finds from
test-based finds.

Why git blobs, not git checkout: every probe inside a 500-commit chain
would otherwise pay the checkout cost (~1-3s) plus recovery (~15-40s)
plus rspec (~10-20s). Reading a blob is microseconds. For frontend-only
candidates this is the difference between catching a regression in
seconds and reporting INCONCLUSIVE_BISECT_BLOCKED in minutes because the
container can't run Ruby for the old commit.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ..base.models import SignalResult, SignalStatus


@dataclass
class GeneratedSourceCheckEvaluation:
    """Per-commit summary of which marker checks matched / were missing."""

    matched_paths: List[str] = field(default_factory=list)
    missing_paths: List[str] = field(default_factory=list)
    malformed_checks: bool = False
    duration_seconds: float = 0.0


def _normalize_text(text: str) -> str:
    """Strip per-line whitespace and collapse intra-line spans of whitespace.

    Mirrors ``Payhorizon._normalize_generated_source_text`` so identical
    YAML signals classify the same way across the two projects (helpful
    when porting fixtures back and forth).
    """
    return "\n".join(
        " ".join(line.strip().split()) for line in text.splitlines()
    )


def _normalize_marker(marker: str) -> str:
    return " ".join(marker.strip().split())


def evaluate_source_checks(
    *,
    repo: Any,  # GitRepository (avoid import cycle)
    commit_hash: str,
    source_checks: Sequence[Dict[str, Any]],
) -> GeneratedSourceCheckEvaluation:
    """Read each blob at ``commit_hash`` and look for the configured markers.

    Marker matching is OR within a check (any one marker matches the file
    -> the check matched) and OR across checks (any one check matches ->
    the commit is PASS). This matches A's semantics: the markers are
    candidate-derived "signature" lines from the fix; presence of any
    one is strong evidence the commit is on the post-fix side of history.

    A check is treated as malformed (and counted in
    ``malformed_checks``) when its dict is missing required keys or the
    markers list resolves to nothing usable. Malformed-only evaluations
    surface as INCONCLUSIVE so we never silently mis-classify a
    misconfigured profile as a regression.

    A path that doesn't exist at ``commit_hash`` is recorded under
    ``missing_paths`` and skipped -- the file simply isn't on this side
    of history yet (or has been renamed). It does NOT count as
    malformed.
    """
    started = time.perf_counter()
    out = GeneratedSourceCheckEvaluation()
    for check in source_checks:
        if not isinstance(check, dict):
            out.malformed_checks = True
            continue
        path = check.get("path")
        markers = check.get("markers")
        if not isinstance(path, str) or not isinstance(markers, list):
            out.malformed_checks = True
            continue
        normalized_markers = [
            _normalize_marker(m)
            for m in markers
            if isinstance(m, str) and m.strip()
        ]
        if not normalized_markers:
            out.malformed_checks = True
            continue
        blob = repo.read_file_at(commit_hash, path)
        if blob is None:
            out.missing_paths.append(path)
            continue
        text = _normalize_text(blob)
        if any(marker in text for marker in normalized_markers):
            out.matched_paths.append(path)
    out.duration_seconds = round(time.perf_counter() - started, 4)
    return out


def evaluation_to_signal_result(
    *,
    commit_hash: str,
    signal_name: str,
    evaluation: GeneratedSourceCheckEvaluation,
    source_checks: Sequence[Dict[str, Any]],
) -> SignalResult:
    """Translate ``GeneratedSourceCheckEvaluation`` into a ``SignalResult``.

    Status mapping:
      - At least one matched path                 -> PASS  (post-fix side)
      - Zero matches AND no malformed metadata    -> FAIL  (pre-fix side)
      - Malformed check definitions w/ no matches -> INCONCLUSIVE

    Honest labeling is the whole point: every result gets
    ``metadata.heuristic = True`` and ``metadata.signal_kind =
    "heuristic_blob_marker"`` so dataset summarizers can distinguish
    "regression caught by running rspec on the actual code" from
    "regression caught by checking whether a particular line of source
    is present in the file." Both are valuable; conflating them would
    undermine trust in the dataset.
    """
    if evaluation.matched_paths:
        status = SignalStatus.PASS
        outcome_kind = "PASS_BLOB_MARKERS_FOUND"
        detail = "generated source markers found"
    elif evaluation.malformed_checks and not evaluation.missing_paths:
        status = SignalStatus.INCONCLUSIVE
        outcome_kind = "INCONCLUSIVE_MALFORMED_CHECKS"
        detail = "generated source check metadata is malformed"
    else:
        status = SignalStatus.FAIL
        outcome_kind = "FAIL_BLOB_MARKERS_MISSING"
        detail = "generated source markers were not found"

    return SignalResult(
        status=status,
        commit_hash=commit_hash,
        signal_name=signal_name,
        command=f"git-blob-marker-check ({len(source_checks)} files)",
        exit_code=0 if status == SignalStatus.PASS else 1,
        stdout="",
        stderr=detail,
        duration_seconds=evaluation.duration_seconds,
        metadata={
            "signal_kind": "heuristic_blob_marker",
            "outcome_kind": outcome_kind,
            "heuristic": True,
            "matched_paths": list(evaluation.matched_paths),
            "missing_paths": list(evaluation.missing_paths),
            "malformed_checks": evaluation.malformed_checks,
            "source_check_count": len(source_checks),
        },
    )


# ---------------------------------------------------------------------------
# Auto-suggestion: derive markers from the candidate commit's own diff.
# ---------------------------------------------------------------------------

# Whitespace-only or punctuation-only lines aren't fingerprints -- they
# appear identically in many files. Same for short common control-flow
# fragments. These filters mirror A's ``_is_useful_source_marker`` so
# auto-derived signals classify the same way across projects.
_NOISE_LINES = frozenset({
    "{", "}", "};", ");", "})", "( )",
    "return (", "return;", "break;", "continue;",
})
_PUNCTUATION_ONLY = frozenset("{}[]();, ")
_DEFAULT_SOURCE_EXTENSIONS = (".js", ".jsx", ".ts", ".tsx")
_DEFAULT_TEST_SUFFIXES = (
    ".test.js", ".test.jsx", ".test.ts", ".test.tsx",
    ".spec.js", ".spec.jsx", ".spec.ts", ".spec.tsx",
    "-test.js", "-test.jsx", "-test.ts", "-test.tsx",
)


def is_useful_marker_line(line: str) -> bool:
    """True when ``line`` is meaningful enough to act as a fingerprint marker.

    Reject lines that are too short, comment-only, pure punctuation, or
    common control-flow fragments. The goal is "appears identically in
    >1000 places across the repo? skip." Without this filter,
    auto-derived markers like ``}`` would match every file and
    misclassify every commit as PASS.
    """
    if len(line) < 12:
        return False
    if line in _NOISE_LINES:
        return False
    if line.startswith(("//", "/*", "*")):
        return False
    if set(line) <= _PUNCTUATION_ONLY:
        return False
    return True


def _is_test_file(path: str) -> bool:
    norm = path.lower()
    if "/__tests__/" in norm:
        return True
    return any(norm.endswith(s) for s in _DEFAULT_TEST_SUFFIXES)


def suggest_source_checks(
    *,
    repo: Any,
    candidate_commit: str,
    parent_commit: Optional[str],
    changed_files: Sequence[str],
    source_extensions: Sequence[str] = _DEFAULT_SOURCE_EXTENSIONS,
    max_markers_per_file: int = 8,
    max_files: int = 12,
) -> List[Dict[str, Any]]:
    """Auto-derive ``source_checks`` from the candidate commit's diff.

    For each changed source file (skipping test files), read the file's
    bytes at ``candidate_commit`` AND at ``parent_commit``. Lines that
    appear in the candidate but NOT the parent (after whitespace
    normalization) become markers -- those are the "new" lines the fix
    introduced. A historical commit whose blob contains any one of those
    markers is presumed to be on the post-fix side of history.

    Trade-off: the markers are derived from the fix commit alone, so a
    commit with a slightly different but equivalent implementation of
    the fix could be misclassified. In practice this rarely happens for
    well-scoped PRs; when it does, the result still surfaces as
    ``REGRESSION_FOUND`` with ``metadata.heuristic = True`` so a human
    reviewer can spot it.

    Returns a list of ``{"path": str, "markers": [str, ...]}`` ready to
    be passed to ``evaluate_source_checks``. Returns ``[]`` if no source
    file in ``changed_files`` yields any usable markers (in which case
    the caller should fall back to a test-based signal).
    """
    checks: List[Dict[str, Any]] = []
    src_exts = tuple(source_extensions)
    for path in changed_files:
        if len(checks) >= max_files:
            break
        if not isinstance(path, str) or not path.endswith(src_exts):
            continue
        if _is_test_file(path):
            continue

        cand_text = repo.read_file_at(candidate_commit, path)
        if cand_text is None:
            continue

        parent_lines: set[str] = set()
        if parent_commit:
            par_text = repo.read_file_at(parent_commit, path)
            if par_text is not None:
                parent_lines = {
                    _normalize_marker(line) for line in par_text.splitlines()
                }

        new_markers: List[str] = []
        seen: set[str] = set()
        for raw in cand_text.splitlines():
            line = _normalize_marker(raw)
            if not is_useful_marker_line(line):
                continue
            if line in seen or line in parent_lines:
                continue
            seen.add(line)
            new_markers.append(line)
            if len(new_markers) >= max_markers_per_file:
                break

        if new_markers:
            checks.append({"path": path, "markers": new_markers})

    return checks
