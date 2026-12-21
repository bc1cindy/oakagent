"""Answers to people who call the bot in issues and Discussions, every fact quoted from a source."""

from collections.abc import Mapping

from oakagent.config import ChatMode


def mode(question: str, modes: Mapping[str, ChatMode]) -> tuple[str | None, str]:
    """Splits a leading `/<key>` from the question and returns the mode it names with the rest. A
    word that names no mode stays in the question."""
    first, *rest = question.split(maxsplit=1) or [""]
    key = first.removeprefix("/") if first.startswith("/") else None
    if key in modes:
        return key, "".join(rest)
    return None, question
