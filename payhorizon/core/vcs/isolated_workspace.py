"""IsolatedWorkspace: throwaway ``git worktree`` per regression probe.

Why this exists
---------------

A typical **scan** mutates the *main* checkout: every probe does
``git checkout <ancestor> --force``, then runs the test, then the next probe
checks out the next commit. That model has two failure modes that bite hard
on Windows + Docker bind mounts:

  1. **``.git/index.lock`` races.** When the orchestrator runs a git op on
     the host while a Docker exec is mid-checkout in the container (or vice
     versa), git's index lock can deadlock and the scan stops moving. We
     mitigated this by routing host git through ``LocalRunner`` -- but a
     single source of truth for the worktree means parallelism is impossible.

  2. **No room for parallelism.** With a shared checkout, two workers
     can't probe two different ancestors at the same time -- they would
     stomp each other's working tree. Splitting the scan into a fast
     triage phase and a slow deep-search phase, each with their own
     thread pool, requires *per-probe* worktrees.

``git worktree add`` is git's built-in solution: it creates a separate
working directory backed by the same .git directory (objects shared, refs
shared, but a distinct HEAD + index). Each worker / probe gets its own,
runs the probe in it, and removes it on exit. The main checkout is never
touched.

Design
------

The class is a context manager:

    with IsolatedWorkspace(repo, "abc123") as ws:
        # ws.path is a fresh temp dir with HEAD@abc123, no contention.
        adapter.evaluate(ws.path, "abc123", signal, profile)
    # On exit: `git worktree remove --force` and rmtree.

Workspaces live under ``runtime.isolated_workspaces.root`` (default:
``<repo>/.payhorizon-worktrees/``). The directory pattern is
``probe-<short_sha>-<uuid8>`` so concurrent probes on the same commit
don't collide.

Cleanup is best-effort: if a probe crashes mid-run we still try to remove
the worktree on context exit. Stale worktrees from a prior crashed run
are detected at startup via ``git worktree prune`` and discarded.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import List, Optional

from .git_repository import GitRepository


# Module-wide lock around ``git worktree add`` / ``remove`` to serialize
# ref-database mutations. The actual probe inside each worktree runs in
# parallel; only the create/teardown is serialized. Empirically the
# add+remove takes <500ms each, so this isn't a real bottleneck even at
# high concurrency.
_WORKTREE_LOCK = threading.Lock()


class IsolatedWorkspaceError(RuntimeError):
    """Raised when ``git worktree add`` fails for unrecoverable reasons."""


class IsolatedWorkspace:
    """Context-managed throwaway git worktree pinned at a specific commit.

    Use as ``with IsolatedWorkspace(repo, "<sha>") as ws:``. Inside the
    block, ``ws.path`` is a writable directory at the given commit, with
    a HEAD distinct from the main checkout. On exit, the worktree is
    removed (with ``--force`` so any uncommitted scratch from a probe is
    discarded) and the parent dir cleaned up.

    Parameters
    ----------
    repo
        The shared :class:`GitRepository` for git op routing. The
        worktree is created from this repo's path; its runner is reused
        (so on a Docker profile, the host LocalRunner does the worktree
        ops and the container sees the result through the bind mount).
    commit
        The commit SHA to pin HEAD at.
    root
        Optional override for where to create the worktree. When None,
        defaults to ``<repo_path>/.payhorizon-worktrees``. Useful for
        unit tests pointing at tmp_path.
    """

    def __init__(
        self,
        repo: GitRepository,
        commit: str,
        *,
        root: Optional[Path] = None,
    ):
        self._repo = repo
        self._commit = commit
        self._root = (root or (repo.repo_path / ".payhorizon-worktrees")).expanduser()
        self._worktree_path: Optional[Path] = None
        self._created = False

    @property
    def path(self) -> Path:
        if self._worktree_path is None:
            raise IsolatedWorkspaceError("Workspace not yet entered (use `with`)")
        return self._worktree_path

    @property
    def commit(self) -> str:
        return self._commit

    def __enter__(self) -> "IsolatedWorkspace":
        # Use a per-instance subdirectory so concurrent worktrees on the
        # same commit don't collide. UUID gives us collision-free naming
        # even at high concurrency without a shared counter.
        with _WORKTREE_LOCK:
            self._root.mkdir(parents=True, exist_ok=True)
            short = self._commit[:8] if self._commit else "head"
            tag = f"probe-{short}-{uuid.uuid4().hex[:8]}"
            wt = self._root / tag
            # Worktree path must NOT pre-exist for `git worktree add`.
            if wt.exists():
                # Defensively try a different name once.
                wt = self._root / f"{tag}-{uuid.uuid4().hex[:4]}"
            try:
                self._repo._run_git(
                    ["worktree", "add", "--detach", "--force", str(wt), self._commit]
                )
            except subprocess.CalledProcessError as exc:
                raise IsolatedWorkspaceError(
                    f"git worktree add failed for {self._commit!r} at {wt}: "
                    f"{(exc.stderr or exc.stdout or '').strip()}"
                ) from exc
            self._worktree_path = wt
            self._created = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._created or self._worktree_path is None:
            return
        wt = self._worktree_path
        with _WORKTREE_LOCK:
            try:
                self._repo._run_git(["worktree", "remove", "--force", str(wt)], check=False)
            except Exception:
                # Cleanup is best-effort; we still try filesystem removal.
                pass
            # Even with `--force`, on Windows + Docker bind mounts git
            # sometimes leaves the directory behind. Try a filesystem-level
            # cleanup as a backstop. On failure (locked file, etc.) we log
            # via prune-on-next-run instead of crashing the probe.
            if wt.exists():
                try:
                    shutil.rmtree(wt, ignore_errors=True)
                except Exception:
                    pass
            self._worktree_path = None
            self._created = False

    @classmethod
    def prune_stale(cls, repo: GitRepository, *, root: Optional[Path] = None) -> List[str]:
        """Discard worktrees from prior crashed runs.

        Call once at scan start. Returns the list of worktree dirs that
        were removed. The git-side prune is also run so the .git/worktrees
        registry stays clean.
        """
        removed: List[str] = []
        try:
            repo._run_git(["worktree", "prune"], check=False)
        except Exception:
            pass

        prune_root = (root or (repo.repo_path / ".payhorizon-worktrees")).expanduser()
        if not prune_root.is_dir():
            return removed
        for child in prune_root.iterdir():
            if not child.is_dir():
                continue
            if not child.name.startswith("probe-"):
                continue
            # Best-effort filesystem removal; git's prune already handled
            # the registry side above.
            try:
                shutil.rmtree(child, ignore_errors=True)
                removed.append(str(child))
            except Exception:
                pass
        return removed
