from pathlib import Path

import pytest

from payhorizon.adapters.command_adapter import CommandAdapter
from payhorizon.core.recovery.recovery_dag import run_recovery_steps


class _Proc:
    __slots__ = ("returncode",)

    def __init__(self, rc: int):
        self.returncode = rc


def test_step_skip_if_skips_run_when_preflight_exits_zero():
    calls: list[str] = []

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(0)

    rows = run_recovery_steps(
        [{"name": "deps", "skip_if": "bundle check", "run": "bundle install"}],
        run_normalized=run_norm,
        freeze_bundle_install=lambda x: x,
    )
    assert calls == ["bundle check"]
    assert rows[0]["skipped"] is True
    assert rows[0]["skip_reason"] == "skip_if_satisfied"


def test_step_only_if_skips_when_gate_nonzero():
    calls: list[str] = []

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(1 if cmd == "test -f Gemfile" else 0)

    rows = run_recovery_steps(
        [{"only_if": {"command": "test -f Gemfile"}, "run": "bundle install"}],
        run_normalized=run_norm,
        freeze_bundle_install=lambda x: x,
    )
    assert calls == ["test -f Gemfile"]
    assert rows[0]["skipped"] is True
    assert rows[0]["skip_reason"] == "only_if_unsatisfied"


def test_retries_then_succeed():
    attempt = {"n": 0}
    calls: list[str] = []

    def run_norm(cmd: str):
        calls.append(cmd)
        attempt["n"] += 1
        if cmd == "flaky" and attempt["n"] <= 2:
            return _Proc(1)
        return _Proc(0)

    rows = run_recovery_steps(
        [{"run": "flaky", "retries": 2}],
        run_normalized=run_norm,
        freeze_bundle_install=lambda x: x,
    )
    assert calls == ["flaky", "flaky", "flaky"]
    assert rows[0]["attempts"] == 3
    assert rows[0]["exit_codes"][-1] == 0


def test_on_fail_stop_halts_later_steps():
    calls: list[str] = []

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(1 if "bad" in cmd else 0)

    rows = run_recovery_steps(
        [
            {"name": "ok", "run": "echo ok"},
            {"name": "bad", "run": "bad", "retries": 0, "on_fail": "stop"},
            {"name": "never", "run": "never"},
        ],
        run_normalized=run_norm,
        freeze_bundle_install=lambda x: x,
    )
    assert "never" not in calls
    assert len(rows) == 2
    assert rows[1]["stopped_chain"] is True


def test_invalid_step_recorded_as_skipped():
    rows = run_recovery_steps(
        ["not-a-dict"],
        run_normalized=lambda c: _Proc(0),
        freeze_bundle_install=lambda x: x,
    )
    assert rows[0]["skipped"] is True
    assert rows[0]["skip_reason"] == "invalid_step_not_a_mapping"


def test_command_adapter_steps_mode_with_post_repair(tmp_path):
    """End-to-end: steps + post_repair; legacy preflight ignored when steps set."""
    runs: list[tuple[str, Path]] = []

    class _Runner:
        target_os = "Linux"

        def run(self, cmd: str, cwd: Path):
            runs.append((cmd, cwd))
            return _Proc(0)

    adapter = CommandAdapter(_Runner())
    profile = {
        "recovery": {
            "steps": [
                {"name": "check", "skip_if": "bundle check", "run": ["bundle install", "bundle check"]},
            ],
            "post_repair_commands": ["touch done"],
        }
    }
    telem = adapter.recovery_prepare(tmp_path, profile)
    assert telem is not None
    assert telem["engine"] == "steps"
    assert len(telem["step_rows"]) == 1
    assert any(cmd == "touch done" for cmd, _ in runs)


