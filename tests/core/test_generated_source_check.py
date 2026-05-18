"""Tests for the heuristic git-blob marker check signal.

Covers three concerns:
  1. ``evaluate_source_checks`` correctly classifies PASS / FAIL /
     INCONCLUSIVE based on marker presence in mocked blobs.
  2. ``suggest_source_checks`` derives only "new at fix" lines and skips
     test files / noise lines / lines present at the parent.
  3. End-to-end integration via ``RegressionSearch._evaluate_at_commit``:
     a heuristic signal short-circuits the adapter entirely and the result
     carries the honest ``metadata.heuristic = True`` flag.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.mining.generated_source_check import (
    GeneratedSourceCheckEvaluation,
    evaluate_source_checks,
    evaluation_to_signal_result,
    is_useful_marker_line,
    suggest_source_checks,
)
from payhorizon.core.base.models import SignalStatus


# ---------------------------------------------------------------------------
# evaluate_source_checks
# ---------------------------------------------------------------------------


def _repo_with_blobs(blobs: dict[tuple[str, str], str | None]):
    """Return a MagicMock GitRepository whose ``read_file_at(commit, path)``
    returns the value from ``blobs``. Missing keys return ``None``."""
    repo = MagicMock()
    repo.repo_path = Path("/repo")
    repo.read_file_at.side_effect = lambda commit, path: blobs.get((commit, path))
    return repo


def test_evaluate_source_checks_returns_pass_when_any_marker_matches():
    repo = _repo_with_blobs({
        ("abc1234", "app/foo.ts"): "before line\nthe distinctive new marker line\nafter line",
    })
    checks = [{"path": "app/foo.ts", "markers": ["the distinctive new marker line"]}]

    ev = evaluate_source_checks(repo=repo, commit_hash="abc1234", source_checks=checks)
    result = evaluation_to_signal_result(
        commit_hash="abc1234", signal_name="gsc", evaluation=ev, source_checks=checks,
    )

    assert result.status == SignalStatus.PASS
    assert result.metadata["heuristic"] is True
    assert result.metadata["signal_kind"] == "heuristic_blob_marker"
    assert result.metadata["matched_paths"] == ["app/foo.ts"]
    assert result.exit_code == 0


def test_evaluate_source_checks_returns_fail_when_all_markers_missing():
    repo = _repo_with_blobs({
        ("abc1234", "app/foo.ts"): "old code without any of the markers we care about",
    })
    checks = [{"path": "app/foo.ts", "markers": ["the distinctive new marker line"]}]

    ev = evaluate_source_checks(repo=repo, commit_hash="abc1234", source_checks=checks)
    result = evaluation_to_signal_result(
        commit_hash="abc1234", signal_name="gsc", evaluation=ev, source_checks=checks,
    )

    assert result.status == SignalStatus.FAIL
    assert result.metadata["heuristic"] is True
    assert result.metadata["matched_paths"] == []
    assert result.metadata["missing_paths"] == []


def test_evaluate_source_checks_records_missing_path_separately_from_fail():
    """A path that doesn't exist at the commit must NOT be conflated with
    'file exists but has no marker'. The first means 'file not yet
    introduced'; the second is genuine pre-fix evidence. The distinction
    matters when the auto-suggester later picks markers from a file that
    was renamed across history."""
    repo = _repo_with_blobs({})  # no blobs available -> path missing
    checks = [{"path": "app/foo.ts", "markers": ["something"]}]

    ev = evaluate_source_checks(repo=repo, commit_hash="abc1234", source_checks=checks)

    assert ev.matched_paths == []
    assert ev.missing_paths == ["app/foo.ts"]
    assert ev.malformed_checks is False


def test_evaluate_source_checks_ignores_whitespace_differences():
    """Marker matching normalizes whitespace so trivial reformatting (extra
    indentation, line wrapping) doesn't break the match. Mirrors A's
    ``_normalize_generated_source_text``."""
    repo = _repo_with_blobs({
        ("abc1234", "app/foo.ts"): (
            "    if   (   user.is_admin\n        &&   user.is_active   ) {  \n  return true;\n}\n"
        ),
    })
    # Marker stored without the same whitespace -- must still match.
    checks = [{"path": "app/foo.ts", "markers": ["if ( user.is_admin"]}]

    ev = evaluate_source_checks(repo=repo, commit_hash="abc1234", source_checks=checks)

    assert ev.matched_paths == ["app/foo.ts"]


def test_evaluate_source_checks_returns_inconclusive_for_malformed_metadata():
    """Profile typos shouldn't silently classify commits. Malformed-only
    evaluations surface as INCONCLUSIVE so the user fixes the YAML."""
    repo = _repo_with_blobs({})
    checks = [{"markers": ["x"]}, {"path": "app/foo.ts"}, {"path": "x", "markers": []}]

    ev = evaluate_source_checks(repo=repo, commit_hash="abc1234", source_checks=checks)
    result = evaluation_to_signal_result(
        commit_hash="abc1234", signal_name="gsc", evaluation=ev, source_checks=checks,
    )

    assert result.status == SignalStatus.INCONCLUSIVE
    assert result.metadata["malformed_checks"] is True


# ---------------------------------------------------------------------------
# is_useful_marker_line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "}",
        "});",
        "// just a comment",
        "/* block comment */",
        "* javadoc-style line",
        "return;",
        "( ); ,",  # punctuation only
        "short",  # < 12 chars
    ],
)
def test_is_useful_marker_line_rejects_noise(line):
    assert not is_useful_marker_line(line)


@pytest.mark.parametrize(
    "line",
    [
        "if (user.is_admin && user.is_active)",
        "const FORMATTER_OPTIONS = { hour12: false }",
        "throw new ApiError('account_blocked')",
    ],
)
def test_is_useful_marker_line_accepts_real_source(line):
    assert is_useful_marker_line(line)


# ---------------------------------------------------------------------------
# suggest_source_checks
# ---------------------------------------------------------------------------


def test_suggest_source_checks_picks_lines_present_in_fix_but_absent_in_parent():
    parent_text = "function login(user) {\n  if (user.is_admin) {\n    return true;\n  }\n}"
    fix_text = (
        "function login(user) {\n"
        "  if (user.is_admin && user.is_active) {\n"
        "    audit.log('login_admin', user.id, request.ip);\n"
        "    return true;\n  }\n}"
    )
    repo = _repo_with_blobs({
        ("FIX", "app/login.ts"): fix_text,
        ("PARENT", "app/login.ts"): parent_text,
    })

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["app/login.ts"],
    )

    assert len(checks) == 1
    markers = checks[0]["markers"]
    # Must include the "new at fix" lines that are >= 12 chars and not noise.
    assert any("user.is_admin && user.is_active" in m for m in markers)
    assert any("audit.log" in m for m in markers)
    # Must NOT include the unchanged "function login(user) {" line.
    assert not any("function login(user)" in m for m in markers)


def test_suggest_source_checks_skips_test_files():
    """Test files don't make good fingerprints -- they often share boilerplate
    across the repo, and the heuristic is meant to fingerprint *production*
    source. Mirrors A's exclusion of `__tests__/`, `*.test.*`, `*.spec.*`."""
    repo = _repo_with_blobs({
        ("FIX", "app/javascript/__tests__/foo.test.ts"): "describe('a long meaningful test description', () => {})",
        ("PARENT", "app/javascript/__tests__/foo.test.ts"): "",
    })

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["app/javascript/__tests__/foo.test.ts"],
    )

    assert checks == []


