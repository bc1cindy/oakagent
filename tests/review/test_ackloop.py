import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest

import stages
import world
from oakagent import config, ledger
from oakagent.basis import disk, errors
from oakagent.checks import acks
from oakagent.config import Mode
from oakagent.review import entry, guard, proofs
from oakagent.runtimes import accepted, tick

CONTAINED = {
    "sandbox": {"capsem_image": "oak"},
    "egress": {"stages": {"commands": ["index.crates.io"]}},
}
BUILD = 'fn main() {\n    println!("cargo:rerun-if-changed=build.rs");\n}\n'
NOISE = b"".join(hashlib.sha256(bytes([i])).digest() for i in range(8))
VECTOR = f'{{"key": "{base64.b64encode(NOISE).decode()}"}}\n'


def built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, **settings: Any):
    w = world.build(
        tmp_path,
        monkeypatch,
        {**settings, "ackloop": {"run": run}},
        changes=({"a.rs": "new\n", "build.rs": BUILD},),
    )
    w.agent.script[entry.STAGE] = lambda work, prompt: {"effects": []}
    return w


def clean(work: Path, prompt: str) -> Any:
    """A sample that finds nothing."""
    sha = disk.read(work / "meta.json")["commit_sha"]
    return {"commit_sha": sha, "post": [], "suppressed": []}


def doubts(w: world.World) -> list[str]:
    """What the review of the head holds the ACK for."""
    entry_ = w.ctx.ledger.entry(w.snapshot.key)
    return acks.held(w.ctx, entry_, w.latest(), entry_["head_sha"])


def test_off_runs_no_new_stage_and_records_no_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = built(tmp_path, monkeypatch, "off", **CONTAINED)
    w.pipeline.review("acme/widget", 1)
    assert entry.STAGE not in w.agent.stages()
    assert guard.load(w.latest()).fired() == [guard.ENTRY]
    assert not (w.latest() / entry.RECORD).exists()
    assert not (w.latest() / proofs.RECORD).exists()


def test_dry_records_the_entry_decision_and_changes_no_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = built(tmp_path, monkeypatch, "dry", **CONTAINED)
    w.pipeline.review("acme/widget", 1)
    assert disk.read(w.latest() / entry.RECORD)["decision"] == "released"
    held = guard.load(w.latest())
    assert held.fired() == [guard.ENTRY] and not held.runs and not held.contained
    assert held.holds() == [] and not held.moved


def test_live_releases_an_entry_point_the_vm_ran_with_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = built(tmp_path, monkeypatch, "live", **CONTAINED)
    w.pipeline.review("acme/widget", 1)
    held = guard.load(w.latest())
    assert held.entry_points == ("build.rs",) and held.contained and held.runs
    assert held.holds() == [] and held.line() == ""
    [sent] = w.github.sent
    assert guard.UNRUN not in sent["body"]


def test_live_an_effect_out_of_policy_is_not_posted_and_holds_the_ack_for_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = built(tmp_path, monkeypatch, "live", **CONTAINED)
    cited = {
        "path": "build.rs",
        "line": 2,
        "quote": "println!",
        "kind": "env",
        "target": "GITHUB_TOKEN",
        "detail": "reads the token",
    }
    w.agent.script[entry.STAGE] = lambda work, prompt: {"effects": [cited]}
    w.agent.script["review-commit"] = clean
    w.pipeline.review("acme/widget", 1)
    assert w.final()["post"] == [] and not w.github.sent
    assert doubts(w) == [guard.ENTRY_EFFECT]
    assert acks.party(guard.ENTRY_EFFECT) is acks.Party.OPERATOR
    assert guard.ENTRY_EFFECT in acks.held_text([guard.ENTRY_EFFECT])
    accepted.accept_entry(w.ctx.ledger, "acme/widget#1")
    assert doubts(w) == []


def test_live_a_dependency_moved_to_an_unproven_source_holds_the_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lock(source: str) -> dict[str, str]:
        package = f'name = "serde"\nversion = "1.0.1"\nsource = "{source}"\n'
        return {"Cargo.lock": f"version = 4\n\n[[package]]\n{package}"}

    monkeypatch.setattr(proofs, "checked", lambda *_: "comes from another repository")
    w = world.build(
        tmp_path,
        monkeypatch,
        {"ackloop": {"run": "live"}},
        changes=(lock("git+https://github.com/mallory/serde#abc"),),
        base=lock("registry+https://github.com/rust-lang/crates.io-index"),
    )
    w.agent.script["review-commit"] = clean
    w.pipeline.review("acme/widget", 1)
    assert w.final()["post"] == [] and doubts(w) == [guard.SOURCE_UNPROVEN]
    assert acks.party(guard.SOURCE_UNPROVEN) is acks.Party.OPERATOR
    assert accepted.accept_entry(w.ctx.ledger, "acme/widget#1")["accepted"] == ["Cargo.lock"]
    assert doubts(w) == []
    with pytest.raises(errors.Error):
        accepted.accept_entry(w.ctx.ledger, "acme/widget#1")


