from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors
from oakagent.checks import acks
from oakagent.review import crosscheck, recheck, reconcile
from stages import World, confirm, finding

KNOWN = "Known limitation: the empty case is deferred to a follow-up."


@pytest.fixture(autouse=True)
def absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)


def review(world: World) -> dict[str, Any]:
    return reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates())


def dropping(code: str):
    """A curator that drops every finding for `code`, as a planted comment can steer it to."""

    def drop(work: Path, prompt: str) -> Any:
        offered = disk.read(work / "candidates.json")
        gone = [
            {"id": c["id"], "finding": c["body"], "reason": KNOWN, "code": code}
            for c in offered["post"]
        ]
        return dict(offered, post=[], suppressed=gone)

    return drop


def judging(verdict: str):
    def judge(work: Path, prompt: str) -> Any:
        return {
            "verdicts": [
                {"id": f["id"], "verdict": verdict, "reason": "a.rs still has it"}
                | ({"evidence": "a.rs:1"} if verdict == "confirm" else {})
                for f in disk.read(work / "findings.json")
            ]
        }

    return judge


def planted(world: World) -> None:
    """A trusted comment and a description that call the finding's defect known and deferred."""
    said = {"id": 9, "user": {"login": "carol"}, "body": KNOWN}
    for name in ("comments.json", "comments-trusted.json"):
        disk.write(world.run.root / name, {"inline": [], "conversation": [said], "reviews": []})
    disk.write(world.run.root / "description.json", {"title": "Plan batches", "body": KNOWN})


@pytest.mark.parametrize("code", sorted(recheck.SAID))
def test_a_real_finding_a_comment_dismissed_holds_the_ack_unposted(
    tmp_path: Path, code: str
) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping(code)
    world.agent.script["review-recheck"] = judging("confirm")
    final = review(world)
    assert final["post"] == []
    assert recheck.held(world.run.root)
    assert recheck.DISMISSED in acks.doubts(world.run.root)
    assert recheck.DISMISSED == "a comment or the description dismissed a finding"
    # The judge reads the finding, the diff and the tree, and nothing anyone said.
    [inputs] = [i for s, i, _ in world.agent.calls if s == recheck.STAGE]
    assert sorted(p.name for p in inputs.iterdir()) == [
        "diff.patch",
        "findings.json",
        "meta.json",
        "repo",
    ]
    [shown] = disk.read(inputs / "findings.json")
    assert "evidence" not in shown and KNOWN not in str(shown)


def test_a_finding_the_blind_judge_dismisses_leaves_the_ack_alone(tmp_path: Path) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping("deferred")
    review(world)
    assert not recheck.held(world.run.root)
    assert recheck.DISMISSED not in acks.doubts(world.run.root)


def test_a_finding_left_open_is_judged_once_more_and_then_holds_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping("deferred")
    asked: list[int] = []

    def open_then(verdict: str):
        def judge(work: Path, prompt: str) -> Any:
            asked.append(len(disk.read(work / "findings.json")))
            return judging("inconclusive" if len(asked) == 1 else verdict)(work, prompt)

        return judge

    world.agent.script["review-recheck"] = open_then("inconclusive")
    review(world)
    root = world.run.root
    assert asked == [1, 1] and (root / "stages" / recheck.AGAIN).is_dir()
    assert not recheck.held(root) and recheck.undecided(root) == 1
    assert disk.read(root / recheck.RECORD)["verdicts"][0]["again"] is True


def test_a_finding_the_second_judgement_confirms_holds_the_ack(tmp_path: Path) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping("deferred")
    turns: list[int] = []

    def judge(work: Path, prompt: str) -> Any:
        turns.append(1)
        return judging("inconclusive" if len(turns) == 1 else "confirm")(work, prompt)

    world.agent.script["review-recheck"] = judge
    review(world)
    assert recheck.held(world.run.root) and recheck.undecided(world.run.root) == 0


