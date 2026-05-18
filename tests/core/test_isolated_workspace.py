"""Tests for IsolatedWorkspace.

We avoid spinning up real git repos by mocking GitRepository's runner.
This keeps the tests fast and runtime-agnostic. Real-world worktree
behaviour is exercised by the integration tests in tests/integration/.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from payhorizon.core.vcs.git_repository import GitRepository
from payhorizon.core.vcs.isolated_workspace import (
    IsolatedWorkspace,
    IsolatedWorkspaceError,
)


def _completed(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=["x"], returncode=rc, stdout=stdout, stderr=stderr)


def _repo(tmp_path):
    runner = MagicMock()
    runner.run.return_value = _completed()
    return GitRepository(str(tmp_path), runner), runner


def test_workspace_creates_directory_and_runs_git_worktree_add(tmp_path):
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()

    with IsolatedWorkspace(repo, "abc12345fff") as ws:
        # Path is under the configured root.
        assert ws.path.parent.name == ".payhorizon-worktrees"
        assert ws.path.parent.parent == tmp_path
        assert ws.path.name.startswith("probe-abc12345-")
        assert ws.commit == "abc12345fff"
        # The git worktree add was invoked with the right arguments.
        cmd_args = [c.args[0] for c in runner.run.mock_calls]
        add_calls = [c for c in cmd_args if "worktree add" in c]
        assert len(add_calls) == 1
        assert "abc12345fff" in add_calls[0]
        assert "--detach" in add_calls[0]
        assert "--force" in add_calls[0]


def test_workspace_remove_called_on_exit(tmp_path):
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()

    with IsolatedWorkspace(repo, "abc") as ws:
        wt_path = str(ws.path)

    cmd_args = [c.args[0] for c in runner.run.mock_calls]
    remove_calls = [c for c in cmd_args if "worktree remove" in c]
    assert len(remove_calls) == 1
    assert wt_path in remove_calls[0]
    assert "--force" in remove_calls[0]


def test_workspace_remove_called_even_when_body_raises(tmp_path):
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()

    with pytest.raises(RuntimeError, match="boom"):
        with IsolatedWorkspace(repo, "abc"):
            raise RuntimeError("boom")

    cmd_args = [c.args[0] for c in runner.run.mock_calls]
    remove_calls = [c for c in cmd_args if "worktree remove" in c]
    assert len(remove_calls) == 1


def test_workspace_path_raises_before_enter(tmp_path):
    repo, _ = _repo(tmp_path)
    ws = IsolatedWorkspace(repo, "abc")
    with pytest.raises(IsolatedWorkspaceError):
        _ = ws.path


def test_workspace_add_failure_raises_isolated_workspace_error(tmp_path):
    """When ``git worktree add`` fails, the error must surface as a typed
    exception with a useful message -- not as a CalledProcessError that
    callers would have to import git internals to handle."""
    repo, runner = _repo(tmp_path)

    def _side_effect(cmd, cwd):
        if "worktree add" in cmd:
            return _completed(rc=128, stderr="fatal: not a git repository")
        return _completed()

    runner.run.side_effect = _side_effect

    with pytest.raises(IsolatedWorkspaceError, match="git worktree add failed"):
        with IsolatedWorkspace(repo, "abc"):
            pass


def test_workspace_root_override(tmp_path):
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()
    custom_root = tmp_path / "elsewhere"

    with IsolatedWorkspace(repo, "abc", root=custom_root) as ws:
        assert ws.path.parent == custom_root


def test_concurrent_workspaces_dont_collide_on_path(tmp_path):
    """Two simultaneous workspaces on the same commit must produce distinct
    paths so probes can run in parallel."""
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()
    paths = []

    ws1 = IsolatedWorkspace(repo, "abc12345")
    ws1.__enter__()
    paths.append(ws1.path)
    ws2 = IsolatedWorkspace(repo, "abc12345")
    ws2.__enter__()
    paths.append(ws2.path)

    try:
        assert paths[0] != paths[1]
    finally:
        ws1.__exit__(None, None, None)
        ws2.__exit__(None, None, None)


def test_prune_stale_removes_orphaned_probe_dirs(tmp_path):
    """At scan start, IsolatedWorkspace.prune_stale must clean up worktrees
    left behind by a crashed prior run (Ctrl+C, OOM, etc.). Non-probe
    directories must be left alone."""
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()

    root = tmp_path / ".payhorizon-worktrees"
    root.mkdir()
    (root / "probe-deadbeef-abcd1234").mkdir()
    (root / "probe-cafebabe-12345678").mkdir()
    (root / "not-a-probe").mkdir()  # must NOT be removed
    (root / "probe-stale-zzzz" / "nested").mkdir(parents=True, exist_ok=True)  # nested allowed

    removed = IsolatedWorkspace.prune_stale(repo)

    assert any("probe-deadbeef" in r for r in removed)
    assert any("probe-cafebabe" in r for r in removed)
    assert (root / "not-a-probe").exists(), "non-probe dir must be preserved"
    # git worktree prune was called.
    assert any("worktree prune" in c.args[0] for c in runner.run.mock_calls)


def test_prune_stale_noop_when_root_missing(tmp_path):
    repo, runner = _repo(tmp_path)
    runner.run.return_value = _completed()
    # Don't create the root dir.
    removed = IsolatedWorkspace.prune_stale(repo)
    assert removed == []
