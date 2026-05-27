"""Command-line package (``payhorizon``).

The console script entrypoint is ``main`` (:mod:`payhorizon.cli.main`).
Public callables exported from this namespace are exercised by integration
tests (e.g. :func:`scan`) and backward-compatible unit helpers.
"""

from __future__ import annotations

from payhorizon.cli import helpers as helpers
from payhorizon.cli.commands.batch import batch_clone, batch_scan
from payhorizon.cli.commands.clone import clone
from payhorizon.cli.commands.dataset_cmd import (
    dataset_merge_cli,
    dataset_summarize_cli,
    dataset_validate_cli,
)
from payhorizon.cli.commands.doctor import doctor
from payhorizon.cli.commands.lifecycle import down, up
from payhorizon.cli.commands.scan import scan
from payhorizon.cli.helpers import (
    build_evaluation_cache as _build_evaluation_cache,
    build_git_runner as _build_git_runner,
    build_runner as _build_runner,
    restore_repository_head as _restore_repository_head,
)
from payhorizon.cli.main import main

__all__ = [
    "batch_clone",
    "batch_scan",
    "clone",
    "dataset_merge_cli",
    "dataset_summarize_cli",
    "dataset_validate_cli",
    "doctor",
    "down",
    "helpers",
    "main",
    "scan",
    "up",
    "_build_evaluation_cache",
    "_build_git_runner",
    "_build_runner",
    "_restore_repository_head",
]
