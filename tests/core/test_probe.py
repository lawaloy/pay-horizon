import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from payhorizon.core.diagnostics.probe import (
    ProbeResult,
    ProbeSpec,
    load_probes,
    run_probe,
    run_probes,
)


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_probespec_from_dict_minimal():
    spec = ProbeSpec.from_dict({"name": "ruby", "command": "ruby -v"})
    assert spec is not None
    assert spec.name == "ruby"
    assert spec.command == "ruby -v"
    assert spec.required is True
    assert spec.description == ""


def test_probespec_from_dict_full():
    spec = ProbeSpec.from_dict(
        {
            "name": "redis",
            "command": "redis-cli ping",
            "required": False,
            "description": "Redis service must respond",
        }
    )
    assert spec is not None
    assert spec.required is False
    assert spec.description == "Redis service must respond"


def test_probespec_from_dict_skips_invalid():
    assert ProbeSpec.from_dict({}) is None
    assert ProbeSpec.from_dict({"name": "x"}) is None
    assert ProbeSpec.from_dict({"command": "y"}) is None


def test_load_probes_handles_missing_or_malformed():
    assert load_probes({}) == []
    assert load_probes({"probes": None}) == []
    assert load_probes({"probes": "not a list"}) == []
    assert load_probes({"probes": [None, 1, "foo"]}) == []


def test_load_probes_returns_specs_in_order():
    profile = {
        "probes": [
            {"name": "a", "command": "echo a"},
            {"name": "b", "command": "echo b", "required": False},
            "garbage",
            {"name": "c", "command": "echo c"},
        ]
    }
    specs = load_probes(profile)
    assert [s.name for s in specs] == ["a", "b", "c"]
    assert specs[1].required is False


def test_run_probe_passed_when_exit_zero():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=0, stdout="ruby 3.3.0", stderr="")
    spec = ProbeSpec(name="ruby", command="ruby -v")

    result = run_probe(spec, runner, Path("/tmp"))

    runner.run.assert_called_once_with("ruby -v", Path("/tmp"))
    assert result.passed is True
    assert result.exit_code == 0
    assert result.stdout == "ruby 3.3.0"
    assert result.error is None


def test_run_probe_fails_when_exit_nonzero():
    runner = MagicMock()
    runner.run.return_value = _completed(returncode=1, stderr="not found")
    spec = ProbeSpec(name="ruby", command="ruby -v")

    result = run_probe(spec, runner, Path("/tmp"))

    assert result.passed is False
    assert result.exit_code == 1
    assert "not found" in result.short_message()


def test_run_probe_handles_runner_exception():
    runner = MagicMock()
    runner.run.side_effect = RuntimeError("boom")
    spec = ProbeSpec(name="ruby", command="ruby -v")

    result = run_probe(spec, runner, Path("/tmp"))

    assert result.passed is False
    assert result.exit_code is None
    assert "boom" in (result.error or "")


def test_run_probes_runs_all_in_order():
    runner = MagicMock()
    runner.run.side_effect = [
        _completed(returncode=0, stdout="ok1"),
        _completed(returncode=2, stderr="bad2"),
    ]
    specs = [
        ProbeSpec(name="one", command="cmd1"),
        ProbeSpec(name="two", command="cmd2", required=False),
    ]

    results = run_probes(specs, runner, Path("/tmp"))

    assert [r.spec.name for r in results] == ["one", "two"]
    assert results[0].passed is True
    assert results[1].passed is False


def test_short_message_truncates_and_picks_first_nonempty_line():
    result = ProbeResult(
        spec=ProbeSpec(name="x", command="x"),
        exit_code=1,
        stdout="",
        stderr="\n   first line of stderr   \nsecond line\n",
    )
    msg = result.short_message()
    assert msg.startswith("first line of stderr")

    long_result = ProbeResult(
        spec=ProbeSpec(name="x", command="x"),
        exit_code=1,
        stderr="x" * 1000,
    )
    assert len(long_result.short_message(limit=50)) == 50
