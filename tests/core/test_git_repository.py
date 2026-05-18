"""Tests for GitRepository: every git op must go through the runner.

These verify the *commands* the runner is asked to execute, not git
itself. That keeps them fast and runtime-independent.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.vcs.git_repository import GitRepository


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _repo(stdout: str = "", returncode: int = 0):
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=returncode, stdout=stdout)
    return GitRepository("/some/path", runner), runner


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_repo_path_is_kept_unresolved():
    """We don't .resolve() because non-Local runners may interpret the path
    on the target system, not the host."""
    runner = MagicMock()
    repo = GitRepository("/repo/lives/here", runner)
    assert str(repo.repo_path) == str(Path("/repo/lives/here"))


def test_constructor_does_not_call_runner():
    """Validation is doctor's job, not the constructor's."""
    runner = MagicMock()
    GitRepository("/anywhere", runner)
    runner.run.assert_not_called()


# ---------------------------------------------------------------------------
# Command shape (what the runner sees)
# ---------------------------------------------------------------------------


def test_current_commit_runs_rev_parse_HEAD():
    repo, runner = _repo(stdout="abc123\n")
    sha = repo.current_commit()
    runner.run.assert_called_once_with("git rev-parse HEAD", repo.repo_path)
    assert sha == "abc123"


def test_checkout_runs_quiet_checkout():
    repo, runner = _repo()
    repo.checkout("deadbeef")
    runner.run.assert_called_once_with("git checkout --quiet deadbeef", repo.repo_path)


def test_checkout_optional_force_passes_git_flag():
    repo, runner = _repo()
    repo.checkout("deadbeef", force=True)
    runner.run.assert_called_once_with(
        "git checkout --quiet --force deadbeef",
        repo.repo_path,
    )


def test_get_parent_returns_none_on_failure():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=128, stderr="unknown revision")
    repo = GitRepository("/p", runner)

    assert repo.get_parent("abc") is None
    invoked = runner.run.call_args[0][0]
    assert "git show" in invoked and "--format=%P" in invoked


def test_get_parent_returns_first_parent_on_success():
    repo, runner = _repo(stdout="parentsha otherparent\n")
    assert repo.get_parent("abc") == "parentsha"
    invoked = runner.run.call_args[0][0]
    assert "git show" in invoked and "--format=%P" in invoked


def test_parent_hashes_reads_all_direct_parents():
    parents_line = "p1111111111111111111111111111111111111111 p2222222222222222222222222222222222222222\n"
    repo, runner = _repo(stdout=parents_line)
    hashes = repo.parent_hashes("deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")

    invoked = runner.run.call_args[0][0]
    assert "git show -s" in invoked and "--format=%P" in invoked
    assert "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef" in invoked
    assert hashes == [
        "p1111111111111111111111111111111111111111",
        "p2222222222222222222222222222222222222222",
    ]


def test_parent_hashes_returns_empty_on_git_failure():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=1, stderr="nope")
    repo = GitRepository("/p", runner)
    assert repo.parent_hashes("x") == []


def test_list_commits_passes_through_branch_and_max_count():
    repo, runner = _repo(stdout="aaa\nbbb\nccc\n")
    out = repo.list_commits(branch="main", max_count=10)
    assert out == ["aaa", "bbb", "ccc"]
    runner.run.assert_called_once_with(
        "git rev-list --first-parent --max-count=10 main",
        repo.repo_path,
    )


def test_commit_message_strips_trailing_newline():
    repo, runner = _repo(stdout="fix bug in foo\n\n")
    assert repo.commit_message("abc") == "fix bug in foo"
    runner.run.assert_called_once_with(
        "git show -s --format=%B abc",
        repo.repo_path,
    )


def test_changed_files_returns_non_empty_lines():
    repo, runner = _repo(stdout="app/foo.rb\nspec/foo_spec.rb\n\n")
    assert repo.changed_files("abc") == ["app/foo.rb", "spec/foo_spec.rb"]
    runner.run.assert_called_once_with(
        "git diff-tree --no-commit-id --name-only -r abc",
        repo.repo_path,
    )


def test_list_files_at_shell_includes_ls_tree_flags():
    repo, runner = _repo(stdout="a.rb\nb/c.txt\n")
    assert repo.list_files_at("deadbeef") == ["a.rb", "b/c.txt"]
    invoked = runner.run.call_args[0][0]
    assert "git ls-tree" in invoked and "-r" in invoked and "--name-only" in invoked
    assert "deadbeef" in invoked


def test_list_files_at_returns_empty_when_git_fails():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=1)
    repo = GitRepository("/p", runner)
    assert repo.list_files_at("bad") == []


# ---------------------------------------------------------------------------
# check=True semantics
# ---------------------------------------------------------------------------


def test_run_git_raises_on_nonzero_when_check_true():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=1, stderr="explosion")
    repo = GitRepository("/p", runner)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        repo.current_commit()  # uses check=True by default

    assert exc.value.returncode == 1
    assert "explosion" in (exc.value.stderr or "")


def test_run_git_does_not_raise_when_check_false():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=128)
    repo = GitRepository("/p", runner)

    # restore_branch uses check=False, so no exception even on failure
    repo.restore_branch("nonexistent_branch")


# ---------------------------------------------------------------------------
# Quoting
# ---------------------------------------------------------------------------


def test_args_with_spaces_are_quoted():
    """If a future caller passes a path or branch with spaces, shlex
    must protect it instead of letting the shell split on whitespace."""
    repo, runner = _repo(stdout="ok")
    repo.checkout("branch with spaces")
    invoked = runner.run.call_args[0][0]
    # Either single-quoted (POSIX) or otherwise escaped; we only check that
    # the literal token is preserved as a single argument by the shell.
    assert "'branch with spaces'" in invoked or '"branch with spaces"' in invoked


# ---------------------------------------------------------------------------
# restore_paths_from (cherry-pick test files onto an ancestor commit)
# ---------------------------------------------------------------------------


def test_restore_paths_from_runs_git_checkout_with_pathspec():
    repo, runner = _repo()
    repo.restore_paths_from("abc123", ["spec/foo_spec.rb", "spec/bar_spec.rb"])
    runner.run.assert_called_once_with(
        "git checkout abc123 -- spec/foo_spec.rb spec/bar_spec.rb",
        repo.repo_path,
    )


def test_restore_paths_from_is_noop_for_empty_paths():
    repo, runner = _repo()
    repo.restore_paths_from("abc123", [])
    runner.run.assert_not_called()


def test_restore_paths_from_quotes_paths_with_spaces():
    repo, runner = _repo()
    repo.restore_paths_from("abc123", ["spec/with spaces/file_spec.rb"])
    invoked = runner.run.call_args[0][0]
    assert "'spec/with spaces/file_spec.rb'" in invoked or \
           '"spec/with spaces/file_spec.rb"' in invoked
