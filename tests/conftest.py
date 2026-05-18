import pytest


@pytest.fixture(autouse=True)
def _no_live_docker_daemon_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests hermetic: they must not depend on Docker Desktop or delays."""
    noop = lambda: None
    monkeypatch.setattr(
        "payhorizon.core.lifecycle.runtime_lifecycle.ensure_docker_ready",
        noop,
    )
    monkeypatch.setattr(
        "payhorizon.core.runner.environment_runner.ensure_docker_ready",
        noop,
    )
