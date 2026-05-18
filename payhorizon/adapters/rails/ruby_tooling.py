"""Ruby-specific command normalization for the Rails adapter.

Background: on Windows hosts, `bundle` is installed as a Ruby script with
no shebang interpretation, so invoking it directly fails. Prefixing
`ruby -S` makes Ruby look up `bundle` on PATH and run it. On Linux/macOS
`bundle` is a real executable and the prefix is unnecessary.

This module lives under ``adapters/rails/`` next to ``RailsAdapter`` in ``adapter.py``.
"""

from __future__ import annotations


def needs_ruby_S_prefix(target_os: str) -> bool:
    """True when the target environment runs Windows-style Ruby tooling."""
    return target_os.lower().startswith("win")


def normalize_bundle_command(command: str, target_os: str) -> str:
    """Prefix `ruby -S` to a `bundle ...` command on Windows targets only.

    Returns the original command unchanged on non-Windows targets, or
    when the command does not start with `bundle `.
    """
    stripped = command.strip()
    if not stripped.startswith("bundle "):
        return command
    if not needs_ruby_S_prefix(target_os):
        return command
    return f"ruby -S {stripped}"