def test_suggest_source_checks_skips_non_source_extensions():
    """Only the configured extensions become source-check inputs. CSS / md /
    yaml diffs aren't useful fingerprints for the heuristic."""
    repo = _repo_with_blobs({
        ("FIX", "README.md"): "a long meaningful documentation line",
        ("PARENT", "README.md"): "",
    })

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["README.md"],
    )

    assert checks == []


def test_suggest_source_checks_returns_empty_when_no_new_lines():
    """If the fix is purely a deletion (no new lines), the heuristic has
    nothing to fingerprint and must return ``[]`` so the caller falls back
    to the test-based signal. We must NOT silently fingerprint lines that
    existed at the parent -- those would mark every historical commit as
    PASS and mis-classify the regression."""
    same_text = "the same long content existed at both fix and parent without changes"
    repo = _repo_with_blobs({
        ("FIX", "app/foo.ts"): same_text,
        ("PARENT", "app/foo.ts"): same_text,
    })

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["app/foo.ts"],
    )

    assert checks == []


def test_suggest_source_checks_caps_markers_per_file():
    """A file with thousands of new lines shouldn't blow up the cache key
    (which is hashed over the markers). Cap is configurable; default 8."""
    fix_text = "\n".join(
        f"const distinctive_new_constant_number_{i} = {i} * 1000 + 7"
        for i in range(50)
    )
    repo = _repo_with_blobs({
        ("FIX", "app/foo.ts"): fix_text,
        ("PARENT", "app/foo.ts"): "",
    })

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["app/foo.ts"],
        max_markers_per_file=4,
    )

    assert len(checks) == 1
    assert len(checks[0]["markers"]) == 4


