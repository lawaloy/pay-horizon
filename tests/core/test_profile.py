import os
from pathlib import Path

import pytest

from payhorizon.core.config.profile import load_profile


def test_load_profile_resolves_relative_repo_path(tmp_path, monkeypatch):
    profile_file = tmp_path / "profiles" / "mastodon_profile.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
project:
  name: mastodon
  type: rails
  repo_path: ../mastodon
  branch: main
""",
        encoding="utf-8",
    )

    profile = load_profile(str(profile_file))
    assert profile["project"]["repo_path"] == str((profile_file.parent / ".." / "mastodon").resolve())


def test_load_profile_expands_env_var_repo_path(tmp_path, monkeypatch):
    profile_file = tmp_path / "profiles" / "mastodon_profile.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
project:
  name: mastodon
  type: rails
  repo_path: ${MASTODON_REPO}
  branch: main
""",
        encoding="utf-8",
    )

    expected = tmp_path / "mastodon_repo"
    monkeypatch.setenv("MASTODON_REPO", str(expected))

    profile = load_profile(str(profile_file))
    assert profile["project"]["repo_path"] == str(expected)


def test_load_profile_derives_repo_path_from_workspace(tmp_path):
    """When repo_path is omitted, derive <workspace.repos_root>/<project.name>."""
    profile_file = tmp_path / "profiles" / "mastodon.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
workspace:
  repos_root: ../meta_projects
project:
  name: mastodon
  type: rails
""",
        encoding="utf-8",
    )

    profile = load_profile(str(profile_file))
    expected = (profile_file.parent / ".." / "meta_projects").resolve() / "mastodon"
    assert profile["project"]["repo_path"] == str(expected)
    assert profile["workspace"]["repos_root"] == str(
        (profile_file.parent / ".." / "meta_projects").resolve()
    )


def test_load_profile_explicit_repo_path_wins_over_workspace(tmp_path):
    profile_file = tmp_path / "profiles" / "p.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
workspace:
  repos_root: ../meta_projects
project:
  name: mastodon
  repo_path: ../somewhere_else
""",
        encoding="utf-8",
    )
    profile = load_profile(str(profile_file))
    expected = (profile_file.parent / ".." / "somewhere_else").resolve()
    assert profile["project"]["repo_path"] == str(expected)


def test_load_profile_workspace_expands_env_vars(tmp_path, monkeypatch):
    profile_file = tmp_path / "profiles" / "p.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
workspace:
  repos_root: ${PAYHORIZON_REPOS}
project:
  name: foo
