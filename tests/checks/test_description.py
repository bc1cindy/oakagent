from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench, Crossing
from oakagent import prompts
from oakagent.basis import disk, errors
from oakagent.checks import description
from oakagent.snapshot import Snapshot

BODY = "Stores batches as sets.\n\n`Batch` derives `Ord`, which needs `Id: Ord`.\n\nCloses #79."
STALE = {
    "kind": "stale",
    "quote": "`Batch` derives `Ord`, which needs `Id: Ord`.",
    "problem": "`Batch` no longer derives `Ord`; the head orders batches by their id instead.",
    "evidence": "src/plan.rs:3",
}
MISSING = {
    "kind": "missing",
    "quote": "",
    "problem": "The head also renames `Plan` to `PlanIntent`.",
    "evidence": "src/plan.rs:1",
}
PROPOSED = "Stores batches as sets.\n\nBatches are ordered by their id.\n\nCloses #79."


class Agent:
    """The checker reports what it is given; the verifier confirms all but `dismiss`."""

    def __init__(
        self,
        issues: list[dict],
        proposed: str = PROPOSED,
        dismiss: tuple[str, ...] = (),
        accurate: bool = True,
    ) -> None:
        self.issues, self.proposed, self.dismiss, self.accurate = (
            issues,
            proposed,
            set(dismiss),
            accurate,
        )
        self.calls: list[str] = []
        self.titles: list[str | None] = []
        self.seen: dict[str, Any] = {}
        self.verified: dict[str, Any] = {}

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
        title = inputs / "title.txt"
        self.titles.append(title.read_text() if title.exists() else None)
        if stage == "comment-description":
            self.seen = {
                "body": (inputs / "description.md").read_text(),
                "commits": disk.read(inputs / "commits.json"),
            }
            found = {"issues": self.issues, "proposed": self.proposed if self.issues else None}
            return validate(found, inputs), inputs
        self.verified = disk.read(inputs / "issues.json")
        verdicts = {
            i["id"]: {
                "verdict": "dismiss" if i["problem"] in self.dismiss else "confirm",
                "reason": "checked the head",
            }
            for i in self.verified["issues"]
        }
        reply = {"issues": verdicts, "proposed": {"accurate": self.accurate, "reason": "checked"}}
        return validate(reply, inputs), inputs


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, Agent([]))


def review(world: Bench, head: str = "a" * 40, body: str | None = BODY, number: int = 5) -> dict:
    def write(run: Path) -> None:
        (run / "head/src").mkdir(parents=True, exist_ok=True)
        (run / "head/src/plan.rs").write_text("pub struct PlanIntent;\n\nimpl Ord for Batch {}\n")
        (run / "diff.patch").write_text("diff --git a/src/plan.rs b/src/plan.rs\n")
        commits = [{"sha": head, "commit": {"message": "order batches by id"}}]
        disk.write(run / "commits.json", commits)

    return checking.reviewed(
        world, head, number=number, body=body, title="Order batches by id", write=write
    )


def check(
    world: Bench, agent: Agent, pr: dict, crossing: Crossing | None = None, **settings: Any
) -> list:
    section = {"run": "live", "repos": ["acme/widget"]} | settings
    world.crossing.dismiss = crossing.dismiss if crossing else set()
    world.crossing.fail = crossing.fail if crossing else False
    pipeline = world.rebuild({"description": section}, agent)
    return description.run(pipeline, [pr])


def entry(world: Bench) -> dict:
    return world.document("descriptions")["acme/widget#5"]


def test_a_stale_description_is_recorded_and_never_commented_on_by_itself(world: Bench) -> None:
    agent = Agent([STALE, MISSING])
    check(world, agent, review(world))
    assert agent.calls == ["comment-description", "comment-description-verify"]
    assert agent.seen["body"] == BODY
    assert agent.seen["commits"] == [{"sha": "a" * 40, "message": "order batches by id"}]
    assert (world.github.sent, world.github.edited) == ([], [])
    assert (len(entry(world)["issues"]), entry(world)["proposed"]) == (2, PROPOSED)
    assert "comment" not in entry(world)


def test_the_checker_and_the_verifier_read_the_title_too(world: Bench) -> None:
    agent = Agent([STALE])
    check(world, agent, review(world))
    assert agent.titles == ["Order batches by id", "Order batches by id"]


def test_nothing_is_recorded_against_a_description_that_matches(world: Bench) -> None:
    agent = Agent([])
    check(world, agent, review(world))
    assert agent.calls == ["comment-description"]
    assert entry(world)["issues"] == []


def test_only_what_the_verifier_confirms_is_kept(world: Bench) -> None:
    agent = Agent([STALE, MISSING], dismiss=(MISSING["problem"],))
    check(world, agent, review(world))
    assert [i["problem"] for i in entry(world)["issues"]] == [STALE["problem"]]
    assert entry(world)["dismissed"][0]["problem"] == MISSING["problem"]


