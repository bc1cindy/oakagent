from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench, Forge
from checks import test_acks as acked
from oakagent.basis import disk
from oakagent.checks import entry_proofs
from oakagent.review import entry, guard, pack

CONTAINED = {
    "sandbox": {"capsem_image": "oak"},
    "egress": {"stages": {"commands": ["index.crates.io"]}},
}
LIVE = {**acked.SETTINGS, **CONTAINED, "ackloop": {"run": "live"}}


class Captured:
    patch = "diff"


def held(world: Bench, settings: dict[str, Any] = LIVE) -> tuple[Path, dict[str, Any]]:
    world.rebuild(settings)
    _, run, pr = acked.review(world)
    guard.record(run.root, guard.Guard(entry_points=("build.rs",)))
    world.github.head = acked.HEAD
    return run.root, pr


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    acked.patches(monkeypatch, ["p1"])
    monkeypatch.setattr(pack, "capture", lambda ctx, run, snapshot: Captured())
    return checking.bench(tmp_path, monkeypatch, LIVE, acked.Agent(), github=Forge())


def probe(monkeypatch: pytest.MonkeyPatch, becomes: str) -> list[Path]:
    ran: list[Path] = []

    def review(ctx: Any, run: Any, patch: str, guarded: guard.Guard) -> Any:
        assert (patch, guarded.entry_points) == ("diff", ("build.rs",))
        ran.append(run.root)
        disk.write(run.root / entry.RECORD, {"decision": "released" if not becomes else "held"})
        return becomes

    monkeypatch.setattr(entry, "review", review)
    return ran


def test_a_head_reviewed_before_its_entry_points_ran_is_released_by_running_them(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pr = held(world)
    ran = probe(monkeypatch, "")
    assert guard.load(root).fired() == [guard.ENTRY]
    assert entry_proofs.run(world.pipeline, [pr]) == [
        ("acme/widget#5", {"head": acked.HEAD, "becomes": ""})
    ]
    [probed] = ran
    assert probed != root and probed.parent == root.parent
    assert guard.load(root).moved == {guard.ENTRY: ""}
    assert disk.read(root / entry.RECORD) == {"decision": "released", "run": probed.name}
    # Once run, the head is not run again.
    assert entry_proofs.run(world.pipeline, [pr]) == []


def test_an_effect_out_of_policy_holds_the_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, pr = held(world)
    probe(monkeypatch, guard.ENTRY_EFFECT)
    entry_proofs.run(world.pipeline, [pr])
    assert guard.load(root).holds() == [guard.ENTRY_EFFECT]


def test_nothing_runs_without_the_live_loop(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    root, pr = held(world, acked.SETTINGS | CONTAINED)
    ran = probe(monkeypatch, "")
    assert (entry_proofs.run(world.pipeline, [pr]), ran) == ([], [])
    assert guard.load(root).fired() == [guard.ENTRY]


def test_a_tick_runs_only_a_few_heads(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    _, pr = held(world)
    ran = probe(monkeypatch, "")
    monkeypatch.setattr(entry_proofs, "PER_TICK", 0)
    assert (entry_proofs.run(world.pipeline, [pr]), ran) == ([], [])