def test_fingerprint_match_skips_entire_step_no_gate_no_body(tmp_path):
    """When fingerprint_files match the cached fingerprint, the gate
    (`bundle check` / `yarn install --immutable`) AND the run body MUST
    NOT execute. This is the optimization that turns ~30s/probe of
    recovery into ~0s/probe between adjacent commits with identical
    lockfiles -- the dominant per-probe cost on Mastodon.
    """
    (tmp_path / "Gemfile.lock").write_bytes(b"GEM\n  remote: x\n")

    calls: list[str] = []
    cache: dict[str, str] = {}

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(0)  # simulate `bundle check` passing

    step = {
        "name": "bundle_deps",
        "skip_if": "bundle check",
        "fingerprint_files": ["Gemfile.lock"],
        "run": ["bundle install --quiet", "bundle check"],
    }

    rows1 = run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    # First run: skip_if fired -> ran ONE command (bundle check). Cache populated.
    assert calls == ["bundle check"]
    assert rows1[0]["skip_reason"] == "skip_if_satisfied"
    assert "bundle_deps" in cache
    assert "fingerprint" in rows1[0]

    rows2 = run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    # Second run: fingerprint matches -> ZERO additional commands run.
    assert calls == ["bundle check"], (
        f"fingerprint match must skip the gate AND body; ran extras: "
        f"{calls[1:]}"
    )
    assert rows2[0]["skipped"] is True
    assert rows2[0]["skip_reason"] == "fingerprint_match"


def test_fingerprint_invalidated_when_lockfile_content_changes(tmp_path):
    """A byte-different Gemfile.lock must invalidate the cached fingerprint
    so we re-run the gate (and body if needed). Otherwise we'd serve a
    stale "deps OK" verdict on a commit whose deps actually changed."""
    lockfile = tmp_path / "Gemfile.lock"
    lockfile.write_bytes(b"GEM v1\n")

    calls: list[str] = []
    cache: dict[str, str] = {}

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(0)

    step = {
        "name": "bundle_deps",
        "skip_if": "bundle check",
        "fingerprint_files": ["Gemfile.lock"],
        "run": ["bundle install"],
    }

    run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    assert calls == ["bundle check"]

    # Lockfile changes -> cache must miss.
    lockfile.write_bytes(b"GEM v2\n")
    run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    assert calls == ["bundle check", "bundle check"], (
        f"changed lockfile must re-run the gate; got {calls}"
    )


def test_fingerprint_invalidated_when_run_commands_change(tmp_path):
    """Editing the step's `run` list must invalidate cached fingerprints --
    otherwise switching from `yarn install` to `pnpm install` (etc.) would
    silently keep using the stale 'good' state from the previous tooling."""
    (tmp_path / "Gemfile.lock").write_bytes(b"X")

    calls: list[str] = []
    cache: dict[str, str] = {}

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(0)

    step_a = {
        "name": "deps",
        "skip_if": "check_a",
        "fingerprint_files": ["Gemfile.lock"],
        "run": ["install_a"],
    }
    run_recovery_steps(
        [step_a], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )

    step_b = {**step_a, "run": ["install_b"]}
    run_recovery_steps(
        [step_b], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    # Both gates ran (no fingerprint reuse across different run commands).
    assert calls == ["check_a", "check_a"]


def test_fingerprint_only_cached_after_successful_body(tmp_path):
    """If the run body fails, the fingerprint MUST NOT be cached -- otherwise
    the next probe would skip recovery on a known-broken state."""
    (tmp_path / "Gemfile.lock").write_bytes(b"X")

    calls: list[str] = []
    cache: dict[str, str] = {}

    def run_norm(cmd: str):
        calls.append(cmd)
        # `bundle check` fails -> body runs; body's `bundle install` also fails.
        return _Proc(1)

    step = {
        "name": "bundle_deps",
        "skip_if": "bundle check",
        "fingerprint_files": ["Gemfile.lock"],
        "run": ["bundle install"],
    }

    run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=tmp_path, fingerprint_cache=cache,
    )
    assert "bundle_deps" not in cache, (
        f"failure must NOT cache a fingerprint (would mask broken deps "
        f"on the next probe). cache={cache}"
    )


