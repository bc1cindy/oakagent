"""Runs in the VM the entry points of a head reviewed before `ackloop.run` was live.

A review runs the changed entry points in the VM once its agents are done, and an effect out of
policy holds the ACK. A head reviewed without that step, and pushed to by no one since, would be
acked with its effects unseen. This step captures the head in a run of its own and runs that step
alone, and records what it found in the guard of the review the ACK rests on."""

import dataclasses
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import ledger, stages
from oakagent.basis import disk
from oakagent.checks import sweep
from oakagent.checks.service import Phase, Service, at
from oakagent.config import Mode, Running
from oakagent.review import context, entry, guard, pack
from oakagent.review import run as runs
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

# Each head builds in the VM, so a tick settles only a few and leaves the rest to the next.
PER_TICK = 3


def owed(root: Path) -> bool:
    """Returns whether the review in `root` found changed entry points that no run settled."""
    held = guard.load(root)
    return guard.ENTRY in held.fired() and guard.ENTRY not in held.moved


def run(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Runs the entry points of each reviewed head in the queue that no run settled."""
    ctx = pipeline.ctx
    live = ctx.config.ackloop.run is Running.LIVE and ctx.mode is not Mode.DRY
    if not live:
        return []
    done: list[tuple[str, dict[str, Any]]] = []
    # Each try makes a run folder, a capture and a run in the VM: a head whose probe fails
    # waits longer each time, goes after the others and counts toward the tick's limit.
    failures = sweep.Failures(ctx.store, "entry-proofs", ctx.config.tick.interval_secs)
    tried = 0
    with ctx.store.lock("checks/entry-proofs", timeout=10):
        for pr in failures.last(queue, lambda pr: Snapshot.from_pr(pr).key):
            if tried == PER_TICK:
                break
            snapshot = Snapshot.from_pr(pr)
            root = ledger.reviewed_run(ctx.ledger.entry(snapshot.key), snapshot.head)
            if root is None or not owed(root) or failures.waiting(snapshot.key, snapshot.head):
                continue
            # The stages of a run folder are not held to the day's tokens, so the try is.
            if not stages.affordable(ctx.store, ctx.config):
                break
            tried += 1
            with failures.attempt("entry points not run", snapshot.key, snapshot.head):
                becomes = probed(pipeline, snapshot, root)
                done.append((snapshot.key, {"head": snapshot.head, "becomes": becomes}))
    return done


def probed(pipeline: Pipeline, snapshot: Snapshot, root: Path) -> str:
    """Runs the head's entry points in a run of its own, records the reason the rule becomes in
    the guard of the review in `root`, and returns it, empty when released."""
    ctx = context.over(pipeline.ctx, root)
    started = runs.start(ctx, snapshot, pipeline.recipe)
    captured = pack.capture(ctx, started, snapshot)
    held = guard.load(root)
    becomes = entry.review(ctx, started, captured.patch, held)
    guard.record(root, dataclasses.replace(held, moved={**held.moved, guard.ENTRY: becomes}))
    disk.write(
        root / entry.RECORD, disk.read(started.root / entry.RECORD) | {"run": started.root.name}
    )
    return becomes


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"entry points run: {at(key, entry)} ({entry['becomes'] or 'released'})"


# A head reviewed before its entry points ran in the VM runs them at the next tick.
SERVICE = Service("entry proofs", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line)
