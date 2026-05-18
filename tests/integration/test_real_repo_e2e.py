"""Optional E2E: real ``git`` checkout + real ``cli.scan()`` (no mocks).

Enable with ``PAYHORIZON_E2E_REPO`` pointing at a clone (e.g. Mastodon).
See ``tests/integration/README.md``.
"""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

from payhorizon import cli
from payhorizon.core.dataset.dataset_catalog import validate_regression_row

pytestmark = pytest.mark.skipif(
    not os.environ.get("PAYHORIZON_E2E_REPO"),
    reason="Set PAYHORIZON_E2E_REPO to a git checkout path to run real-repo E2E",
)


def _repo() -> Path:
    p = Path(os.environ["PAYHORIZON_E2E_REPO"]).expanduser().resolve()
    if not p.is_dir():
        pytest.fail(f"PAYHORIZON_E2E_REPO is not a directory: {p}")
    git_dir = p / ".git"
    if not git_dir.exists():
        pytest.fail(f"PAYHORIZON_E2E_REPO has no .git: {p}")
    return p


def _branch() -> str:
    return os.environ.get("PAYHORIZON_E2E_BRANCH", "main").strip() or "main"


def _git_ok(repo: Path, branch: str) -> None:
    r = subprocess.run(
        ["git", "rev-parse", "--verify", branch],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        pytest.fail(
            f"Branch {branch!r} missing in {repo} (set PAYHORIZON_E2E_BRANCH). stderr={r.stderr!r}"
        )


def _write_profile(
    path: Path,
    *,
    repo: Path,
    branch: str,
    jsonl: Path,
    max_commits: int,
    keywords: list[str],
) -> None:
    # Use command adapter so any git repo qualifies (not only Rails layouts).
    # Signal matches shipped smoke profiles: always exits 0 on a healthy clone.
    keys = "[" + ", ".join(repr(k) for k in keywords) + "]"
    body = textwrap.dedent(
        f'''
        project:
          name: e2e_target
          type: command
          repo_path: {repo.as_posix()}
          branch: {branch}

        runtime:
          type: local

        probes:
          - name: git_ok
            command: "git --version"
            required: true

        candidate_detection:
          max_commits: {max_commits}
          keywords: {keys}

        signals:
          - name: e2e_git_status
            command: "git status --short"

        classification:
          good_exit_codes: [0]
          bad_exit_codes: [1]
          inconclusive_patterns:
            - "fatal:"
            - "not a git repository"

        search:
          max_back_steps: 5
          use_bisect: false
          replay_validate: false

        output:
          path: {jsonl.as_posix()}
        '''
    ).lstrip()
    path.write_text(body, encoding="utf-8")


def _skip_doctor_default() -> bool:
    return os.environ.get("PAYHORIZON_E2E_SKIP_DOCTOR", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )


@pytest.fixture()
def checkout() -> Path:
    r = _repo()
    _git_ok(r, _branch())
    return r


def test_e2e_real_repo_scan_wiring(tmp_path: Path, checkout: Path) -> None:
    """Fast: zero candidates (impossible keyword), still runs full scan harness."""
    profile = tmp_path / "e2e_wiring.yaml"
    out = tmp_path / "out.jsonl"
    _write_profile(
        profile,
        repo=checkout,
        branch=_branch(),
        jsonl=out,
        max_commits=5,
        keywords=["___no_candidate_keyword___"],
    )
    rc = cli.scan(str(profile), skip_doctor=_skip_doctor_default())
    assert rc == 0
    assert out.is_file()
    text = out.read_text(encoding="utf-8").strip()
    assert text == "", "wiring mode should emit no rows when no candidates match"


@pytest.mark.skipif(
    os.environ.get("PAYHORIZON_E2E_MINE", "").strip().lower() not in ("1", "true", "yes"),
    reason="Set PAYHORIZON_E2E_MINE=1 to run a real full-scan pass (slower)",
)
def test_e2e_real_repo_mining(tmp_path: Path, checkout: Path) -> None:
    max_commits = int(os.environ.get("PAYHORIZON_E2E_MAX_COMMITS", "12"))
    profile = tmp_path / "e2e_mine.yaml"
    out = tmp_path / "mine.jsonl"
    _write_profile(
        profile,
        repo=checkout,
        branch=_branch(),
        jsonl=out,
        max_commits=max_commits,
        keywords=["fix", "bug", "regression"],
    )
    rc = cli.scan(str(profile), skip_doctor=_skip_doctor_default())
    assert rc == 0
    rows = []
    for line in out.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    assert rows, (
        "expected at least one candidate in the scanned window; "
        "raise PAYHORIZON_E2E_MAX_COMMITS or pick a branch with fixing-style commits"
    )
    for row in rows:
        errs = validate_regression_row(row)
        assert errs == [], errs
