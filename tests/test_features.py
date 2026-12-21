import sys

import pytest

from oakagent import features, research
from oakagent.basis import errors


def test_a_feature_loads_its_entry_module() -> None:
    assert features.load("research").__name__ == "oakagent.research.commands"


def test_research_without_chat_names_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    features.load("research")
    for name in ("commands", "chat_eval"):
        monkeypatch.delitem(sys.modules, f"oakagent.research.{name}")
        monkeypatch.delattr(research, name)
    monkeypatch.setitem(sys.modules, "oakagent.chat", None)
    missing = r"^chat is missing from this oakagent-bot install: reinstall oakagent-bot$"
    with pytest.raises(errors.ConfigError, match=missing):
        features.load("research")


def test_another_missing_module_is_not_taken_for_a_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(features.FEATURES, "chat", "oakagent.nowhere")
    with pytest.raises(ModuleNotFoundError):
        features.load("chat")
