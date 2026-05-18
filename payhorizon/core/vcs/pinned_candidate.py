"""Resolve a single fixing candidate from a GitHub PR number or a commit ref.

Used by ``payhorizon scan --candidate-pr`` / ``--candidate-commit`` so users can
target one change instead of enumerating recent history.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from payhorizon.core.runner.command_runner import subprocess_capture_text_kw
from payhorizon.core.vcs.git_repository import GitRepository
from payhorizon.core.base.models import CandidateFix
from payhorizon.core.config.profile import ProfileError

_OID_HEX = re.compile(r"^[0-9a-f]{7,40}$", re.I)

_GITHUB_HTTPS = re.compile(
    r"(?:https?://)?github\.com[/:](?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?(?:[/:]|$)",
    re.IGNORECASE,
)
_GITHUB_SSH = re.compile(
    r"git@github\.com:(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?$",
    re.IGNORECASE,
)


def parse_github_repo_slug(url: str) -> Optional[Tuple[str, str]]:
    """Return ``(owner, repo)`` if ``url`` looks like a GitHub repo URL, else None."""
    s = (url or "").strip()
    if not s:
        return None
    m = _GITHUB_HTTPS.search(s) or _GITHUB_SSH.search(s)
    if not m:
        return None
    owner = m.group("owner")
    repo = m.group("repo").rstrip("/")
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    return owner, repo


def parse_github_repo_arg(slug: str) -> Tuple[str, str]:
    """Parse ``OWNER/REPO`` from CLI ``--github-repo``."""
    s = (slug or "").strip()
    parts = [p for p in s.split("/") if p]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ProfileError(
            f"Invalid --github-repo {slug!r}: expected OWNER/REPO (e.g. mastodon/mastodon)."
        )
    return parts[0], parts[1]


def github_repo_from_profile(profile: Dict) -> Optional[Tuple[str, str]]:
    ws = profile.get("workspace") or {}
    proj = profile.get("project") or {}
    for key in ("upstream",):
        raw = ws.get(key) or proj.get(key)
        if isinstance(raw, str):
            slug = parse_github_repo_slug(raw)
            if slug:
                return slug
    return None


def ls_remote_pull_merge_oid(repo: GitRepository, remote: str, pr: int) -> Optional[str]:
    """Best-effort: read merge commit OID from ``refs/pull/<pr>/merge`` without fetching."""
    ref = f"refs/pull/{int(pr)}/merge"
    result = repo._run_git(["ls-remote", remote, ref], check=False)
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        oid = line.split("\t", 1)[0].strip()
        if _OID_HEX.match(oid):
            return oid
    return None


def _gh_pr_merge_oid(owner: str, repo: str, pr: int) -> Optional[str]:
    """Use GitHub CLI when available (helps private repos)."""
    if not shutil.which("gh"):
        return None
    cmd = [
        "gh",
        "pr",
        "view",
        str(pr),
        "--repo",
        f"{owner}/{repo}",
        "--json",
        "mergeCommit",
    ]
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            **subprocess_capture_text_kw(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return None
    mc = data.get("mergeCommit")
    if isinstance(mc, dict) and mc.get("oid"):
        return str(mc["oid"])
    return None


def resolve_pr_to_merge_oid(
    repo: GitRepository,
    owner: str,
    repo_name: str,
    pr: int,
    *,
    pull_remote: str,
) -> Tuple[str, str, str]:
    """Return ``(merge_oid, resolver_note, remote_hint)``.

    Tries ``git ls-remote`` on the chosen remote (and ``upstream``) first, then
    ``gh pr view`` when the GitHub CLI is installed.
    """
    remotes = [pull_remote]
    if pull_remote != "upstream":
        remotes.append("upstream")

    for remote in remotes:
        oid = ls_remote_pull_merge_oid(repo, remote, pr)
        if oid:
            return oid, f"git ls-remote {remote} refs/pull/{pr}/merge", remote

    oid = _gh_pr_merge_oid(owner, repo_name, pr)
    if oid:
        return oid, "gh pr view (mergeCommit)", pull_remote

    raise ProfileError(
        f"Could not resolve PR #{pr} to a merge commit for {owner}/{repo_name}. "
        "Merged PRs expose refs/pull/<n>/merge on the GitHub remote — ensure "
        f"'git ls-remote <remote> refs/pull/{pr}/merge' succeeds, or install "
        "the GitHub CLI (`gh`) and authenticate for private repos."
    )


def commit_object_in_repo(repo: GitRepository, oid: str) -> bool:
    r = repo._run_git(["cat-file", "-t", oid], check=False)
    return r.returncode == 0 and r.stdout.strip() == "commit"


def ensure_pr_merge_commit_local(
    repo: GitRepository,
    *,
    pr: int,
    oid: str,
    remotes: Tuple[str, ...],
) -> None:
    """Fetch ``refs/pull/<pr>/merge`` from one of ``remotes`` until ``oid`` exists locally."""
    if commit_object_in_repo(repo, oid):
        return
    tried: List[str] = []
    seen: set[str] = set()
    for remote in remotes:
        remote = remote.strip()
        if not remote or remote in seen:
            continue
        seen.add(remote)
        tried.append(remote)
        fr = repo._run_git(["fetch", remote, f"refs/pull/{pr}/merge"], check=False)
        if fr.returncode == 0 and commit_object_in_repo(repo, oid):
            return

    raise ProfileError(
        f"Could not fetch PR #{pr} merge commit {oid[:12]}… into this clone "
        f"(tried remotes: {', '.join(tried) or 'none'})."
    )


def resolve_ref_to_commit_oid(repo: GitRepository, ref: str) -> str:
    """Resolve a committish to a full object id (must exist in this clone).

    Runs ``git`` with an argv list (no shell) so Windows ``cmd`` does not treat
    ``^`` in ``…^{commit}`` as an escape when users pin ``--candidate-commit`` /
    PR merge SHAs (``LocalRunner`` uses ``shell=True`` for generic commands).
    """
    ref = ref.strip()
    kw: Dict[str, object] = {
        "capture_output": True,
        "text": True,
        "cwd": str(repo.repo_path),
    }
    kw.update(subprocess_capture_text_kw())
    cp = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        check=False,
        **kw,
    )
    if cp.returncode != 0:
        msg = (cp.stderr or cp.stdout or "rev-parse failed").strip()
        raise ProfileError(f"Unknown commit/ref {ref!r} in repository: {msg}")
    return cp.stdout.strip().splitlines()[-1].strip()


def candidate_fix_from_oid(
    repo: GitRepository,
    full_oid: str,
    *,
    source: str,
) -> CandidateFix:
    """Build a :class:`CandidateFix` from an existing commit in the repo."""
    message = repo.commit_message(full_oid)
    changed = repo.changed_files(full_oid)
    parent = repo.get_parent(full_oid)
    return CandidateFix(
        commit_hash=full_oid,
        parent_hash=parent,
        message=message,
        changed_files=changed,
        source=source,
    )


def warn_if_not_branch_ancestor(
    repo: GitRepository, commit_oid: str, branch: str
) -> Optional[str]:
    """Return a warning string if ``commit_oid`` is not an ancestor of ``branch``."""
    r = repo._run_git(["merge-base", "--is-ancestor", commit_oid, branch], check=False)
    if r.returncode == 0:
        return None
    return (
        f"Note: {commit_oid[:8]} is not an ancestor of {branch!r} in this clone — "
        "regression window / results may not match what you expect on that branch."
    )
