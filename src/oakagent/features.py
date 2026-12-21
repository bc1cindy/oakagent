"""The optional features. Each is imported by name only once enabled, so no other core module
imports it."""

import importlib
from types import ModuleType

from oakagent.basis import errors

# Each feature's entry module.
FEATURES = {
    "chat": "oakagent.chat.run",
    "research": "oakagent.research.commands",
}
# Each feature's package, by the name the install is told is missing.
PACKAGES = {".".join(module.split(".")[:2]): module.split(".")[1] for module in FEATURES.values()}


def load(name: str) -> ModuleType:
    """Imports the feature's entry module. Raises `ConfigError` when the install lacks the feature's
    package; any other missing module propagates."""
    try:
        return importlib.import_module(FEATURES[name])
    except ModuleNotFoundError as error:
        missing = PACKAGES.get(".".join((error.name or "").split(".")[:2]))
        if missing is None:
            raise
        raise errors.ConfigError(
            f"{missing} is missing from this oakagent-bot install: reinstall oakagent-bot"
        ) from None