def test_nothing_is_kept_when_the_verifier_confirms_nothing(world: Bench) -> None:
    check(world, Agent([STALE], dismiss=(STALE["problem"],)), review(world))
    assert entry(world)["issues"] == []


def test_what_the_verifier_confirms_is_cross_checked_and_only_what_it_confirms_is_kept(
    world: Bench,
) -> None:
    check(world, Agent([STALE, MISSING]), review(world), Crossing(dismiss=(MISSING["problem"],)))
    [call] = world.crossing.calls
    assert call["prompt"] == prompts.message("comment-description-crosscheck", bot="reviewer-bot")
    assert call["repo"] == "acme/widget"
    assert [i["problem"] for i in call["offered"]["issues"]] == [
        STALE["problem"],
        MISSING["problem"],
    ]
    assert "proposed" not in call["offered"]
    assert (call["body"], call["commits"]) == (
        BODY,
        [{"sha": "a" * 40, "message": "order batches by id"}],
    )
    assert [i["problem"] for i in entry(world)["issues"]] == [STALE["problem"]]
    [dismissed] = entry(world)["dismissed"]
    assert (dismissed["problem"], dismissed["by"]) == (MISSING["problem"], "codex")
    assert entry(world)["proposed"] is None


def test_what_the_verifier_dismisses_is_not_cross_checked(world: Bench) -> None:
    check(world, Agent([STALE, MISSING], dismiss=(MISSING["problem"],)), review(world))
    assert [i["problem"] for i in world.crossing.calls[0]["offered"]["issues"]] == [
        STALE["problem"]
    ]
    check(world, Agent([STALE], dismiss=(STALE["problem"],)), review(world, head="c" * 40))
    assert len(world.crossing.calls) == 1