def test_suggest_source_checks_caps_total_files():
    """Same protection at the file level: a giant PR touching 100 source
    files shouldn't generate 100 entries. Cap takes the first N matched."""
    files = [f"app/m{i}.ts" for i in range(20)]
    blobs: dict[tuple[str, str], str | None] = {}
    for f in files:
        blobs[("FIX", f)] = f"const distinctive_new_marker_line_for_{f} = true"
        blobs[("PARENT", f)] = ""
    repo = _repo_with_blobs(blobs)

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=files,
        max_files=5,
    )

    assert len(checks) == 5


# ---------------------------------------------------------------------------
# Integration: RegressionSearch._evaluate_at_commit dispatches to heuristic
# ---------------------------------------------------------------------------


def test_evaluate_at_commit_dispatches_heuristic_signal_without_calling_adapter(monkeypatch):
    """The whole point of the heuristic path is that it bypasses the
    adapter (no Docker, no recovery, no test execution). This test pins
    that contract: a signal with ``kind=generated_source_check`` MUST
    return without invoking ``adapter.evaluate`` or ``adapter.recovery_prepare``.
    """
    from payhorizon.core.mining.regression_search import RegressionSearch

    repo = _repo_with_blobs({
        ("HISTORICAL_SHA", "app/foo.ts"): "the distinctive new marker line is here",
    })
    adapter = MagicMock()
    adapter.builtin_inconclusive_patterns.return_value = []
    adapter.recovery_prepare = MagicMock()
    adapter.evaluate = MagicMock()

    rs = RegressionSearch(repo, adapter, profile={})

    signal = {
        "name": "generated_source_check_HISTORICAL",
        "kind": "generated_source_check",
        "source_checks": [
            {"path": "app/foo.ts", "markers": ["the distinctive new marker line"]}
        ],
    }
    result = rs._evaluate_at_commit(
        evaluated_commit="HISTORICAL_SHA",
        fixing_commit="FIX_SHA",
        fix_test_paths=[],
        signal=signal,
    )

    assert result.status == SignalStatus.PASS
    assert result.metadata["heuristic"] is True
    assert result.metadata["signal_kind"] == "heuristic_blob_marker"
    assert result.metadata["workspace"] == "git_blob_only"
    # Hard contract: adapter MUST NOT be invoked for heuristic signals.
    adapter.evaluate.assert_not_called()
    adapter.recovery_prepare.assert_not_called()


