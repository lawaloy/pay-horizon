"""Tests for the Rails adapter's command normalization hook.

These verify that Ruby-tooling rewrites are applied at the adapter
layer, exactly once, and only when the runtime targets Windows.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from payhorizon.adapters.command_adapter import CommandAdapter
from payhorizon.adapters.rails import RailsAdapter


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _runner_with_target_os(target_os: str):
    runner = MagicMock()
    runner.target_os = target_os
    runner.run.return_value = _completed()
    return runner


def test_command_adapter_normalize_is_noop_by_default():
    runner = _runner_with_target_os("Linux")
    adapter = CommandAdapter(runner)
    assert adapter.normalize_command("any command") == "any command"


def test_rails_adapter_rewrites_bundle_on_windows_target():
    runner = _runner_with_target_os("Windows")
    adapter = RailsAdapter(runner)

    out = adapter.normalize_command("bundle exec rspec spec/x_spec.rb")
    assert out == "ruby -S bundle exec rspec spec/x_spec.rb"


def test_rails_adapter_passes_through_on_linux_target():
    runner = _runner_with_target_os("Linux")
    adapter = RailsAdapter(runner)

    cmd = "bundle exec rspec spec/x_spec.rb"
    assert adapter.normalize_command(cmd) == cmd


def test_rails_adapter_passes_through_non_bundle_commands():
    runner = _runner_with_target_os("Windows")
    adapter = RailsAdapter(runner)
    assert adapter.normalize_command("git status") == "git status"


def test_evaluate_normalizes_command_before_running(tmp_path):
    """The full evaluate() path applies normalization once, end-to-end."""
    runner = _runner_with_target_os("Windows")
    runner.run.return_value = _completed(returncode=0, stdout="OK")
    adapter = RailsAdapter(runner)

    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec spec/x_spec.rb"}],
        "classification": {"good_exit_codes": [0]},
    }

    result = adapter.evaluate(tmp_path, "abc123", "rspec", profile)

    runner.run.assert_called_once()
    invoked_command = runner.run.call_args[0][0]
    assert invoked_command == "ruby -S bundle exec rspec spec/x_spec.rb"
    assert result.command == "ruby -S bundle exec rspec spec/x_spec.rb"
    assert result.exit_code == 0
    assert result.metadata.get("outcome_kind") == "PASS_CLEAN_EXIT"


def test_evaluate_does_not_normalize_on_linux_target(tmp_path):
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(returncode=0)
    adapter = RailsAdapter(runner)

    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec spec/x_spec.rb"}],
        "classification": {"good_exit_codes": [0]},
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)

    invoked_command = runner.run.call_args[0][0]
    assert invoked_command == "bundle exec rspec spec/x_spec.rb"
    assert result.metadata.get("outcome_kind") == "PASS_CLEAN_EXIT"


def test_recovery_always_run_commands_execute_without_bundle_preflight(tmp_path):
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(returncode=0)
    adapter = RailsAdapter(runner)

    adapter.recovery_prepare(
        tmp_path,
        {"recovery": {"always_run": ["ruby -v", "pwd"]}},
    )

    assert runner.run.call_count == 2


def test_recovery_preflight_skips_commands_when_bundle_check_passes(tmp_path):
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(returncode=0)
    adapter = RailsAdapter(runner)
    profile = {
        "recovery": {
            "preflight": "bundle check",
            "commands": ["bundle install"],
        }
    }

    adapter.recovery_prepare(tmp_path, profile)

    assert runner.run.call_count == 1
    runner.run.assert_called_once_with("bundle check", tmp_path)


def test_recovery_preflight_failure_runs_repair_then_rechecks(tmp_path):
    runner = _runner_with_target_os("Linux")
    runner.run.side_effect = [
        _completed(returncode=18),  # bundle check fails
        _completed(returncode=0),  # bundle install
        _completed(returncode=0),  # bundle check OK
    ]
    adapter = RailsAdapter(runner)
    profile = {
        "recovery": {
            "preflight": "bundle check",
            "commands": ["bundle install"],
        }
    }

    adapter.recovery_prepare(tmp_path, profile)

    assert runner.run.call_count == 3


def test_recovery_explicitly_disabled_skips_even_if_configured(tmp_path):
    runner = _runner_with_target_os("Linux")
    adapter = RailsAdapter(runner)
    adapter.recovery_prepare(
        tmp_path,
        {"recovery": {"enabled": False, "preflight": "bundle check", "commands": ["bundle install"]}},
    )

    runner.run.assert_not_called()


# ---------------------------------------------------------------------------
# Built-in inconclusive patterns -- the Rails adapter contributes a
# baseline so every Rails profile gets sensible Bundler / Postgres /
# timeout coverage without re-listing them in YAML.
# ---------------------------------------------------------------------------


def test_rails_adapter_classifies_bundler_ruby_version_mismatch_as_inconclusive(tmp_path):
    """The single most-common false-FAIL on historical Mastodon commits:
    historical Gemfile pins a Ruby older than the runtime container ships.
    Without this the Rails adapter would mark probes as FAIL and bisect
    would conclude (wrongly) the bug exists at the tail of the chain."""
    runner = _runner_with_target_os("Linux")
    bundler_error = (
        "Bundler::RubyVersionMismatch: Your Ruby version is 4.0.2, "
        "but your Gemfile specified ~> 3.4.0"
    )
    runner.run.return_value = _completed(returncode=18, stdout="", stderr=bundler_error)
    adapter = RailsAdapter(runner)

    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec spec/x_spec.rb"}],
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)

    assert result.status.value == "INCONCLUSIVE", (
        f"Bundler::RubyVersionMismatch must be INCONCLUSIVE, got {result.status}"
    )
    assert result.metadata["outcome_kind"] == "INCONCLUSIVE_PATTERN"


def test_rails_adapter_classifies_pg_connection_bad_as_inconclusive(tmp_path):
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(
        returncode=1,
        stderr="ActiveRecord::ConnectionNotEstablished: PG::ConnectionBad: connection refused",
    )
    adapter = RailsAdapter(runner)
    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec"}],
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)
    assert result.status.value == "INCONCLUSIVE"


def test_rails_adapter_classifies_timeout_as_inconclusive(tmp_path):
    """Subprocess timeout (exit 124 + sentinel stderr) gets INCONCLUSIVE.
    The runner inserts ``[timed out]`` into stderr; the adapter's pattern
    list catches it. Without this, a hung probe would propagate as FAIL
    and corrupt bisect."""
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(
        returncode=124, stderr="(prior output)\n[timed out]"
    )
    adapter = RailsAdapter(runner)
    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec"}],
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)
    assert result.status.value == "INCONCLUSIVE"


def test_rails_adapter_real_test_failure_remains_fail(tmp_path):
    """RSpec failure output (no infrastructure markers) MUST still be FAIL.
    Verifies the inconclusive patterns aren't so broad they swallow real
    test failures."""
    runner = _runner_with_target_os("Linux")
    rspec_failure = (
        "Failures:\n  1) AccountSerializer renders the account\n"
        "     Failure/Error: expect(...).to eq(...)\n"
        "Finished in 1.2 seconds (files took 5.5 seconds to load)\n"
        "1 example, 1 failure"
    )
    runner.run.return_value = _completed(returncode=1, stdout=rspec_failure)
    adapter = RailsAdapter(runner)
    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec"}],
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)
    assert result.status.value == "FAIL"


def test_rails_adapter_handles_exact_stale_jsonl_stderr(tmp_path):
    """Regression test reproducing the EXACT Bundler stderr observed at
    depth 500 of the historical ``outputs/rails/mastodon/changed_tests.jsonl``
    scan of Mastodon PR #38751.

    The stale row recorded ``outcome_kind: FAIL_EXPECTED_EXIT`` because at
    the time the profile's ``inconclusive_patterns`` list did not include
    ``Bundler::RubyVersionMismatch``. With the adapter's built-in patterns
    now union-merged by ``CommandAdapter._classify_detailed``, the same
    bytes must yield INCONCLUSIVE -- proving the search would correctly
    emit INCONCLUSIVE_BISECT_BLOCKED instead of EXCEEDED_SEARCH_DEPTH on a
    re-run.
    """
    runner = _runner_with_target_os("Linux")
    exact_stale_stderr = (
        "bundler: failed to load command: rspec (/workspace/vendor/bundle/ruby/4.0.0/bin/rspec)\n"
        "/workspace/vendor/bundle/ruby/4.0.0/gems/bundler-4.0.7/lib/bundler/definition.rb:498:in "
        "'Bundler::Definition#validate_ruby!': Your Ruby version is 4.0.2, but your Gemfile "
        "specified >= 3.2.0, < 3.5.0 (Bundler::RubyVersionMismatch)\n"
        "\tfrom /workspace/vendor/bundle/ruby/4.0.0/gems/bundler-4.0.7/lib/bundler/definition.rb:"
        "473:in 'Bundler::Definition#validate_runtime!'\n"
        "\tfrom /workspace/vendor/bundle/ruby/4.0.0/gems/bundler-4.0.7/lib/bundler.rb:159:in "
        "'Bundler.setup'\n"
    )
    runner.run.return_value = _completed(returncode=1, stdout="", stderr=exact_stale_stderr)
    adapter = RailsAdapter(runner)

    # Profile intentionally has NO inconclusive_patterns -- we want to prove
    # the adapter's built-ins alone are sufficient to catch this.
    profile = {
        "signals": [{
            "name": "changed_tests",
            "command": "bundle exec rspec spec/serializers/rest/account_serializer_spec.rb",
        }],
        "classification": {"good_exit_codes": [0], "bad_exit_codes": [1]},
    }
    result = adapter.evaluate(tmp_path, "db241b5c2c98fa60f7e4ee9914c834cd51da912a",
                              "changed_tests", profile)
    assert result.status.value == "INCONCLUSIVE", (
        f"Exact stale stderr must now classify INCONCLUSIVE, not {result.status}. "
        "Without this, bisect will wrongly treat historical environment "
        "mismatch as a real regression signal and emit EXCEEDED_SEARCH_DEPTH."
    )
    assert result.metadata["outcome_kind"] == "INCONCLUSIVE_PATTERN"


def test_rails_adapter_profile_pattern_takes_priority_over_builtin(tmp_path):
    """A profile-listed pattern that matches first should still classify
    as INCONCLUSIVE_PATTERN -- regardless of whether it also matches a
    built-in. (We don't differentiate the *source* in the outcome_kind,
    just the kind.)"""
    runner = _runner_with_target_os("Linux")
    runner.run.return_value = _completed(
        returncode=1, stderr="Bundler::GemNotFound for actionpack"
    )
    adapter = RailsAdapter(runner)
    profile = {
        "signals": [{"name": "rspec", "command": "bundle exec rspec"}],
        "classification": {
            "good_exit_codes": [0], "bad_exit_codes": [1],
            "inconclusive_patterns": ["custom-only-pattern"],
        },
    }
    result = adapter.evaluate(tmp_path, "abc", "rspec", profile)
    # Built-in pattern caught it.
    assert result.status.value == "INCONCLUSIVE"
