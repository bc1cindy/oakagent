from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import corpora, disk, errors
from oakagent.basis.privacy import Visibility
from oakagent.checks import acks
from oakagent.review import crosscheck, guard, quotes, recheck, reconcile, salvage, verify
from stages import Checking, World, confirm, dismiss, finding


def test_a_confirmed_defect_dropped_only_for_its_wording_carries_the_objection() -> None:
    c = finding()
    _, dropped = verify.split([c], [confirm(c, False)])
    assert dropped[0]["wording"] == "example requires correction"


@pytest.mark.parametrize(
    "verdict",
    [
        {"verdict": "dismiss", "reason": "disproved", "code": "false"},
        confirm(finding(), False, reportable=False),
    ],
)
def test_a_drop_for_any_other_reason_carries_no_objection(verdict: dict[str, Any]) -> None:
    c = finding()
    _, dropped = verify.split([c], [dict(verdict, id=c["id"])])
    assert "wording" not in dropped[0]


def placed(tmp_path: Path, verdict: Callable[[dict[str, Any]], Any], **settings: Any) -> World:
    """A run whose rewrite places a misquoted finding, which the verifier then gives `verdict`."""
    world = World(tmp_path, settings)
    (world.run.root / "head/a.rs").write_text(SOURCE)
    world.agent.script["review-rewrite"] = lambda work, prompt: {
        "rewrites": [
            {"id": c["id"], "body": c["body"], "line": 1, "quote": SOURCE.splitlines()[0]}
            for c in disk.read(work / "candidates.json")
        ]
    }
    world.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [verdict(c) for c in disk.read(work / "candidates.json")]
    }
    return world


def settled(world: World, quote: str) -> Any:
    """The review of a finding that quotes `quote`, recorded as the ACK reads it."""
    candidates = world.candidates(finding(quote=quote))
    final = reconcile.run(world.context(), world.run, world.run.snapshot, candidates)
    disk.write(world.run.root / "final.json", final)
    guard.record(world.run.root, guard.Guard())
    return final


Rewrite = Callable[[dict[str, Any]], dict[str, Any]]


class Rewriter:
    """Verifiers object to the original wording and accept a corrected one."""

    def __init__(self, world: World, accept: bool = True, rewrite: Rewrite | None = None):
        self.world = world
        self.accept = accept
        self.rewrite: Rewrite = rewrite or (
            lambda c: {"id": c["id"], "body": "corrected: " + c["body"]}
        )
        self.objects_to: Callable[[dict[str, Any]], bool] = lambda c: (
            not (c["body"].startswith("corrected") and self.accept)
        )
        world.agent.script["review-rewrite"] = lambda work, prompt: {
            "rewrites": [self.rewrite(c) for c in disk.read(work / "candidates.json")]
        }
        world.agent.script["review-verify"] = lambda work, prompt: {
            "verdicts": [
                confirm(c, not self.objects_to(c)) for c in disk.read(work / "candidates.json")
            ]
        }

    def review(self) -> dict[str, Any]:
        world = self.world
        return reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates())

    def count(self, stage: str) -> int:
        return self.world.agent.stages().count(stage)


@pytest.fixture
def absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)


def rewording(tmp_path: Path, **kwargs: Any) -> Rewriter:
    return Rewriter(World(tmp_path, {"review": {"rewrite_wording": True}}), **kwargs)


def test_a_misworded_defect_is_reworded_and_posted_after_verification_again(
    tmp_path: Path, absent: None
) -> None:
    agent = rewording(tmp_path)
    final = agent.review()
    assert [c["body"] for c in final["post"]] == ["corrected: bad result"]
    assert final["post"][0]["rewritten"] == {
        "from": "bad result",
        "objection": "example requires correction",
    }
    assert final["post"][0]["id"] not in [x.get("id") for x in final["suppressed"]]
    assert agent.count("review-rewrite") == 1
    assert agent.count("review-verify") == 2
    assert (agent.world.run.root / "verify-rewrite.json").is_file()


