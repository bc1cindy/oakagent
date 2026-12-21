"""A second review for a head whose ACK waits on a reason no step of a tick clears.

A finished review can hold its head's ACK for a reason that only another review of the head ends:
it was made under an earlier recipe, before a check existed, or a stage of it failed. No tick
reviews a finished head again, so such a head waited until its author pushed. Each tick sets the
review of one such head aside, and the next review of it is the last: `acks.RETRIES` records the
head, and a reason that stands after it waits on the operator."""

from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import ledger
from oakagent.basis import clock
from oakagent.checks import acks
from oakagent.checks.service import Phase, Service, at
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

# A review takes most of a tick, so one head a tick leaves room for the new heads.
PER_TICK = 1


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Sets aside the finished review of at most `PER_TICK` queued heads whose recorded wait has
    a reason in `acks.RETRY`, once a head."""
    ctx = pipeline.ctx
    waits = ctx.store.document(acks.WAITS).read({})
    done: list[tuple[str, dict[str, Any]]] = []
    for pr in queue:
        if len(done) == PER_TICK:
            break
        snapshot = Snapshot.from_pr(pr)
        wait = waits.get(snapshot.key) or {}
        reasons = sorted(acks.RETRY.intersection(wait.get("reasons") or ()))
        entry = ctx.ledger.entry(snapshot.key)
        due = wait.get("head") == snapshot.head and reasons
        if not due or not ledger.done(entry, snapshot.head, pipeline.recipe, ctx.mode):
            continue
        if acks.retried(ctx.store, snapshot):
            continue
        # The record goes first: a tick that stops after it leaves a head never reviewed twice.
        with ctx.store.document(acks.RETRIES).mutate({}) as retries:
            retries[snapshot.key] = {snapshot.head: {"reasons": reasons, "at": clock.now()}}
        if ctx.ledger.again(snapshot, entry.get("identities") or {}):
            done.append((snapshot.key, {"head": snapshot.head, "reasons": reasons}))
    return done


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"review set aside for a second one: {at(key, entry)} ({'; '.join(entry['reasons'])})"


SERVICE = Service(
    "second reviews", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line
)