""",
        encoding="utf-8",
    )
    repos_root = tmp_path / "absolute_repos"
    monkeypatch.setenv("PAYHORIZON_REPOS", str(repos_root))

    profile = load_profile(str(profile_file))
    assert profile["workspace"]["repos_root"] == str(repos_root)
    assert profile["project"]["repo_path"] == str(repos_root / "foo")


def test_load_profile_empty_or_missing_project_is_tolerated(tmp_path):
    profile_file = tmp_path / "profiles" / "p.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text("runtime:\n  type: local\n", encoding="utf-8")

    profile = load_profile(str(profile_file))
    assert profile.get("runtime", {}).get("type") == "local"
    assert "project" not in profile


# ---------------------------------------------------------------------------
# Docker-runtime profiles: repo_path derived from .env's PROJECT_REPO_PATH.
# This is intentionally a *different* resolution path than local profiles --
# the .env file is the single source of per-developer truth that compose
# already reads.
# ---------------------------------------------------------------------------


def _docker_profile_with_env(
    tmp_path: Path,
    *,
    env_body: str | None = None,
    yaml_extra: str = "",
) -> Path:
    """Write a minimal docker-runtime profile + sibling .env, return the YAML."""
    profile_dir = tmp_path / "profiles" / "mastodon"
    profile_dir.mkdir(parents=True)
    profile = profile_dir / "changed_tests.yaml"
    profile.write_text(
        "project:\n"
        "  name: mastodon\n"
        "  type: rails\n"
        "runtime:\n"
        "  type: docker\n"
        "  framework: rails\n"
        "  container: payhorizon-mastodon-runtime\n"
        + yaml_extra,
        encoding="utf-8",
    )
    if env_body is not None:
        (profile_dir / "changed_tests.env").write_text(env_body, encoding="utf-8")
    return profile


def test_docker_profile_derives_repo_path_from_dotenv(tmp_path):
    target = tmp_path / "mastodon_clone"
    profile = _docker_profile_with_env(
        tmp_path,
        env_body=f"PROJECT=mastodon\nPROJECT_REPO_PATH={target}\n",
    )

    loaded = load_profile(str(profile))

    assert loaded["project"]["repo_path"] == str(target)


def test_docker_profile_dotenv_overrides_yaml_repo_path(tmp_path):
    """For docker profiles, the .env wins over any stale YAML repo_path.

    Rationale: the .env is per-developer and gitignored, the YAML is shared.
    Having two sources of truth was the wart we removed; this test pins the
    "single source of truth" rule.
    """
    target = tmp_path / "from_dotenv"
    profile = _docker_profile_with_env(
        tmp_path,
        env_body=f"PROJECT_REPO_PATH={target}\n",
        yaml_extra="  # Stray repo_path in YAML must NOT win over the .env:\n"
        "  # (kept here to simulate a profile mid-migration)\n",
    )
    # Append a stale repo_path to the project block.
    profile.write_text(
        profile.read_text(encoding="utf-8").replace(
            "  type: rails\n",
            "  type: rails\n  repo_path: /should/be/ignored\n",
        ),
        encoding="utf-8",
    )

    loaded = load_profile(str(profile))

    assert loaded["project"]["repo_path"] == str(target)


def test_docker_profile_errors_clearly_when_env_file_missing(tmp_path):
    profile = _docker_profile_with_env(tmp_path, env_body=None)

    with pytest.raises(ValueError) as exc:
        load_profile(str(profile))

    msg = str(exc.value)
    assert "env file" in msg
    assert "changed_tests.env" in msg


def test_docker_profile_points_at_example_when_env_is_missing(tmp_path):
    profile = _docker_profile_with_env(tmp_path, env_body=None)
    # The .env.example is what we ship; create one to verify the hint.
    (profile.parent / "changed_tests.env.example").write_text(
        "PROJECT_REPO_PATH=/some/path\n", encoding="utf-8"
    )

    with pytest.raises(ValueError) as exc:
        load_profile(str(profile))

    assert "Copy" in str(exc.value)
    assert "changed_tests.env.example" in str(exc.value)


def test_docker_profile_errors_when_project_repo_path_missing(tmp_path):
    profile = _docker_profile_with_env(
        tmp_path,
        env_body="PROJECT=mastodon\n# No PROJECT_REPO_PATH set.\n",
    )

    with pytest.raises(ValueError) as exc:
        load_profile(str(profile))

    msg = str(exc.value)
    assert "PROJECT_REPO_PATH" in msg
    assert "mastodon" in msg


def test_docker_profile_repo_path_relative_to_profile_dir(tmp_path):
    """Portable layout: same path shape when the clone sits beside profiles/."""
    clone = tmp_path / "mastodon"
    clone.mkdir()
    profile = _docker_profile_with_env(
        tmp_path,
        env_body="PROJECT=mastodon\nPROJECT_REPO_PATH=../../mastodon\n",
    )

    loaded = load_profile(str(profile))

    assert loaded["project"]["repo_path"] == str(clone.resolve())


def test_docker_profile_dotenv_handles_quoted_values_and_comments(tmp_path):
    target = tmp_path / "with_spaces and stuff"
    profile = _docker_profile_with_env(
        tmp_path,
        env_body=(
            "# comment line\n"
            "\n"
            f'PROJECT_REPO_PATH="{target}"\n'
            "PROJECT=mastodon\n"
        ),
    )

    loaded = load_profile(str(profile))

    assert loaded["project"]["repo_path"] == str(target)


def test_docker_profile_dotenv_expands_user_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))      # POSIX
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows
    profile = _docker_profile_with_env(
        tmp_path,
        env_body="PROJECT_REPO_PATH=~/project_clone\n",
    )

    loaded = load_profile(str(profile))

    assert loaded["project"]["repo_path"] == str(tmp_path / "project_clone")


def test_local_profile_resolution_is_unchanged(tmp_path):
    """Regression check: docker logic must not affect local-runtime profiles."""
    profile_file = tmp_path / "profiles" / "smoke.yaml"
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(
        """
project:
  name: mastodon
  repo_path: ../mastodon
runtime:
  type: local
""",
        encoding="utf-8",
    )

    loaded = load_profile(str(profile_file))

    assert loaded["project"]["repo_path"] == str(
        (profile_file.parent / ".." / "mastodon").resolve()
    )