ADDED = "corrected: bad result. It also breaks the stacked pull request."


def overreaching(tmp_path: Path, trimmed: str = "corrected: bad result.") -> Rewriter:
    """The first rewording adds a sentence the verifier cannot establish; the second drops it."""
    agent = rewording(
        tmp_path, rewrite=lambda c: {"id": c["id"], "body": trimmed if "rewritten" in c else ADDED}
    )
    agent.objects_to = lambda c: c["body"] in ("bad result", ADDED)
    return agent


def test_a_rewording_overclaimed_again_is_trimmed_and_posted_after_a_second_round(
    tmp_path: Path, absent: None
) -> None:
    agent = overreaching(tmp_path)
    script, prompts = agent.world.agent.script["review-rewrite"], list[str]()
    agent.world.agent.script["review-rewrite"] = lambda work, prompt: (
        prompts.append(prompt) or script(work, prompt)
    )
    final = agent.review()
    [posted] = final["post"]
    assert posted["body"] == "corrected: bad result."
    assert posted["rewritten"] == {
        "from": "bad result",
        "objection": "example requires correction",
        "again": {"from": ADDED, "objection": "example requires correction"},
    }
    assert final["suppressed"] == []
    assert (agent.count("review-rewrite"), agent.count("review-verify")) == (2, 3)
    root = agent.world.run.root
    [offered] = disk.read(root / "stages/rewrite-2/input/candidates.json")
    assert (offered["body"], offered["rewritten"]["from"]) == (ADDED, "bad result")
    assert offered["objection"] == "example requires correction"
    assert all((root / f).is_file() for f in ("verify-rewrite.json", "verify-rewrite-2.json"))
    assert (root / "quotes-rewrite-2.json").is_file()
    assert ["add no sentence" in p for p in prompts] == [False, True]


def doubting(agent: Rewriter) -> None:
    """The verifier of each rewording also finds its case unreachable."""
    agent.world.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [
            confirm(c, not agent.objects_to(c), reportable="rewritten" not in c)
            for c in disk.read(work / "candidates.json")
        ]
    }


def test_a_rewording_is_not_dropped_for_a_relevance_its_original_already_passed(
    tmp_path: Path, absent: None
) -> None:
    agent = rewording(tmp_path)
    doubting(agent)
    final = agent.review()
    assert [c["body"] for c in final["post"]] == ["corrected: bad result"]
    assert final["suppressed"] == []


def test_a_rewording_overclaimed_and_doubted_again_gets_its_second_round(
    tmp_path: Path, absent: None
) -> None:
    agent = overreaching(tmp_path)
    doubting(agent)
    final = agent.review()
    assert [c["body"] for c in final["post"]] == ["corrected: bad result."]
    assert (agent.count("review-rewrite"), agent.count("review-verify")) == (2, 3)


@pytest.mark.parametrize(
    "second",
    [
        lambda c: {"id": c["id"], "body": "corrected: " + c["body"]},
        lambda c: {"id": c["id"], "body": "corrected. bad result"},
        lambda c: {"id": c["id"], "body": "corrected: bad", "title": "A new claim"},
        lambda c: {"id": c["id"], "body": "corrected: bad", "line": 2, "quote": "new"},
    ],
    ids=["longer", "added sentence", "added title", "moved anchor"],
)
def test_a_second_rewording_that_says_more_is_refused(
    tmp_path: Path, absent: None, second: Rewrite
) -> None:
    agent = rewording(tmp_path, accept=False)
    first = agent.rewrite
    agent.rewrite = lambda c: second(c) if "rewritten" in c else first(c)
    final = agent.review()
    assert final["post"] == []
    [dropped] = [x for x in final["suppressed"] if x.get("finding") == "bad result"]
    assert dropped["rewrite"]["body"] == "corrected: bad result"
    assert "again" not in dropped["rewrite"]
    assert (agent.count("review-rewrite"), agent.count("review-verify")) == (2, 2)


