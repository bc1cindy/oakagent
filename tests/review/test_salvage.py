from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors
from oakagent.checks import acks
from oakagent.review import crosscheck, guard, reconcile, salvage
from stages import World, confirm, finding


@pytest.fixture(autouse=True)
def absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)


def world(tmp_path: Path, run: str = "live") -> World:
    return World(tmp_path, {"ackloop": {"run": run}, "review": {"rewrite_wording": False}})


def verifying(world: World, *answers: Any) -> list[str]:
    """Scripts the verifier's answer on each call, the last one repeated, and returns the stage
    folders it was called in."""
    called: list[str] = []

    def verify(work: Path, prompt: str) -> Any:
        called.append(work.parent.name)
        answer = answers[min(len(called), len(answers)) - 1]
        return {"verdicts": [answer(c) for c in disk.read(work / "candidates.json")]}

    world.agent.script["review-verify"] = verify
    return called


def doubt(reason: str) -> Any:
    return lambda c: {"id": c["id"], "verdict": "inconclusive", "reason": reason}


def review(world: World, *items: dict[str, Any]) -> dict[str, Any]:
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(*items))
    disk.write(world.run.root / "final.json", final)
    guard.record(world.run.root, guard.Guard())
    return final


def test_a_defect_left_unworded_is_posted_in_the_fixed_form(tmp_path: Path) -> None:
    here = world(tmp_path)
    verifying(here, lambda c: confirm(c, False))
    final = review(here, finding(title="Wrong result"))
    [posted] = final["post"]
    assert posted["body"] == (
        "Confirmed at line 1 of `a.rs`, where it reads `new`; "
        "its first wording said more than the code shows."
    )
    assert (posted["title"], final["suppressed"]) == ("Wrong result", [])
    assert acks.doubts(here.run.root) == [acks.FOUND]


def test_a_dry_step_records_what_it_would_post_and_changes_nothing(tmp_path: Path) -> None:
    here = world(tmp_path, "dry")
    verifying(here, lambda c: confirm(c, False))
    final = review(here, finding())
    assert final["post"] == [] and final["suppressed"][0]["wording"]
    record = disk.read(here.run.root / salvage.RECORD)
    assert record["run"] == "dry" and list(record["posted"].values()) == ["worded"]
    assert acks.doubts(here.run.root) == [acks.UNWORDED]


def test_with_the_step_off_nothing_is_recorded(tmp_path: Path) -> None:
    here = world(tmp_path, "off")
    verifying(here, lambda c: confirm(c, False))
    assert review(here, finding())["post"] == []
    assert not (here.run.root / salvage.RECORD).exists()


def test_an_inconclusive_verification_is_tried_again_then_asked_with_both_reasons(
    tmp_path: Path,
) -> None:
    here = world(tmp_path)
    called = verifying(here, doubt("no test reaches it"), doubt("still unreached"))
    [posted] = review(here, finding())["post"]
    assert posted["body"] == (
        "Is this right? bad result\n"
        "Two verifications could not settle it: no test reaches it; then: still unreached"
    )
    assert called == ["verify", "verify-again"]
    assert not salvage.unsettled(here.run.root)
    assert acks.doubts(here.run.root) == [acks.FOUND]


def test_a_verification_conclusive_the_second_time_posts_the_finding_as_written(
    tmp_path: Path,
) -> None:
    here = world(tmp_path)
    verifying(here, doubt("no test reaches it"), confirm)
    [posted] = review(here, finding())["post"]
    assert posted["body"] == "bad result"
    assert disk.read(here.run.root / salvage.RECORD)["posted"] == {posted["id"]: "verified"}


def test_a_failed_second_verification_keeps_the_finding_held(tmp_path: Path) -> None:
    here = world(tmp_path)
    first = doubt("no test reaches it")

    def verify(work: Path, prompt: str) -> Any:
        if work.parent.name != "verify":
            raise errors.ProviderError("rate limited")
        return {"verdicts": [first(c) for c in disk.read(work / "candidates.json")]}

    here.agent.script["review-verify"] = verify
    assert review(here, finding())["post"] == []
    assert acks.doubts(here.run.root) == [acks.INCONCLUSIVE]


def test_an_unplaced_finding_is_verified_and_posted_in_the_review_body(tmp_path: Path) -> None:
    here = world(tmp_path)
    (here.run.root / "head/a.rs").write_text("new\n" + "\n" * 8 + "other words here\n")
    verifying(here, confirm)
    [posted] = review(here, finding(quote="other words here"))["post"]
    assert (posted["scope"], posted["body"]) == (
        "pr",
        "In `a.rs`, at `other words here`: bad result",
    )
    assert "line" not in posted and acks.doubts(here.run.root) == [acks.FOUND]