def test_a_wait_recorded_when_the_vm_was_a_microvm_still_never_releases() -> None:
    """The only VM is Capsem now. A wait recorded before keeps its old wording."""
    assert "microVM" not in guard.ENTRY_UNCONTAINED
    old = "the pull request changes an entry point and no microVM runs its code"
    assert old in guard.REASONS
    assert acks.party(old) is acks.Party.NEVER


@pytest.mark.parametrize(("run", "stops"), [("dry", True), ("live", False)])
def test_an_inert_blob_stops_the_run_only_until_the_loop_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, stops: bool
) -> None:
    w = world.build(
        tmp_path,
        monkeypatch,
        {"ackloop": {"run": run}},
        changes=({"a.rs": "new\n", "data.json": VECTOR},),
    )
    w.pipeline.review("acme/widget", 1)
    held = guard.load(w.latest())
    assert [h.kind for h in held.hidden] == ["blob"]
    assert (guard.HIDDEN in held.stopping()) is stops
    assert len(disk.read(w.latest() / proofs.RECORD)["inert"]) == 1


def by(w: world.World, login: str, unsigned: set[str] = frozenset()) -> None:
    """The pull request's commits as GitHub lists them, each authored and committed by `login`."""
    w.github.commits = [
        {
            "sha": c["sha"],
            "author": {"login": login},
            "committer": {"login": login},
            "commit": {
                "message": c["sha"],
                "author": {"name": login, "email": f"{login}@example.org", "date": "2026-11-01"},
                "committer": {"name": "Laptop", "email": "l@example.org", "date": c["sha"]},
                "verification": {"verified": c["sha"] not in unsigned},
            },
        }
        for c in w.github.commits
    ]


def test_live_accepts_a_new_committer_whose_signature_vouches_for_the_author(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch, {"ackloop": {"run": "live"}})
    by(w, "carol")
    w.pipeline.review("acme/widget", 1)
    head = world.push(w, ({"a.rs": "newer\n"},)).head
    by(w, "carol")
    w.github.commits[-1]["commit"]["committer"]["name"] = "Other Laptop"
    w.pipeline.review("acme/widget", 1)
    held = guard.load(w.latest())
    assert held.holds() == [] and held.runs
    assert disk.read(w.latest() / proofs.RECORD)["identity"]["vouched"]
    assert head in w.ctx.ledger.entry(w.snapshot.key)["identities"]["commits"]


def test_live_leaves_an_unvouched_change_to_this_review_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch, {"ackloop": {"run": "live"}})
    by(w, "carol")
    w.pipeline.review("acme/widget", 1)
    head = world.push(w, ({"a.rs": "newer\n"},)).head
    by(w, "carol", unsigned={head})
    w.pipeline.review("acme/widget", 1)
    held = guard.load(w.latest())
    assert held.identity and held.holds() == [] and held.runs and held.unadoptable()
    assert head not in w.ctx.ledger.entry(w.snapshot.key)["identities"]["commits"]
    previous = w.pipeline.recipe
    w.rebuild(
        config=config.parse(
            {**stages.MINIMAL, "ackloop": {"run": "live"}, "review": {"samples": 3}}
        )
    )
    assert tick.adopt(w.pipeline, previous) == 0
    entry_ = w.ctx.ledger.entry(w.snapshot.key)
    assert entry_["recipe"] == previous and not ledger.earlier_recipe(entry_)


def test_dry_keeps_the_identity_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    w = world.build(tmp_path, monkeypatch, {"ackloop": {"run": "dry"}}, mode=Mode.LIVE)
    by(w, "carol")
    w.pipeline.review("acme/widget", 1)
    head = world.push(w, ({"a.rs": "newer\n"},)).head
    by(w, "carol", unsigned={head})
    w.pipeline.review("acme/widget", 1)
    assert guard.load(w.latest()).stopping() == [guard.IDENTITY]
    assert disk.read(w.latest() / proofs.RECORD)["identity"]["vouched"] is False