def test_a_finding_failing_the_second_round_stays_suppressed_with_each_objection(
    tmp_path: Path, absent: None
) -> None:
    agent = overreaching(tmp_path)
    objections = {"bad result": "too broad", ADDED: "the stacked pull request is not shown"}
    agent.world.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [
            confirm(c, False, objections.get(c["body"], "still too broad"))
            for c in disk.read(work / "candidates.json")
        ]
    }
    final = agent.review()
    assert final["post"] == []
    [dropped] = final["suppressed"]
    assert dropped["wording"] == "too broad"
    assert dropped["rewrite"]["objection"] == "the stacked pull request is not shown"
    assert dropped["rewrite"]["again"]["body"] == "corrected: bad result."
    assert dropped["rewrite"]["again"]["objection"] == "still too broad"
    assert (agent.count("review-rewrite"), agent.count("review-verify")) == (2, 3)


def test_a_rewording_dropped_for_anything_but_its_wording_gets_no_second_round(
    tmp_path: Path, absent: None
) -> None:
    agent = rewording(tmp_path)
    agent.world.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [
            confirm(c, False)
            if c["body"] == "bad result"
            else {"id": c["id"], "verdict": "dismiss", "reason": "disproved", "code": "false"}
            for c in disk.read(work / "candidates.json")
        ]
    }
    final = agent.review()
    assert final["post"] == []
    [dropped] = final["suppressed"]
    assert (dropped["cause"], dropped["rewrite"]["reason"]) == ("overclaimed", "disproved")
    assert "objection" not in dropped["rewrite"]
    assert agent.count("review-rewrite") == 1


def test_a_failure_verifying_the_rewording_keeps_the_review(tmp_path: Path, absent: None) -> None:
    agent = rewording(tmp_path)
    first = agent.world.agent.script["review-verify"]
    calls: list[str] = []

    def verify(work: Path, prompt: str) -> Any:
        calls.append(prompt)
        if len(calls) > 1:
            raise errors.ProviderError("rate limited")
        return first(work, prompt)

    agent.world.agent.script["review-verify"] = verify
    final = agent.review()
    assert final["post"] == []
    assert [x.get("finding") for x in final["suppressed"]] == ["bad result"]


def test_rewording_can_be_turned_off(tmp_path: Path, absent: None) -> None:
    agent = Rewriter(World(tmp_path, {"review": {"rewrite_wording": False}}))
    final = agent.review()
    assert "review-rewrite" not in agent.world.agent.stages()
    assert final["post"] == []


@pytest.mark.parametrize(
    "bad",
    [
        lambda c: {"id": "unknown", "body": "corrected: x"},
        lambda c: {"body": "corrected: x"},
        lambda c: {"id": c["id"], "body": ""},
        lambda c: {"id": c["id"], "body": "corrected: x", "path": "b.rs"},
    ],
    ids=["unknown id", "missing id", "empty body", "anchor outside the diff"],
)
def test_a_rewording_changes_only_the_body_title_and_anchor(
    tmp_path: Path, absent: None, bad: Rewrite
) -> None:
    agent = rewording(tmp_path, rewrite=bad)
    final = agent.review()
    assert final["post"] == []
    assert any(x.get("wording") for x in final["suppressed"])
    assert agent.count("review-verify") == 1


