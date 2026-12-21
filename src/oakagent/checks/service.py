"""What a tick runs beside the review: each service declares its row here, in its own module."""

import dataclasses
import enum
from collections.abc import Callable, Iterable, Mapping
from typing import Any


class Phase(enum.Enum):
    """When in a tick a service runs."""

    # Before the reviews, on the heads already reviewed.
    BEFORE = "before"
    # Before the reviews and again while they run, since a person waits on the reply.
    TALK = "talk"
    # After the reviews, on their heads too.
    AFTER = "after"


@dataclasses.dataclass(frozen=True)
class Service:
    """One row of a tick.

    `label` names the service in the log when it is skipped or crashes. `run` takes the pipeline
    and the queue, and returns the entries it made by key. `line` is the log's line for one entry.

    A module declares `run` as a call of its function by name, so the function replaced in a test
    is the one the tick runs.
    """

    label: str
    phase: Phase
    run: Callable[[Any, Any], Iterable[tuple[str, Any]]]
    line: Callable[[str, Any], str]


def at(key: str, entry: Mapping[str, Any]) -> str:
    """Returns the entry's place for a log line: its key and its head, shortened."""
    return f"{key} {entry['head'][:7]}"
