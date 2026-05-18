from pathlib import Path
from typing import List

from payhorizon.core.runner.environment_runner import EnvironmentRunner

from ..command_adapter import CommandAdapter
from .ruby_tooling import normalize_bundle_command


# Rails / Bundler / Postgres infrastructure failures that are NOT logical
# test failures. Contributed automatically by RailsAdapter to every Rails
# profile so users don't have to duplicate them in every YAML. Profile-level
# ``classification.inconclusive_patterns`` extends this list (set union;
# matched case-insensitively against combined stdout+stderr).
RAILS_BUILT_IN_INCONCLUSIVE_PATTERNS: List[str] = [
    # Bundler / Ruby version skew (the dominant cause of false-FAIL on
    # historical commits whose Gemfile pins a Ruby older than the container).
    "Bundler::RubyVersionMismatch",
    "Your Ruby version is",
    "Bundler::GemNotFound",
    "Bundler::GitError",
    "is not yet checked out. Run `bundle install`",
    "in locally installed gems",
    "could not find gem",
    "bundle install required",
    "bundle: command not found",
    "bundler: failed to load command",
    # Service availability.
    "ActiveRecord::ConnectionNotEstablished",
    "PG::ConnectionBad",
    "Could not connect to Redis",
    # Subprocess timeout sentinel from our runners.
    "command timed out",
    "[timed out]",
    # Schema drift inside historical commit.
    "PG::UndefinedTable",
    "PG::UndefinedColumn",
    "Migrations are pending",
    # Docker / orchestrator failures.
    "No such container",
    "Cannot connect to the Docker daemon",
]


class RailsAdapter(CommandAdapter):
    def __init__(self, runner: EnvironmentRunner):
        super().__init__(runner)

    def name(self) -> str:
        return "rails"

    def detect(self, repo_path: Path) -> bool:
        return (repo_path / "Gemfile").exists() and (repo_path / "config" / "application.rb").exists()

    def normalize_command(self, command: str) -> str:
        return normalize_bundle_command(command, self.runner.target_os)

    def builtin_inconclusive_patterns(self) -> List[str]:
        """Rails-specific built-ins layered under the profile's own list."""
        return list(RAILS_BUILT_IN_INCONCLUSIVE_PATTERNS)
