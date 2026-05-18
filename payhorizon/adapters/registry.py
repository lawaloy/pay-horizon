from payhorizon.core.runner.environment_runner import EnvironmentRunner

from .command_adapter import CommandAdapter
from .rails import RailsAdapter


def get_adapter(adapter_type: str, runner: EnvironmentRunner):
    registry = {
        "command": CommandAdapter,
        "rails": RailsAdapter,
    }

    if adapter_type not in registry:
        raise ValueError(f"Unsupported adapter type: {adapter_type}")

    return registry[adapter_type](runner)