def test_when_no_cross_checker_answers_the_head_is_checked_again_later(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    check(world, Agent([STALE]), review(world), Crossing(fail=True))
    assert "acme/widget#5" not in world.document("descriptions")
    assert check(world, Agent([STALE]), review(world)) == []
    checking.later(monkeypatch, hours=1)
    check(world, Agent([STALE]), review(world))
    assert [i["problem"] for i in entry(world)["issues"]] == [STALE["problem"]]


def test_the_same_head_and_description_are_checked_once(world: Bench) -> None:
    agent = Agent([STALE])
    pr = review(world)
    check(world, agent, pr)
    check(world, agent, pr)
    assert len(agent.calls) == 2


def test_editing_the_description_or_pushing_checks_it_again(world: Bench) -> None:
    check(world, Agent([STALE]), review(world))
    agent = Agent([])
    check(world, agent, review(world, body=PROPOSED))
    assert (agent.calls, entry(world)["issues"]) == (["comment-description"], [])
    assert len(entry(world)["history"]) == 1
    check(world, Agent([STALE]), review(world, head="c" * 40))
    assert entry(world)["head"] == "c" * 40


def test_an_empty_description_has_nothing_to_go_stale(world: Bench) -> None:
    agent = Agent([STALE])
    check(world, agent, review(world, body=None))
    assert (agent.calls, entry(world)["issues"]) == ([], [])


def test_a_head_without_a_finished_review_is_not_checked(world: Bench) -> None:
    agent = Agent([STALE])
    pr = review(world)
    pr["head"]["sha"] = "f" * 40
    check(world, agent, pr)
    assert agent.calls == []


def test_only_the_per_tick_limit_of_descriptions_is_checked(world: Bench) -> None:
    agent = Agent([])
    prs = [review(world, "a" * 40), checking.reviewed(world, "b" * 40, number=6, body=BODY)]
    pipeline = world.rebuild({"description": {"run": "dry", "per_tick": 1}}, agent)
    done = description.run(pipeline, prs)
    assert [key for key, _ in done] == ["acme/widget#5"]


def test_the_checker_must_quote_the_description_and_cite_the_head(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "repo/src").mkdir(parents=True)
    (work / "repo/src/plan.rs").write_text("a\nb\nc\n")
    validate = description.check_validator(BODY, [{"sha": "a" * 40}])
    validate({"issues": [STALE], "proposed": PROPOSED}, work)
    validate({"issues": [STALE | {"evidence": "a" * 7}], "proposed": PROPOSED}, work)
    validate({"issues": [], "proposed": None}, work)
    bad = {
        "quote not in the body": [STALE | {"quote": "invented"}],
        "stale without a quote": [STALE | {"quote": ""}],
        "unknown kind": [STALE | {"kind": "style"}],
        "missing file": [STALE | {"evidence": "src/none.rs:1"}],
        "line past the end": [STALE | {"evidence": "src/plan.rs:9"}],
        "long problem": [STALE | {"problem": "a\nb\nc"}],
    }
    for issues in bad.values():
        with pytest.raises(errors.ContractError):
            validate({"issues": issues, "proposed": PROPOSED}, work)
    with pytest.raises(errors.ContractError):
        validate({"issues": [STALE], "proposed": BODY}, work)


def test_an_ack_waits_until_the_description_of_its_head_is_checked(world: Bench) -> None:
    pr = review(world)
    snapshot = Snapshot.from_pr(pr)
    agent = Agent([STALE])
    pipeline = world.rebuild({"description": {"run": "live"}}, agent)
    assert description.blocker(pipeline, snapshot, pr) == "description not checked yet"
    description.run(pipeline, [pr])
    # What it gets wrong is asked about in the note of open points, which holds the ACK from there.
    assert description.blocker(pipeline, snapshot, pr) is None
    assert len(description.points(pipeline, snapshot, pr)) == 1
    edited = dict(pr, body=PROPOSED)
    assert description.blocker(pipeline, snapshot, edited) == "description not checked yet"
    assert description.points(pipeline, snapshot, edited) == []


@pytest.mark.parametrize(
    "settings",
    [{"run": "off"}, {"run": "dry"}, {"repos": ["other/*"]}],
    ids=["off", "unpublished", "other repos"],
)
def test_an_ack_is_not_held_by_a_check_that_is_off_or_not_published(
    world: Bench, settings: dict
) -> None:
    pr = review(world)
    snapshot = Snapshot.from_pr(pr)
    check(world, Agent([STALE]), pr, **settings)
    pipeline = world.pipeline
    assert description.blocker(pipeline, snapshot, pr) is None
    assert description.points(pipeline, snapshot, pr) == []


def test_a_check_failure_is_recorded_for_later_and_the_deadline_is_not_absorbed(
    world: Bench,
) -> None:
    class Failing(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            raise errors.ContractError("bad reply")

    class Late(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            raise errors.Expired("time is up")

    assert check(world, Failing([]), review(world)) == []
    assert set(world.document("check-failures")) == {"descriptions:acme/widget#5"}
    with pytest.raises(errors.Expired):
        check(world, Late([]), review(world, "b" * 40))
    assert world.document("check-failures")["descriptions:acme/widget#5"]["case"][0] == "b" * 40
    assert description.summary(world.ctx.store) == {"checked": 0, "out_of_date": 0}


def test_a_failing_head_waits_and_does_not_hold_up_the_next_one(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Picky(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            if "POISON" in (inputs / "description.md").read_text():
                self.calls.append("failed")
                raise errors.ContractError("killed for memory")
            return super().run(inputs, stage, prompt, validate, **kw)

    bad = review(world, "a" * 40, body=BODY + "\nPOISON")
    good = review(world, "b" * 40, number=6)
    agent = Picky([])
    for _ in range(3):
        world.rebuild({"description": {"run": "dry", "per_tick": 1}}, agent)
        description.run(world.pipeline, [bad, good])
    assert agent.calls.count("failed") == 1
    assert "acme/widget#6" in world.document("descriptions")
    checking.later(monkeypatch, hours=1)
    check(world, agent, bad, per_tick=1)
    assert agent.calls.count("failed") == 2


def test_a_head_too_slow_for_the_tick_does_not_hold_up_the_next_one(world: Bench) -> None:
    class Slow(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            if "SLOW" in (inputs / "description.md").read_text():
                raise errors.Expired("time is up")
            return super().run(inputs, stage, prompt, validate, **kw)

    slow = review(world, "a" * 40, body=BODY + "\nSLOW")
    good = review(world, "b" * 40, number=6)
    world.rebuild({"description": {"run": "dry", "per_tick": 1}}, Slow([]))
    with pytest.raises(errors.Expired):
        description.run(world.pipeline, [slow, good])
    description.run(world.pipeline, [slow, good])
    assert "acme/widget#6" in world.document("descriptions")


class Forging(Agent):
    """The checker writes into its own workspace before it reports."""

    def __init__(self, issues: list[dict], forge: Any) -> None:
        super().__init__(issues)
        self.forge = forge

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        if stage == "comment-description":
            self.forge(inputs / "repo")
        return super().run(inputs, stage, prompt, validate, **kw)


def created(repo: Path) -> None:
    (repo / "src/forged.rs").write_text("impl Ord for Batch {}\n")


def edited(repo: Path) -> None:
    (repo / "src/plan.rs").write_text("pub struct PlanIntent;\n\n\n\nimpl Ord for Batch {}\n")


@pytest.mark.parametrize(
    ("forge", "evidence"), [(created, "src/forged.rs:1"), (edited, "src/plan.rs:5")]
)
def test_a_line_the_checker_writes_itself_is_no_evidence(
    world: Bench, forge: Any, evidence: str
) -> None:
    agent = Forging([STALE | {"evidence": evidence}], forge)
    check(world, agent, review(world))
    assert agent.calls == ["comment-description"]
    assert "acme/widget#5" not in world.document("descriptions")


def test_a_line_of_the_head_holds_whatever_the_checker_writes(world: Bench) -> None:
    check(world, Forging([STALE], created), review(world))
    assert [i["problem"] for i in entry(world)["issues"]] == [STALE["problem"]]
