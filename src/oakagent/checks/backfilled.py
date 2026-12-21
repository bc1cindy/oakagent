"""The checks an ACK rests on, run by the tick on the reviews that lack them. A review made
before a check existed, or whose blind judge could not run, holds its head's ACK on nobody: no push
is owed and no tick reviews the head again. A few of them get their checks at each tick, so each
such wait ends or becomes one somebody acts on."""

from collections.abc import Mapping, Sequence
from typing import Any

from oakagent.checks.service import Phase, Service, at
from oakagent.review import backfill
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

# Each check may run a model, so a tick takes few of them and leaves its time to the reviews.
PER_TICK = 2


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Runs the missing checks on at most `PER_TICK` reviewed heads of the queue."""
    heads = {snapshot.key: snapshot.head for snapshot in map(Snapshot.from_pr, queue)}
    done = backfill.backfill(pipeline.ctx, heads, PER_TICK)
    return [(key, {"head": heads[key]}) for key in done]


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"missing checks recorded: {at(key, entry)}"


SERVICE = Service(
    "missing checks", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line
)
