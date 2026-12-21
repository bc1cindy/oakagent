from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench, Forge
from checks import test_acks as acked
from checks import test_entry_proofs as entered
from oakagent.basis import disk
from oakagent.checks import acks, replay
from oakagent.config import Mode, Running
from oakagent.review import defer, entry, guard, recheck, salvage
from oakagent.review.run import Run

BLOCKING = {"id": "f1", "outcome": defer.BLOCKING, "proof": "no ground"}
NOTED = {"id": "f2", "outcome": defer.NOTED, "proof": "dead", "live_when": "a caller"}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    acked.patches(monkeypatch, ["p1"])
    return checking.bench(tmp_path, monkeypatch, acked.SETTINGS, acked.Agent(), github=Forge())


def held(world: Bench, *reasons: str) -> Run:
    """A reviewed head whose ACK the last tick found waiting for `reasons`."""
    snapshot, run, _ = acked.review(world)
    wait = {"head": snapshot.head, "at": acked.NEW, "reasons": list(reasons)}
    disk.write(world.ctx.store.root / f"{acks.WAITS}.json", {snapshot.key: wait})
    return run


def files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_dismissed_finding_decided_dry_is_replayed_as_live_would_leave_it(
    world: Bench,
) -> None:
    run = held(world, recheck.DISMISSED)
    acked.deferred(run, BLOCKING, NOTED, mode="dry")
    before, state = files(run.root), files(world.ctx.store.root)
    [found] = replay.replay(world.ctx, 10, models=False)
    assert found["old"] == [recheck.DISMISSED]
    assert found["new"] == {acks.FOUND: "author"} and not found["ack"]
    assert [o["outcome"] for o in found["defer"]] == [defer.BLOCKING, defer.NOTED]
    assert files(run.root) == before and files(world.ctx.store.root) == state
    assert not world.github.sent
    assert replay.text(found).splitlines() == [
        f"acme/widget#5 {acked.HEAD[:7]}: still waits",
        f"  was: {recheck.DISMISSED}",
        f"  now: {acks.FOUND} (author)",
    ]


def test_an_ack_goes_once_only_reasons_that_pass_by_themselves_are_left(world: Bench) -> None:
    run = held(world, recheck.DISMISSED, acks.UNQUIET)
    acked.deferred(run, NOTED, mode="dry")
    [found] = replay.replay(world.ctx, 10, models=False)
    assert found["new"] == {acks.UNQUIET: "time"} and found["ack"]
    assert defer.held(run.root) == [recheck.DISMISSED]


def test_a_head_the_guard_alone_held_gets_its_ack(world: Bench) -> None:
    run = held(world, guard.ENTRY, guard.HIDDEN)
    disk.write(run.root / guard.RECORD, {"entry_points": ["build.rs"]})
    (run.root / "diff.patch").write_text("")
    [found] = replay.replay(world.ctx, 10, models=False)
    assert found["new"] == {} and found["ack"]
    assert guard.load(run.root).fired() == [guard.ENTRY]


def test_an_effect_recorded_dry_holds_the_ack_once_live_and_nothing_is_posted(
    world: Bench,
) -> None:
    world.rebuild(acked.SETTINGS | entered.CONTAINED)
    run = held(world, acks.UNQUIET)
    guard.record(run.root, guard.Guard(entry_points=("build.rs",)))
    disk.write(run.root / entry.RECORD, {"decision": "held"})
    (run.root / "diff.patch").write_text("")
    [found] = replay.replay(world.ctx, 10, models=False)
    assert found["new"] == {acks.UNQUIET: "time", guard.ENTRY_EFFECT: "operator"}
    assert not found["ack"]


def test_the_stages_run_live_on_a_copy_of_the_run_and_post_nothing(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = held(world, recheck.DISMISSED)
    acked.deferred(run, BLOCKING, mode="dry")
    seen: list[tuple[Path, Running, Mode]] = []

    def decided(ctx: Any, copy: Run, final: Any, offered: Any) -> None:
        seen.append((copy.root, ctx.config.ackloop.run, ctx.mode))
        disk.write(copy.root / defer.RECORD, {"run": "live", "outcomes": [BLOCKING]})

    monkeypatch.setattr(salvage, "run", lambda ctx, run, current, **_: current)
    monkeypatch.setattr(defer, "run", decided)
    [found] = replay.replay(world.ctx, 10)
    [(copy, mode, dry)] = seen
    assert copy != run.root and not copy.exists()
    assert (mode, dry) == (Running.LIVE, Mode.DRY)
    assert found["new"] == {acks.FOUND: "author"}
    assert disk.read(run.root / defer.RECORD)["run"] == "dry"


def test_a_head_whose_run_is_gone_is_not_replayed(world: Bench) -> None:
    run = held(world, recheck.DISMISSED)
    disk.remove_tree(run.root)
    [found] = replay.replay(world.ctx, 10, models=False)
    assert found["error"] == "no run folder" and "new" not in found
    assert replay.replay(world.ctx, 0) == []