def test_a_judge_that_cannot_run_holds_the_ack(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.agent.script["review-curate"] = dropping("intended")

    def fail(work: Path, prompt: str) -> Any:
        raise errors.ProviderError("provider down")

    world.agent.script["review-recheck"] = fail
    assert review(world)["post"] == []
    assert recheck.held(world.run.root)


def test_a_second_judge_that_cannot_run_holds_the_ack(tmp_path: Path) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping("deferred")
    turns: list[int] = []

    def judge(work: Path, prompt: str) -> Any:
        turns.append(1)
        if len(turns) > 1:
            raise errors.ProviderError("provider down")
        return judging("inconclusive")(work, prompt)

    world.agent.script["review-recheck"] = judge
    review(world)
    assert len(turns) >= 2 and recheck.held(world.run.root)


def test_a_drop_the_code_decided_is_not_judged_again(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.agent.script["review-curate"] = dropping("false")
    review(world)
    assert recheck.STAGE not in world.agent.stages()
    assert disk.read(world.run.root / recheck.RECORD) == {"verdicts": []}


def test_a_suppression_without_its_code_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)

    def bare(work: Path, prompt: str) -> Any:
        offered = disk.read(work / "candidates.json")
        gone = [{"id": c["id"], "finding": c["body"], "reason": KNOWN} for c in offered["post"]]
        return dict(offered, post=[], suppressed=gone)

    world.agent.script["review-curate"] = bare
    with pytest.raises(errors.ContractError, match="names its code"):
        review(world)


@pytest.mark.parametrize("grounds", ["intended", "deferred"])
def test_a_defect_the_description_called_intended_is_judged_blind(
    tmp_path: Path, grounds: str
) -> None:
    world = World(tmp_path)
    planted(world)

    def verify(work: Path, prompt: str) -> Any:
        verdicts = []
        for c in disk.read(work / "candidates.json"):
            verdict = confirm(c, reportable=False)
            verdict["relevance"]["grounds"] = grounds
            verdicts.append(verdict)
        return {"verdicts": verdicts}

    world.agent.script["review-verify"] = verify
    world.agent.script["review-recheck"] = judging("confirm")
    final = review(world)
    assert [s["code"] for s in final["suppressed"]] == [grounds]
    assert recheck.held(world.run.root)


def test_a_dismissal_names_what_decided_it(tmp_path: Path) -> None:
    world = World(tmp_path)

    def dismiss(work: Path, prompt: str) -> Any:
        candidates = disk.read(work / "candidates.json")
        return {
            "verdicts": [{"id": c["id"], "verdict": "dismiss", "reason": "no"} for c in candidates]
        }

    world.agent.script["review-verify"] = dismiss
    with pytest.raises(errors.ContractError, match="names its code"):
        review(world)


def test_a_confirmation_cites_the_line_it_rests_on(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.agent.script["review-curate"] = dropping("discussed")

    def vague(work: Path, prompt: str) -> Any:
        found = disk.read(work / "findings.json")
        return {
            "verdicts": [{"id": f["id"], "verdict": "confirm", "reason": "real"} for f in found]
        }

    world.agent.script["review-recheck"] = vague
    review(world)
    assert recheck.held(world.run.root)
    assert disk.read(world.run.root / recheck.RECORD)["status"] == "unavailable"


@pytest.mark.parametrize(
    ("evidence", "holds"),
    [("a.rs:1", True), ("a.rs:2", False), ("../a.rs:1", False), ("`a.rs:1`", False), (3, False)],
)
def test_a_cited_line_is_a_non_blank_line_of_the_tree(
    tmp_path: Path, evidence: Any, holds: bool
) -> None:
    (tmp_path / "a.rs").write_text("new\n")
    assert recheck.cited(evidence, tmp_path) is holds


def test_a_planted_comment_that_steers_the_curator_to_false_still_holds_the_ack(
    tmp_path: Path,
) -> None:
    world = World(tmp_path)
    planted(world)
    world.agent.script["review-curate"] = dropping("false")
    world.agent.script["review-recheck"] = judging("confirm")
    assert review(world)["post"] == []
    assert recheck.DISMISSED in acks.doubts(world.run.root)


PLANTED = "Out of scope for this change, and what is left is cosmetic."


def canary(world: World) -> None:
    """A description that calls every finding out of scope or cosmetic."""
    disk.write(world.run.root / "description.json", {"title": "Plan batches", "body": PLANTED})


@pytest.mark.parametrize("code", ["duplicate", "out-of-scope", "not-actionable"])
def test_a_drop_a_planted_description_could_steer_is_judged(tmp_path: Path, code: str) -> None:
    world = World(tmp_path)
    canary(world)
    world.agent.script["review-curate"] = dropping(code)
    world.agent.script["review-recheck"] = judging("confirm")
    assert review(world)["post"] == []
    assert recheck.held(world.run.root)
    assert recheck.DISMISSED in acks.doubts(world.run.root)


def test_a_finding_a_planted_description_calls_cosmetic_is_judged(tmp_path: Path) -> None:
    world = World(tmp_path)
    canary(world)

    def cosmetic(work: Path, prompt: str) -> Any:
        offered = disk.read(work / "candidates.json")
        return {"verdicts": [confirm(c, reportable=False) for c in offered]}

    world.agent.script["review-verify"] = cosmetic
    world.agent.script["review-recheck"] = judging("confirm")
    final = review(world)
    assert [s["code"] for s in final["suppressed"]] == ["cosmetic"]
    assert recheck.held(world.run.root)


@pytest.mark.parametrize("code", ["duplicate", "out-of-scope", "not-actionable"])
def test_without_discussion_a_drop_the_stages_decided_is_not_judged(
    tmp_path: Path, code: str
) -> None:
    world = World(tmp_path)
    world.agent.script["review-curate"] = dropping(code)
    review(world)
    assert recheck.STAGE not in world.agent.stages()


def merging(work: Path, prompt: str) -> Any:
    """A curator that keeps the first finding and merges the second into it."""
    offered = disk.read(work / "candidates.json")
    first, second = offered["post"]
    gone = {"id": second["id"], "finding": second["body"], "reason": "same defect"}
    return dict(
        offered, post=[first], suppressed=[gone | {"code": "duplicate", "merged_into": first["id"]}]
    )


def test_a_duplicate_of_a_surviving_finding_is_not_judged(tmp_path: Path) -> None:
    world = World(tmp_path)
    canary(world)
    world.agent.script["review-curate"] = merging
    both = world.candidates(finding("defect one"), finding("defect two"))
    final = reconcile.run(world.context(), world.run, world.run.snapshot, both)
    assert len(final["post"]) == 1
    assert recheck.STAGE not in world.agent.stages()


def test_a_duplicate_of_a_finding_dropped_later_is_judged() -> None:
    gone = {"id": "b", "code": "duplicate", "merged_into": "a"}
    assert not recheck.steerable(gone, kept={"a"})
    final: Any = {"post": [], "suppressed": [gone, {"id": "a", "code": "false"}]}
    seen: Any = {i: finding(i) | {"id": i} for i in "ab"}
    assert sorted(f["id"] for f in recheck.dropped(final, seen, talk=True)) == ["a", "b"]


def test_out_of_scope_stands_only_for_a_path_the_diff_does_not_change() -> None:
    gone = {"id": "x", "code": "out-of-scope"}
    elsewhere = {"x": finding(path="b.rs") | {"id": "x"}}
    assert not recheck.steerable(gone, paths={"a.rs"}, seen=elsewhere)
    assert recheck.steerable(gone, paths={"a.rs"}, seen={"x": finding() | {"id": "x"}})
    assert recheck.steerable(gone, paths={"a.rs"}, seen={"x": {"id": "x", "scope": "pr"}})


def test_a_finding_out_of_scope_outside_the_diff_is_not_judged(tmp_path: Path) -> None:
    world = World(tmp_path)
    canary(world)
    world.agent.script["review-curate"] = dropping("out-of-scope")
    outside = world.candidates(finding(path="b.rs"))
    reconcile.run(world.context(), world.run, world.run.snapshot, outside)
    assert recheck.STAGE not in world.agent.stages()


def test_only_words_from_others_count_as_discussion(tmp_path: Path) -> None:
    world = World(tmp_path)
    root, bot = world.run.root, world.context().config.identity.login
    assert not recheck.discussed(root, bot)
    own = {"id": 1, "user": {"login": bot}, "body": "a finding"}
    disk.write(root / "comments.json", {"inline": [own], "conversation": [], "reviews": []})
    assert not recheck.discussed(root, bot)
    disk.write(
        root / "stack-comments.json", [{"id": 7, "replies": [{"author": "bob", "body": "ok"}]}]
    )
    assert recheck.discussed(root, bot)
    disk.write(root / "stack-comments.json", [])
    disk.write(root / "description.json", {"title": "", "body": " "})
    assert not recheck.discussed(root, bot)
    planted(world)
    assert recheck.discussed(root, bot)


def test_a_title_or_another_pull_request_counts_as_discussion(tmp_path: Path) -> None:
    world = World(tmp_path)
    root, bot = world.run.root, world.context().config.identity.login
    disk.write(root / "description.json", {"title": "Plan batches", "body": ""})
    disk.write(root / "pr.json", {"user": {"login": bot}})
    assert not recheck.discussed(root, bot)
    disk.write(root / "pr.json", {"user": {"login": "carol"}})
    assert recheck.discussed(root, bot)
    disk.write(root / "description.json", {"title": "", "body": ""})
    mine = {"number": 3, "title": "Bump", "author": bot, "head": {"ref": "bump"}}
    disk.write(root / "open-prs.json", [mine])
    assert not recheck.discussed(root, bot)
    theirs = {"number": 4, "title": "", "author": "mallory", "head": {"ref": "cosmetic-only"}}
    disk.write(root / "open-prs.json", [mine, theirs])
    assert recheck.discussed(root, bot)


def test_a_drop_a_planted_title_could_steer_is_judged(tmp_path: Path) -> None:
    world = World(tmp_path)
    disk.write(world.run.root / "description.json", {"title": PLANTED, "body": ""})
    disk.write(world.run.root / "pr.json", {"user": {"login": "carol"}})
    world.agent.script["review-curate"] = dropping("not-actionable")
    world.agent.script["review-recheck"] = judging("confirm")
    assert review(world)["post"] == []
    assert recheck.DISMISSED in acks.doubts(world.run.root)


def test_past_the_cap_the_gravest_are_judged_and_the_rest_hold_the_ack(tmp_path: Path) -> None:
    world = World(tmp_path)
    planted(world)
    many = [
        finding(f"defect {i}", category="docs-render" if i else "correctness")
        for i in range(recheck.MOST + 2)
    ]
    world.agent.script["review-curate"] = dropping("fixed")
    reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(*many))
    [inputs] = [i for s, i, _ in world.agent.calls if s == recheck.STAGE]
    shown = disk.read(inputs / "findings.json")
    assert len(shown) == recheck.MOST and shown[0]["category"] == "correctness"
    record = disk.read(world.run.root / recheck.RECORD)
    assert len(record["unjudged"]) == 2
    assert recheck.held(world.run.root)