def test_fingerprint_per_repo_path_isolation(tmp_path):
    """Two repo paths (e.g. main checkout + isolated worktree) must have
    independent fingerprint caches even when they share a step name --
    otherwise a worktree probe could skip recovery based on the main
    checkout's lockfile fingerprint."""
    repo_a = tmp_path / "a"
    repo_a.mkdir()
    (repo_a / "Gemfile.lock").write_bytes(b"a-lock")
    repo_b = tmp_path / "b"
    repo_b.mkdir()
    (repo_b / "Gemfile.lock").write_bytes(b"b-lock")

    cache_a: dict[str, str] = {}
    cache_b: dict[str, str] = {}
    calls: list[str] = []

    def run_norm(cmd: str):
        calls.append(cmd)
        return _Proc(0)

    step = {
        "name": "deps",
        "skip_if": "bundle check",
        "fingerprint_files": ["Gemfile.lock"],
        "run": ["bundle install"],
    }

    run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=repo_a, fingerprint_cache=cache_a,
    )
    run_recovery_steps(
        [step], run_normalized=run_norm, freeze_bundle_install=lambda x: x,
        repo_path=repo_b, fingerprint_cache=cache_b,
    )
    assert cache_a["deps"] != cache_b["deps"], (
        f"different lockfile bytes must produce different fingerprints; "
        f"a={cache_a['deps']} b={cache_b['deps']}"
    )


def test_command_adapter_threads_fingerprint_cache_across_calls(tmp_path):
    """End-to-end via CommandAdapter: two consecutive recovery_prepare calls
    on the same repo with the same lockfile must skip the second step body."""
    (tmp_path / "Gemfile.lock").write_bytes(b"GEM x")
    (tmp_path / "yarn.lock").write_bytes(b"YL x")

    runs: list[str] = []

    class _Runner:
        target_os = "Linux"

        def run(self, cmd: str, cwd):
            runs.append(cmd)
            return _Proc(0)  # all commands succeed (skip_if always passes)

    adapter = CommandAdapter(_Runner())
    profile = {
        "recovery": {
            "steps": [
                {
                    "name": "bundle_deps",
                    "skip_if": "bundle check",
                    "fingerprint_files": ["Gemfile.lock"],
                    "run": ["bundle install"],
                },
                {
                    "name": "js_deps",
                    "skip_if": "yarn install --immutable",
                    "fingerprint_files": ["yarn.lock"],
                    "run": ["yarn install"],
                },
            ]
        }
    }

    adapter.recovery_prepare(tmp_path, profile)
    first_run_count = len(runs)
    assert first_run_count == 2, (
        f"first call: each skip_if must run once (no cache yet). got {runs}"
    )

    adapter.recovery_prepare(tmp_path, profile)
    # Second call: BOTH steps must be fingerprint-skipped -> no new commands.
    assert len(runs) == first_run_count, (
        f"second call must skip both gates via fingerprint cache; "
        f"new commands ran: {runs[first_run_count:]}"
    )


@pytest.mark.parametrize(
    ("cmd_in", "expected_prefix"),
    [
        ("bundle install", "bundle install --frozen"),
        ("bundle install --quiet", "bundle install --frozen --quiet"),
    ],
)
def test_steps_respect_bundle_install_frozen(tmp_path, cmd_in, expected_prefix):
    recorded: list[str] = []

    class _Runner:
        target_os = "Linux"

        def run(self, cmd: str, cwd: Path):
            recorded.append(cmd)
            return _Proc(0)

    adapter = CommandAdapter(_Runner())
    adapter.recovery_prepare(
        tmp_path,
        {
            "recovery": {
                "bundle_install_frozen": True,
                "steps": [{"run": cmd_in}],
            }
        },
    )
    assert recorded[0].startswith(expected_prefix)
