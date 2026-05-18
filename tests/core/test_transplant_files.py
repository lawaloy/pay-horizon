"""Tests for ``GitRepository.transplant_files`` and the resilient overlay path.

The transplant helper underpins the regression search's "modern test on old
worktree" trick. Two things must hold:

  1. Files that exist at the source commit get written to the worktree --
     verifiable by reading back the destination path.
  2. Files that DON'T exist at the source commit are skipped silently
     (not an error), because frontend tests are routinely added in the
     same commit as the code they cover, so an ancestor commit may be
     missing them entirely.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.vcs.git_repository import GitRepository, TransplantReport


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _repo_with_runner(tmp_path: Path):
    runner = MagicMock()
    repo = GitRepository(str(tmp_path), runner)
    return repo, runner


def test_transplant_writes_files_returned_by_git_show(tmp_path):
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.side_effect = [
        _completed(stdout="contents of foo\n"),
        _completed(stdout="contents of bar\n"),
    ]
    report = repo.transplant_files("abc123", ["src/foo.tsx", "src/bar.tsx"])

    assert isinstance(report, TransplantReport)
    assert report.copied == ["src/foo.tsx", "src/bar.tsx"]
    assert report.missing == []
    assert report.errors == {}
    assert (tmp_path / "src" / "foo.tsx").read_text() == "contents of foo\n"
    assert (tmp_path / "src" / "bar.tsx").read_text() == "contents of bar\n"


def test_transplant_creates_intermediate_directories(tmp_path):
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.return_value = _completed(stdout="ok\n")
    report = repo.transplant_files("abc", ["a/b/c/deep/file.tsx"])
    assert report.copied == ["a/b/c/deep/file.tsx"]
    assert (tmp_path / "a" / "b" / "c" / "deep" / "file.tsx").read_text() == "ok\n"


def test_transplant_skips_missing_path_silently(tmp_path):
    """The canonical "git show <sha>:<path> for a missing path" error path:
    git exits non-zero with "fatal: path 'X' does not exist in 'SHA'". The
    transplant must record the path under ``missing`` and keep going for
    the others, NOT abort the whole operation."""
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.side_effect = [
        _completed(returncode=128, stderr="fatal: path 'src/missing.tsx' does not exist in 'abc'"),
        _completed(stdout="present\n"),
    ]
    report = repo.transplant_files("abc", ["src/missing.tsx", "src/present.tsx"])

    assert report.copied == ["src/present.tsx"]
    assert report.missing == ["src/missing.tsx"]
    assert report.errors == {}
    assert report.ok is True  # missing != error
    assert (tmp_path / "src" / "present.tsx").read_text() == "present\n"
    assert not (tmp_path / "src" / "missing.tsx").exists()


def test_transplant_records_unexpected_git_show_error(tmp_path):
    """Errors that AREN'T 'path does not exist' (corrupt tree, bad ref, etc.)
    are recorded under ``errors`` so callers can decide whether to abort."""
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.side_effect = [
        _completed(returncode=128, stderr="fatal: bad object abc:src/x.tsx"),
        _completed(stdout="ok\n"),
    ]
    report = repo.transplant_files("abc", ["src/x.tsx", "src/y.tsx"])

    assert report.copied == ["src/y.tsx"]
    assert report.missing == []
    assert "src/x.tsx" in report.errors
    assert report.ok is False


def test_transplant_no_paths_is_noop(tmp_path):
    repo, runner = _repo_with_runner(tmp_path)
    report = repo.transplant_files("abc", [])
    assert report.copied == []
    assert report.missing == []
    assert report.errors == {}
    runner.run.assert_not_called()


def test_transplant_empty_strings_are_skipped(tmp_path):
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.return_value = _completed(stdout="ok\n")
    report = repo.transplant_files("abc", ["", "  ", "src/real.tsx"])
    # Only the real path generated a git show invocation.
    assert runner.run.call_count == 1
    assert report.copied == ["src/real.tsx"]


def test_transplant_unknown_revision_treated_as_missing(tmp_path):
    """Some git versions phrase missing paths as 'unknown revision or path' --
    we must classify that as ``missing`` too, not ``errors``, so it doesn't
    look like a real failure to the search loop."""
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.return_value = _completed(
        returncode=128,
        stderr="fatal: ambiguous argument 'abc:src/x.tsx': unknown revision or path not in the working tree.",
    )
    report = repo.transplant_files("abc", ["src/x.tsx"])
    assert report.copied == []
    assert report.missing == ["src/x.tsx"]
    assert report.errors == {}


def test_transplant_dest_root_override(tmp_path):
    """The optional ``dest_root`` parameter lets unit tests target an
    alternate write location without renaming the whole repo path."""
    repo, runner = _repo_with_runner(tmp_path)
    runner.run.return_value = _completed(stdout="ok\n")
    alt = tmp_path / "alt-root"
    report = repo.transplant_files("abc", ["src/foo.tsx"], dest_root=alt)
    assert report.copied == ["src/foo.tsx"]
    assert (alt / "src" / "foo.tsx").read_text() == "ok\n"
    assert not (tmp_path / "src" / "foo.tsx").exists()
