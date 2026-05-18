"""Git operations routed through an EnvironmentRunner.

Important design point: this class never touches the repository's
filesystem directly. Every git command goes through `runner.run(...)`,
which means the orchestrator can be on a different machine / OS / FS
than the repo (Docker container, remote SSH, etc.) without any
coupling. Validation that the repo exists is the job of `doctor`, not
this constructor.
"""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ..runner.environment_runner import EnvironmentRunner


@dataclass
class TransplantReport:
    """Summary of a ``transplant_files()`` call.

    ``copied`` are paths whose ``git show`` succeeded and whose contents
    were written to the worktree. ``missing`` are paths that didn't exist
    at the source commit (test file added later, file renamed, etc.) --
    we skip them so the surviving paths still run, instead of failing the
    whole probe over one stale entry. ``errors`` collects the rare git-
    show failures that aren't simply "missing path" (corrupt tree, bad
    permissions, etc.).
    """

    copied: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    errors: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> Dict[str, object]:
        return {"copied": list(self.copied), "missing": list(self.missing), "errors": dict(self.errors)}


class GitRepository:
    def __init__(self, repo_path: str, runner: EnvironmentRunner):
        # Keep the path as-given. Don't `.resolve()` here: with non-Local
        # runners the path is interpreted on the target, not the host.
        self.repo_path = Path(repo_path).expanduser()
        self.runner = runner

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _quote(arg: str) -> str:
        """POSIX-shell-safe quoting of a single arg.

        Runners execute commands via shell, so we must produce a single
        command string. shlex.quote() handles spaces and metacharacters.
        """
        return shlex.quote(arg)

    def _run_git(self, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
        # Docker profiles route git through `LocalRunner` (see `cli._build_git_runner`),
        # so this method no longer needs to compensate for Windows-bind-mount lock-file
        # races inside the container. Keeping the runner abstraction here means a future
        # remote-git runner (SSH, etc.) drops in without changes.
        command = "git " + " ".join(self._quote(a) for a in args)
        completed = self.runner.run(command, self.repo_path)

        if check and completed.returncode != 0:
            raise subprocess.CalledProcessError(
                returncode=completed.returncode,
                cmd=command,
                output=completed.stdout,
                stderr=completed.stderr,
            )

        return completed

    # ------------------------------------------------------------------
    # Public API (unchanged signatures)
    # ------------------------------------------------------------------

    def checkout(self, commit_hash: str, *, force: bool = False) -> None:
        args = ["checkout", "--quiet"]
        if force:
            args.append("--force")
        args.append(commit_hash)
        self._run_git(args)

    def restore_branch(self, branch: str, *, force: bool = False) -> None:
        args = ["checkout", "--quiet"]
        if force:
            args.append("--force")
        args.append(branch)
        self._run_git(args, check=False)

    def current_commit(self) -> str:
        return self._run_git(["rev-parse", "HEAD"]).stdout.strip()

    def get_parent(self, commit_hash: str) -> Optional[str]:
        # Use first parent from `%P`, not `rev-parse <sha>^`. Combined with
        # LocalRunner + Windows `shell=True`, caret is a CMD metacharacter and
        # POSIX quoting from `shlex.quote` does not reliably reach git as a lone
        # parent suffix — yielding rev-parse failures and SKIPPED_NO_PARENT for
        # every candidate. `git show --format=%P` only passes alphanumerics.
        parents = self.parent_hashes(commit_hash)
        return parents[0] if parents else None

    def parent_hashes(self, commit_hash: str) -> List[str]:
        """All immediate parents of ``commit_hash`` (empty for root commits)."""
        result = self._run_git(["show", "-s", "--format=%P", commit_hash], check=False)
        if result.returncode != 0:
            return []
        parts = result.stdout.strip().split()
        return [p for p in parts if p]

    def list_commits(self, branch: str = "main", max_count: int = 100) -> List[str]:
        result = self._run_git(
            ["rev-list", "--first-parent", f"--max-count={max_count}", branch]
        )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def commit_message(self, commit_hash: str) -> str:
        # Use `show` (not `log`) so the command path matches other read-only
        # inspection calls; some Windows + `docker exec bash -lc` setups have
        # been flaky with `log` on first-parent SHAs from `rev-list`.
        return self._run_git(["show", "-s", "--format=%B", commit_hash]).stdout.strip()

    def changed_files(self, commit_hash: str) -> List[str]:
        result = self._run_git(
            ["diff-tree", "--no-commit-id", "--name-only", "-r", commit_hash]
        )
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def list_files_at(self, commit_hash: str) -> List[str]:
        """All tracked blob paths at ``commit_hash`` (for glob-based overlays)."""
        result = self._run_git(["ls-tree", "-r", "--name-only", commit_hash], check=False)
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def read_file_at(self, commit_hash: str, path: str) -> Optional[str]:
        """Return the textual contents of ``path`` at ``commit_hash``, or None.

        Thin wrapper over ``git show <commit_hash>:<path>``. Returns ``None``
        on any failure (path missing at that commit, file deleted in a
        rename, encoding error, etc.) -- callers use the missing answer to
        differentiate "this file didn't exist yet at this commit" from
        "the file exists and contains X bytes." Never raises.

        Used by the heuristic ``generated_source_check`` signal to evaluate
        a candidate's blob across hundreds of historical commits without
        ever paying for ``git checkout`` or a Docker probe -- microseconds
        per call instead of tens of seconds.
        """
        if not commit_hash or not path:
            return None
        spec = f"{commit_hash}:{path}"
        completed = self._run_git(["show", spec], check=False)
        if completed.returncode != 0:
            return None
        # ``runner.run`` returns text already; ``git show`` on a text file is
        # safe to treat as utf-8. If we ever extend this to binary blobs
        # (images, build artifacts), add a binary-output mode to the runner.
        return completed.stdout

    def restore_paths_from(self, commit_hash: str, paths: List[str]) -> None:
        """Overwrite `paths` in the working tree with the version at `commit_hash`.

        Equivalent to `git checkout <commit_hash> -- <paths...>`. Used by the
        regression search to put the *fix commit's* test files on top of an
        ancestor commit's working tree—layering updated tests onto an older tree
        to ask ``would this test have failed before the fix?``.

        The paths are also staged afterwards (git checkout's default), which
        is harmless: we never commit, and the next `checkout(<other_commit>)`
        will reset the worktree wholesale.

        Limitation: hard-fails if ANY path in ``paths`` is missing from
        ``commit_hash``. Use ``transplant_files`` for the resilient version
        that skips missing paths and reports which transplanted, which were
        absent at source, and which had unexpected git-show errors.
        """
        if not paths:
            return
        self._run_git(["checkout", commit_hash, "--", *paths])

    def transplant_files(
        self,
        source_commit: str,
        paths: List[str],
        *,
        dest_root: Optional[Path] = None,
    ) -> TransplantReport:
        """Copy ``paths`` from ``source_commit`` into the worktree, resilient.

        Mirrors the Payhorizon ``transplant_files`` helper. For each path:
        runs ``git show <source_commit>:<path>``, and if it succeeds writes
        the bytes to the worktree at the same relative path (creating any
        missing parent directories). If the path doesn't exist at
        ``source_commit`` we record it under ``missing`` and move on,
        instead of failing the whole transplant.

        Why prefer this over ``restore_paths_from`` for regression search:

        - ``git checkout <commit> -- <path>`` aborts at the FIRST missing
          path, taking down the whole probe. ``transplant_files`` keeps
          going, so a commit where the modern test was renamed still lets
          us run the surviving overlay tests (and surface the missing-path
          telemetry to JSONL so the user can fix the companion-tests rule).

        - ``git checkout`` *also* stages the transplanted paths into the
          index. That's harmless when the next op is another ``checkout``,
          but contaminates ``git status`` between transplants. Direct
          ``git show`` + write keeps the index untouched.

        Used internally by the regression search for the cherry-pick step.
        Caller can override the worktree root via ``dest_root`` (rare;
        unit tests mostly).
        """
        report = TransplantReport()
        if not paths:
            return report

        # ``dest_root`` is the on-host worktree the orchestrator can write
        # to directly. For LocalRunner, that's ``self.repo_path``. For
        # DockerRunner the bind-mount means the host path IS the container
        # workspace -- writing on host is observed in container.
        write_root = (dest_root or self.repo_path).expanduser()

        for raw_path in paths:
            path = (raw_path or "").strip()
            if not path:
                continue
            spec = f"{source_commit}:{path}"
            completed = self._run_git(["show", spec], check=False)
            stderr_lower = (completed.stderr or "").lower()
            if completed.returncode != 0:
                # Distinguish "path not present at source" from genuine errors.
                # Git's "fatal: path '<x>' does not exist in '<sha>'" is the
                # canonical missing-path signal; treat anything else as error.
                if (
                    "does not exist" in stderr_lower
                    or "exists on disk, but not in" in stderr_lower
                    or "unknown revision or path" in stderr_lower
                ):
                    report.missing.append(path)
                else:
                    report.errors[path] = (completed.stderr or completed.stdout or "git show failed").strip()
                continue

            target = write_root / path
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                # ``capture_output=True`` returns text; `git show <sha>:<path>`
                # is text-safe for source/test files. If we ever extend this
                # to binary blobs, switch to ``-z`` + raw bytes by adding a
                # binary-output mode to CommandRunner.
                target.write_text(completed.stdout, encoding="utf-8", newline="")
            except OSError as exc:
                report.errors[path] = f"write failed: {exc}"
                continue
            report.copied.append(path)

        return report