def test_the_crosschecker_objection_is_reworded_and_checked_by_it_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first verifier accepts the wording, the crosschecker does not."""
    agent = rewording(tmp_path)
    agent.objects_to = lambda c: False
    checked: list[list[str]] = []

    def answer(candidates: list[dict[str, Any]]) -> Any:
        checked.append([c["body"] for c in candidates])
        return {
            "verdicts": [
                {
                    "id": c["id"],
                    "verdict": "confirm",
                    "reason": "compiler probe reproduces it",
                    "as_written": {
                        "supported": c["body"].startswith("corrected"),
                        "reason": "the empty set needs no Ord",
                    },
                }
                for c in candidates
            ]
        }

    codex = Checking("codex", answer)
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")
    monkeypatch.setattr(
        crosscheck, "configured", lambda settings: [crosscheck.Checker(codex, "codex", None)]
    )
    final = agent.review()
    assert checked == [["bad result"], ["corrected: bad result"]]
    assert [c["body"] for c in final["post"]] == ["corrected: bad result"]
    assert final["post"][0]["rewritten"]["objection"] == "the empty set needs no Ord"
    assert (agent.world.run.root / "crosscheck-rewrite.json").is_file()


def test_a_second_round_runs_after_a_third_checker_answered_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = overreaching(tmp_path)

    def fails(candidates: list[dict[str, Any]]) -> Any:
        raise errors.Error("no answer")

    def confirms(candidates: list[dict[str, Any]]) -> Any:
        return {
            "verdicts": [
                {
                    "id": c["id"],
                    "verdict": "confirm",
                    "reason": "compiler probe reproduces it",
                    "as_written": {
                        "supported": c["body"] not in ("bad result", ADDED),
                        "reason": "the empty set needs no Ord",
                    },
                }
                for c in candidates
            ]
        }

    agent.objects_to = lambda c: False
    team = [
        crosscheck.Checker(Checking(tool, answer), tool, None)
        for tool, answer in (("codex", fails), ("claude", fails), ("other", confirms))
    ]
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")
    monkeypatch.setattr(crosscheck, "configured", lambda settings: team)
    final = agent.review()
    assert [c["body"] for c in final["post"]] == ["corrected: bad result."]
    assert (agent.world.run.root / "crosscheck-rewrite-2.json").is_file()


@pytest.mark.parametrize("stage", ["review-curate", "review-verify"])
@pytest.mark.parametrize("held", [True, False])
def test_the_rewrite_of_a_private_chain_holds_private_data(
    tmp_path: Path, absent: None, stage: str, held: bool
) -> None:
    """The rewrite reads no corpus, yet holds what the chain before it held."""
    agent = Rewriter(
        World(tmp_path, {"review": {"rewrite_wording": True, "private_references": True}})
    )
    entry = {"status": "available", "stages": [stage], "repos": ["*"], "when_files": []}
    agent.world.agent.references = corpora.Pinned({"minutes": entry | {"public": not held}})
    agent.review()
    [holds] = [k["holds"] for s, _, k in agent.world.agent.calls if s == "review-rewrite"]
    assert holds is (Visibility.PRIVATE if held else Visibility.PUBLIC)


SOURCE = "".join(f"line {n} of the guide\n" for n in range(1, 161))
GUIDE = "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -140,20 +140,20 @@\n" + "".join(
    f" line {n} of the guide\n" for n in range(140, 160)
)


def guide(tmp_path: Path, rewrite: Rewrite) -> Rewriter:
    agent = rewording(tmp_path, rewrite=rewrite)
    (agent.world.run.root / "head/a.rs").write_text(SOURCE)
    (agent.world.run.root / "diff.patch").write_text(GUIDE)
    return agent


def misplaced() -> dict[str, Any]:
    return finding(line=141, quote="line 141 of the guide")


def test_a_defect_pointing_near_its_line_is_reanchored_and_quote_checked_again(
    tmp_path: Path, absent: None
) -> None:
    """The comment said "the following paragraph"; the rewrite anchors it on the line."""
    agent = guide(
        tmp_path,
        lambda c: (
            {"id": c["id"], "body": "corrected: " + c["body"], "line": 153}
            | {"quote": "line 153 of the guide"}
        ),
    )
    world = agent.world
    final = reconcile.run(
        world.context(), world.run, world.run.snapshot, world.candidates(misplaced())
    )
    assert [(c["line"], c["quote"]) for c in final["post"]] == [(153, "line 153 of the guide")]
    assert disk.read(world.run.root / "quotes-rewrite.json")["dropped"] == []
    assert agent.count("review-verify") == 2


def test_a_reanchored_rewrite_whose_quote_is_not_there_is_dropped_unverified(
    tmp_path: Path, absent: None
) -> None:
    agent = guide(
        tmp_path,
        lambda c: (
            {"id": c["id"], "body": "corrected: " + c["body"], "line": 153}
            | {"quote": "line 99 of the guide"}
        ),
    )
    world = agent.world
    final = reconcile.run(
        world.context(), world.run, world.run.snapshot, world.candidates(misplaced())
    )
    assert final["post"] == []
    [dropped] = [x for x in final["suppressed"] if x.get("wording")]
    assert dropped["rewrite"]["reason"] == "quote not found at a.rs:153"
    assert agent.count("review-verify") == 1


def test_a_quote_found_once_elsewhere_in_the_diff_moves_the_finding_there(
    tmp_path: Path, absent: None
) -> None:
    agent = guide(tmp_path, lambda c: {"id": c["id"], "body": "never asked"})
    world = agent.world
    start = finding("corrected: misplaced", line=141, quote="line 153 of the guide")
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    [posted] = final["post"]
    assert (posted["line"], posted["reanchored"]) == (153, {"from": 141, "to": 153})
    assert disk.read(world.run.root / "quotes.json")["reanchored"] == [
        {"id": start["id"], "from": 141, "to": 153}
    ]
    assert agent.count("review-rewrite") == 0


@pytest.mark.parametrize("quote", ["line 199 of the guide", "a sentence said twice"])
def test_a_quote_found_nowhere_or_twice_goes_to_the_rewrite_before_any_drop(
    tmp_path: Path, absent: None, quote: str
) -> None:
    agent = guide(
        tmp_path,
        lambda c: (
            {"id": c["id"], "body": c["body"], "line": 153} | {"quote": "line 153 of the guide"}
        ),
    )
    world = agent.world
    twice = SOURCE.replace("line 150 of", "a sentence said twice, line 150 of")
    twice = twice.replace("line 156 of", "a sentence said twice, line 156 of")
    (world.run.root / "head/a.rs").write_text(twice)
    start = finding("corrected: misplaced", line=141, quote=quote)
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    assert [(c["line"], c["rewritten"]["objection"]) for c in final["post"]] == [
        (153, quotes.UNPLACED)
    ]
    assert final["suppressed"] == []
    assert agent.count("review-verify") == 1


@pytest.mark.parametrize(("quote", "blocks"), [("line 9 of the guide", True), ("made up", False)])
def test_a_finding_the_rewrite_cannot_place_is_dropped_and_blocks_an_ack_if_its_quote_is_real(
    tmp_path: Path, absent: None, quote: str, blocks: bool
) -> None:
    agent = guide(tmp_path, lambda c: {"id": c["id"], "body": c["body"]})
    world = agent.world
    start = finding(line=141, quote=quote)
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    assert final["post"] == []
    [dropped] = final["suppressed"]
    assert (dropped["cause"], dropped["rewrite"]["reason"], dropped["elsewhere"]) == (
        "unquoted",
        "quote not found at a.rs:141",
        blocks,
    )
    disk.write(world.run.root / "final.json", final)
    reason = "a finding could not be placed on its line"
    assert (reason in acks.doubts(world.run.root)) is blocks


def test_a_finding_the_rewrite_placed_and_verification_dismissed_is_dropped_for_that(
    tmp_path: Path, absent: None
) -> None:
    agent = guide(
        tmp_path,
        lambda c: (
            {"id": c["id"], "body": c["body"], "line": 153} | {"quote": "line 153 of the guide"}
        ),
    )
    agent.accept = False
    world = agent.world
    start = finding(line=141, quote="made up")
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(start))
    [dropped] = final["suppressed"]
    assert dropped["cause"] == "overclaimed" and "elsewhere" not in dropped
    assert not (world.run.root / "skipped-stages.json").exists()
    disk.write(world.run.root / "final.json", final)
    guard.record(world.run.root, guard.Guard())
    assert acks.doubts(world.run.root) == ["a confirmed defect could not be worded"]


@pytest.mark.parametrize("quote", ["line 9 of the guide", "made up"])
@pytest.mark.parametrize("talk", [False, True])
def test_a_finding_the_rewrite_placed_and_verification_left_open_holds_the_ack(
    tmp_path: Path, absent: None, talk: bool, quote: str
) -> None:
    world = placed(tmp_path, lambda c: {"id": c["id"], "verdict": "inconclusive", "reason": "?"})
    if talk:
        disk.write(world.run.root / "description.json", {"title": "t", "body": "it is intended"})
    [dropped] = settled(world, quote)["suppressed"]
    assert dropped["cause"] == "unverified"
    # The blind judge still reads it, though it refutes it here.
    assert ("review-recheck" in world.agent.stages()) is talk
    assert acks.doubts(world.run.root) == [acks.INCONCLUSIVE]


def test_a_finding_the_rewrite_placed_and_called_intended_goes_to_the_blind_judge(
    tmp_path: Path, absent: None
) -> None:
    world = placed(tmp_path, lambda c: dismiss(c, "intended"))
    world.agent.script["review-recheck"] = lambda work, prompt: {
        "verdicts": [
            {"id": f["id"], "verdict": "confirm", "reason": "real", "evidence": "a.rs:1"}
            for f in disk.read(work / "findings.json")
        ]
    }
    [dropped] = settled(world, "made up")["suppressed"]
    assert (dropped["cause"], dropped["code"]) == ("refuted", "intended")
    assert acks.doubts(world.run.root) == [recheck.DISMISSED]


def test_live_a_placed_finding_left_open_twice_is_posted_as_a_question(
    tmp_path: Path, absent: None
) -> None:
    world = placed(
        tmp_path,
        lambda c: {"id": c["id"], "verdict": "inconclusive", "reason": "untested"},
        ackloop={"run": "live"},
    )
    final = settled(world, "made up")
    [posted] = final["post"]
    assert posted["body"].startswith("Is this right? ") and final["suppressed"] == []
    assert acks.doubts(world.run.root) == [acks.FOUND]


def test_a_new_title_left_open_holds_nothing_once_its_finding_was_said(tmp_path: Path) -> None:
    disk.write(
        tmp_path / "verify-rewrite.json",
        {"verdicts": [{"id": "a", "verdict": "inconclusive", "reason": "?"}]},
    )
    said = {"id": "a", "finding": "a", "reason": "said before"}
    disk.write(tmp_path / "final.json", {"post": [], "suppressed": [said]})
    assert not salvage.unsettled(tmp_path)


@pytest.mark.parametrize(
    "body",
    [
        "corrected: a bad result.",
        "corrected: is a bad result meant here?",
        "corrected: @alice a bad result is meant here.",
        "corrected: @mallory is a bad result meant here?",
    ],
    ids=["statement", "no mention", "no question mark", "not a participant"],
)
def test_a_reworded_question_keeps_whom_it_asks_and_ends_asking(
    tmp_path: Path, absent: None, body: str
) -> None:
    asked = finding(body="@alice is a bad result meant here?", category="question")
    agent = rewording(tmp_path, rewrite=lambda c: {"id": c["id"], "body": body})
    world = agent.world
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(asked))
    assert final["post"] == []
    assert agent.count("review-verify") == 1


def test_a_reworded_question_that_still_asks_is_posted(tmp_path: Path, absent: None) -> None:
    asked = finding(body="@alice is a bad result meant here?", category="question")
    agent = rewording(tmp_path)
    world = agent.world
    final = reconcile.run(world.context(), world.run, world.run.snapshot, world.candidates(asked))
    assert [(c["category"], c["body"]) for c in final["post"]] == [
        ("question", "corrected: @alice is a bad result meant here?")
    ]


UNCLEAR = "Set comments name types the crate lacks"


class Retitler:
    """The verifier confirms every body and finds `UNCLEAR`, or any title in `unclear`, unclear."""

    def __init__(self, world: World, title: str = "Module comments cite `OutputSet`"):
        self.world, self.unclear = world, {UNCLEAR}
        self.rewrite: Rewrite = lambda c: {"id": c["id"], "body": c["body"], "title": title}
        world.agent.script["review-rewrite"] = lambda work, prompt: {
            "rewrites": [self.rewrite(c) for c in disk.read(work / "candidates.json")]
        }
        world.agent.script["review-verify"] = lambda work, prompt: {
            "verdicts": [self.judge(c) for c in disk.read(work / "candidates.json")]
        }

    def judge(self, c: dict[str, Any]) -> dict[str, Any]:
        clear = c.get("title") not in self.unclear
        return confirm(c) | {"title": {"clear": clear, "reason": "reads Set as a verb"}}

    def review(self) -> dict[str, Any]:
        world = self.world
        offered = world.candidates(finding(title=UNCLEAR))
        return reconcile.run(world.context(), world.run, world.run.snapshot, offered)


def retitling(tmp_path: Path, **kwargs: Any) -> Retitler:
    settings = {"review": {"rewrite_wording": True, "retitle": True}}
    return Retitler(World(tmp_path, settings), **kwargs)


def test_with_retitling_off_an_unclear_title_is_only_recorded(tmp_path: Path, absent: None) -> None:
    agent = Retitler(World(tmp_path, {"review": {"rewrite_wording": True}}))
    (posted,) = agent.review()["post"]
    assert (posted["title"], posted["title_objection"]) == (UNCLEAR, "reads Set as a verb")
    assert agent.world.agent.stages().count("review-rewrite") == 0


def test_an_unclear_title_is_replaced_by_one_verified_again(tmp_path: Path, absent: None) -> None:
    agent = retitling(tmp_path)
    (posted,) = agent.review()["post"]
    assert posted["title"] == "Module comments cite `OutputSet`"
    assert posted["body"] == "bad result"
    assert posted["retitled"] == {"from": UNCLEAR, "objection": "title: reads Set as a verb"}
    assert "title_objection" not in posted
    assert agent.world.agent.stages().count("review-verify") == 2


def test_a_new_title_still_unclear_leaves_the_body_alone(tmp_path: Path, absent: None) -> None:
    agent = retitling(tmp_path, title="Still Set comments")
    agent.unclear.add("Still Set comments")
    (posted,) = agent.review()["post"]
    assert "title" not in posted
    assert posted["body"] == "bad result"
    assert posted["untitled"]["from"] == UNCLEAR
    assert posted["untitled"]["proposed"] == "Still Set comments"


def test_a_title_rewrite_that_changes_the_body_posts_the_body_without_a_title(
    tmp_path: Path, absent: None
) -> None:
    agent = retitling(tmp_path)
    agent.rewrite = lambda c: {"id": c["id"], "body": "widened: " + c["body"], "title": "New"}
    (posted,) = agent.review()["post"]
    assert "title" not in posted
    assert posted["body"] == "bad result"


def test_a_clear_title_is_left_as_it_is(tmp_path: Path, absent: None) -> None:
    agent = retitling(tmp_path)
    agent.unclear = set()
    (posted,) = agent.review()["post"]
    assert posted["title"] == UNCLEAR
    assert agent.world.agent.stages().count("review-rewrite") == 0


def test_the_title_judgment_never_changes_the_verdict() -> None:
    c = finding(title=UNCLEAR)
    kept, dropped = verify.split([c], [confirm(c) | {"title": {"clear": False, "reason": "x"}}])
    assert (dropped, kept[0]["title_objection"]) == ([], "x")
    kept, _ = verify.split(
        [c], [confirm(c) | {"title": {"clear": False, "reason": "x"}}], gate=verify.Gate.CROSSCHECK
    )
    assert "title_objection" not in kept[0]