def test_evaluate_at_commit_falls_through_to_adapter_for_command_signal(monkeypatch):
    """The dispatch must be opt-in. A normal command signal (no ``kind``,
    no ``source_checks``) must continue to route through the adapter
    exactly as before -- no surprise behaviour change for existing
    Mastodon profiles."""
    from payhorizon.core.mining.regression_search import RegressionSearch
    from payhorizon.core.base.models import SignalResult

    repo = MagicMock()
    repo.repo_path = Path("/repo")
    adapter = MagicMock()
    adapter.builtin_inconclusive_patterns.return_value = []
    adapter.recovery_prepare = MagicMock()

    expected_result = SignalResult(
        status=SignalStatus.PASS,
        commit_hash="HISTORICAL_SHA",
        signal_name="changed_tests",
        command="bundle exec rspec spec/foo_spec.rb",
        exit_code=0,
    )
    adapter.evaluate = MagicMock(return_value=expected_result)

    rs = RegressionSearch(repo, adapter, profile={})

    # Mock _checkout_with_fix_tests so we don't try to actually checkout.
    monkeypatch.setattr(rs, "_checkout_with_fix_tests", lambda *a, **k: None)

    signal = {
        "name": "changed_tests",
        "command": "bundle exec rspec spec/foo_spec.rb",
        "test_files": ["spec/foo_spec.rb"],
    }
    result = rs._evaluate_at_commit(
        evaluated_commit="HISTORICAL_SHA",
        fixing_commit="FIX_SHA",
        fix_test_paths=["spec/foo_spec.rb"],
        signal=signal,
    )

    assert result.status == SignalStatus.PASS
    adapter.evaluate.assert_called_once()


def test_signal_for_builds_heuristic_when_profile_enabled_and_files_match(monkeypatch, tmp_path):
    """End-to-end profile-driven check: a candidate touching JS source must
    yield a `kind=generated_source_check` signal whose `source_checks`
    are derived from the diff. Mirrors what cli.py does in production,
    so a regression here means the user's profile-driven heuristic
    silently stops triggering.
    """
    from payhorizon.core.mining.generated_source_check import suggest_source_checks

    # Mock repo: only matters that read_file_at returns plausible blobs.
    repo = MagicMock()
    repo.read_file_at.side_effect = lambda commit, path: (
        "the new distinctive marker line that did not exist before"
        if commit == "FIX" else ""
    )

    checks = suggest_source_checks(
        repo=repo,
        candidate_commit="FIX",
        parent_commit="PARENT",
        changed_files=["app/javascript/components/foo.tsx"],
    )
    assert checks, "auto-suggester must produce at least one check for a real frontend diff"

    # The signal dict shape used in cli.py.
    signal = {
        "name": "generated_source_check_FIX",
        "kind": "generated_source_check",
        "source_checks": checks,
        "command": f"git-blob-marker-check ({len(checks)} files)",
        "test_files": [c["path"] for c in checks],
    }

    # The dispatcher must recognize this as heuristic.
    from payhorizon.core.mining.regression_search import RegressionSearch
    assert RegressionSearch._is_generated_source_check_signal(signal)


def test_implicit_opt_in_via_source_checks_field_alone():
    """If a profile defines ``source_checks: [...]`` without any explicit
    ``kind`` or ``type``, we still treat it as heuristic. Reduces YAML
    boilerplate and matches the principle of least surprise."""
    from payhorizon.core.mining.regression_search import RegressionSearch

    repo = _repo_with_blobs({
        ("HISTORICAL_SHA", "app/foo.ts"): "the marker is present here in the blob",
    })
    adapter = MagicMock()
    adapter.builtin_inconclusive_patterns.return_value = []
    adapter.recovery_prepare = MagicMock()
    adapter.evaluate = MagicMock()
    rs = RegressionSearch(repo, adapter, profile={})

    signal = {
        "name": "implicit_heuristic",
        "source_checks": [{"path": "app/foo.ts", "markers": ["the marker is present"]}],
        # No `kind`, no `type` -- still routed to heuristic.
    }
    result = rs._evaluate_at_commit(
        evaluated_commit="HISTORICAL_SHA",
        fixing_commit="FIX_SHA",
        fix_test_paths=[],
        signal=signal,
    )

    assert result.status == SignalStatus.PASS
    adapter.evaluate.assert_not_called()
