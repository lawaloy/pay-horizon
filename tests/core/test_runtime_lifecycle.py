"""Unit tests for the `payhorizon up`/`down` lifecycle helpers.

These tests focus on the *resolution* layer (which file to use, which
template to invoke, how to surface user-facing errors) rather than on
shelling out to docker compose. The shell-out itself is exercised in
`test_cli.py` via the runner-injection seam.
"""

from pathlib import Path

import pytest

from payhorizon.core.lifecycle.runtime_lifecycle import (
    LifecycleError,
    ResolvedLifecycle,
    find_repo_root,
    resolve,
    resolve_compose_template,
    resolve_env_file,
    run_compose,
    runtime_container_running,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    """A minimal repo-root layout that the resolvers will be happy with."""
    (tmp_path / "profiles" / "mastodon").mkdir(parents=True)
    (tmp_path / "runtimes" / "rails").mkdir(parents=True)
    (tmp_path / "runtimes" / "rails" / "docker-compose.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    return tmp_path


@pytest.fixture
def docker_profile(repo_root: Path) -> Path:
    """A docker-typed profile with the env file present."""
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("runtime:\n  type: docker\n  framework: rails\n", encoding="utf-8")
    (repo_root / "profiles" / "mastodon" / "changed_tests.env").write_text(
        "PROJECT=mastodon\n", encoding="utf-8"
    )
    return profile


# ---------------------------------------------------------------------------
# find_repo_root
# ---------------------------------------------------------------------------


def test_find_repo_root_locates_directory_with_profiles_and_runtimes(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    assert find_repo_root(profile) == repo_root


def test_find_repo_root_walks_up_through_arbitrary_depth(repo_root: Path):
    deeper = repo_root / "profiles" / "mastodon" / "nested" / "subdir"
    deeper.mkdir(parents=True)
    profile = deeper / "weird_layout.yaml"
    profile.write_text("", encoding="utf-8")

    assert find_repo_root(profile) == repo_root


def test_find_repo_root_errors_when_no_repo_layout_above(tmp_path: Path):
    profile = tmp_path / "isolated.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        find_repo_root(profile)

    assert "profiles/" in str(exc.value) and "runtimes/" in str(exc.value)


# ---------------------------------------------------------------------------
# resolve_env_file
# ---------------------------------------------------------------------------


def test_resolve_env_file_returns_sibling_env(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")
    env = repo_root / "profiles" / "mastodon" / "changed_tests.env"
    env.write_text("PROJECT=x\n", encoding="utf-8")

    assert resolve_env_file(profile) == env.resolve()


def test_resolve_env_file_points_at_example_when_present(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")
    example = repo_root / "profiles" / "mastodon" / "changed_tests.env.example"
    example.write_text("PROJECT=x\n", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_env_file(profile)

    msg = str(exc.value)
    assert str(example) in msg
    assert "Copy" in msg


def test_resolve_env_file_errors_when_neither_env_nor_example(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_env_file(profile)

    assert ".env.example" in str(exc.value)


def test_resolve_env_file_rejects_non_yaml_path(tmp_path: Path):
    not_a_profile = tmp_path / "config.json"
    not_a_profile.write_text("{}", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_env_file(not_a_profile)

    assert ".yaml" in str(exc.value)


# ---------------------------------------------------------------------------
# resolve_compose_template
# ---------------------------------------------------------------------------


def test_resolve_compose_template_finds_runtimes_framework(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    compose = resolve_compose_template(
        {"runtime": {"type": "docker", "framework": "rails"}},
        profile,
    )

    assert compose == (repo_root / "runtimes" / "rails" / "docker-compose.yml")


def test_resolve_compose_template_rejects_local_runtime(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "smoke.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_compose_template({"runtime": {"type": "local"}}, profile)

    assert "docker runtimes" in str(exc.value)


def test_resolve_compose_template_requires_framework_field(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_compose_template({"runtime": {"type": "docker"}}, profile)

    assert "runtime.framework" in str(exc.value)


def test_resolve_compose_template_errors_on_missing_template_dir(repo_root: Path):
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_compose_template(
            {"runtime": {"type": "docker", "framework": "django"}},
            profile,
        )

    assert "runtimes/django" in str(exc.value).replace("\\", "/")


def test_resolve_compose_template_errors_on_missing_compose_file(repo_root: Path):
    (repo_root / "runtimes" / "rails" / "docker-compose.yml").unlink()
    profile = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError) as exc:
        resolve_compose_template(
            {"runtime": {"type": "docker", "framework": "rails"}},
            profile,
        )

    assert "docker-compose.yml" in str(exc.value)


# ---------------------------------------------------------------------------
# resolve (top-level)
# ---------------------------------------------------------------------------


def test_resolve_returns_compose_env_and_framework(docker_profile: Path):
    profile = {"runtime": {"type": "docker", "framework": "rails"}}

    resolved = resolve(profile, docker_profile)

    assert resolved.framework == "rails"
    assert resolved.compose_file.name == "docker-compose.yml"
    assert resolved.env_file.name == "changed_tests.env"


def test_resolve_propagates_missing_env_error(repo_root: Path):
    profile_path = repo_root / "profiles" / "mastodon" / "changed_tests.yaml"
    profile_path.write_text("", encoding="utf-8")

    with pytest.raises(LifecycleError):
        resolve(
            {"runtime": {"type": "docker", "framework": "rails"}},
            profile_path,
        )


# ---------------------------------------------------------------------------
# ResolvedLifecycle.base_command
# ---------------------------------------------------------------------------


def test_base_command_includes_compose_file_and_env_file(tmp_path: Path):
    compose = tmp_path / "compose.yml"
    env = tmp_path / "test.env"
    resolved = ResolvedLifecycle(compose_file=compose, env_file=env, framework="rails")

    cmd = resolved.base_command()

    assert cmd[:4] == ["docker", "compose", "-f", str(compose)]
    assert "--env-file" in cmd
    assert str(env) in cmd


# ---------------------------------------------------------------------------
# run_compose (with injected runner)
# ---------------------------------------------------------------------------


class _FakeRunner:
    def __init__(self, returncode: int = 0):
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str] | None] = []
        self._returncode = returncode

    def run(self, cmd, *, env=None, **kwargs):
        self.calls.append(list(cmd))
        self.envs.append(env)

        class _Completed:
            returncode = self._returncode

        # Capture _returncode as a closure for nested class.
        c = _Completed()
        c.returncode = self._returncode
        return c


def test_run_compose_appends_extra_args_to_base_command(tmp_path: Path):
    resolved = ResolvedLifecycle(
        compose_file=tmp_path / "compose.yml",
        env_file=tmp_path / "test.env",
        framework="rails",
    )
    runner = _FakeRunner(returncode=0)

    rc = run_compose(resolved, ["up", "-d", "--build"], runner=runner)

    assert rc == 0
    assert runner.calls[0][-3:] == ["up", "-d", "--build"]
    assert runner.calls[0][:2] == ["docker", "compose"]


def test_run_compose_propagates_nonzero_exit(tmp_path: Path):
    resolved = ResolvedLifecycle(
        compose_file=tmp_path / "compose.yml",
        env_file=tmp_path / "test.env",
        framework="rails",
    )
    runner = _FakeRunner(returncode=2)

    rc = run_compose(resolved, ["down"], runner=runner)

    assert rc == 2


def test_run_compose_merges_env_overrides_into_os_environ(tmp_path, monkeypatch):
    resolved = ResolvedLifecycle(
        compose_file=tmp_path / "compose.yml",
        env_file=tmp_path / "test.env",
        framework="rails",
    )
    runner = _FakeRunner(returncode=0)
    monkeypatch.setenv("REGR_A_TEST_MARK", "from_parent")

    rc = run_compose(
        resolved,
        ["up", "-d"],
        env_overrides={"PROJECT_REPO_PATH": "/abs/repo", "COMPOSE_SPECIFIC": "1"},
        runner=runner,
    )

    assert rc == 0
    env = runner.envs[0]
    assert env is not None
    assert env["REGR_A_TEST_MARK"] == "from_parent"
    assert env["PROJECT_REPO_PATH"] == "/abs/repo"
    assert env["COMPOSE_SPECIFIC"] == "1"


# ---------------------------------------------------------------------------
# runtime_container_running
# ---------------------------------------------------------------------------


def test_runtime_container_running_returns_false_for_empty_name():
    assert runtime_container_running("") is False


def test_runtime_container_running_true_when_inspect_reports_true(monkeypatch):
    """`docker inspect` exits 0 with `true\\n` for a running container."""

    class _Completed:
        returncode = 0
        stdout = "true\n"
        stderr = ""

    captured: dict[str, list[str]] = {}

    def fake_run(cmd, capture_output=False, text=False, timeout=None, **_kwargs):
        captured["cmd"] = list(cmd)
        return _Completed()

    monkeypatch.setattr(
        "payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", fake_run
    )

    assert runtime_container_running("payhorizon-mastodon-runtime") is True
    assert captured["cmd"] == [
        "docker",
        "inspect",
        "-f",
        "{{.State.Running}}",
        "payhorizon-mastodon-runtime",
    ]


def test_runtime_container_running_false_when_inspect_reports_false(monkeypatch):
    """Stopped/exited container -> inspect returns `false\\n`, exit 0."""

    class _Completed:
        returncode = 0
        stdout = "false\n"
        stderr = ""

    monkeypatch.setattr(
        "payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run",
        lambda *a, **kw: _Completed(),
    )

    assert runtime_container_running("anything") is False


def test_runtime_container_running_false_when_inspect_errors(monkeypatch):
    """Missing container -> non-zero exit. We treat this as not-running."""

    class _Completed:
        returncode = 1
        stdout = ""
        stderr = "Error: No such object: anything"

    monkeypatch.setattr(
        "payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run",
        lambda *a, **kw: _Completed(),
    )

    assert runtime_container_running("anything") is False


def test_runtime_container_running_false_when_docker_cli_missing(monkeypatch):
    """No docker on PATH -> OSError. We swallow it; daemon-readiness is checked
    separately by `ensure_docker_ready`, this helper just answers a boolean."""

    def boom(*a, **kw):
        raise OSError("no docker")

    monkeypatch.setattr(
        "payhorizon.core.lifecycle.runtime_lifecycle.subprocess.run", boom
    )

    assert runtime_container_running("anything") is False
