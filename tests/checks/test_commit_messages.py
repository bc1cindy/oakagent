from pathlib import Path
from typing import Any, ClassVar

import pytest

import checking
from checking import Bench, Crossing
from oakagent import prompts
from oakagent.basis import disk, errors, repository
from oakagent.checks import commit_messages
from oakagent.config import DECIDING
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

FIRST, SECOND, THIRD = "a" * 40, "b" * 40, "c" * 40
MESSAGES = {
    FIRST: "Order batches by id\n\nBatch no longer derives Ord.",
    SECOND: "fix(plan): rename Plan to PlanIntent\n\nNo behaviour change.",
    THIRD: "Document PlanIntent",
}
FALSE = {
    "quote": "No behaviour change.",
    "problem": "`plan` now rejects an empty batch.",
    "evidence": "src/plan.rs:2",
}
WRONG = {
    "quote": "Batch no longer derives Ord.",
    "problem": "`Batch` still derives `Ord`.",
    "evidence": "src/plan.rs:1",
}


class Agent:
    """The checker reports `found[sha]` for each commit; the verifier confirms all but `dismiss`."""

    def __init__(self, found: dict | None = None, dismiss: tuple[str, ...] = ()) -> None:
        self.found, self.dismiss = found or {}, set(dismiss)
        self.calls: list[str] = []
        self.seen: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
        commit = disk.read(inputs / "commit.json")
        if stage == "comment-commits":
            self.seen.append(
                {
                    "commit": commit,
                    "diff": (inputs / "diff.patch").read_text(),
                    "tree": (inputs / "repo/src/plan.rs").read_text(),
                }
            )
            return validate({"issues": self.found.get(commit["sha"], [])}, inputs), inputs
        offered = disk.read(inputs / "issues.json")["issues"]
        verdicts = {
            i["id"]: {
                "verdict": "dismiss" if i["problem"] in self.dismiss else "confirm",
                "reason": "checked",
            }
            for i in offered
        }
        return validate({"issues": verdicts}, inputs), inputs


class Repository:
    """Each commit's tree and its change against its parent; `missing` commits are not cloned."""

    missing: ClassVar[set[str]] = set()
    guide: ClassVar[str | None] = None

    def __init__(self, cache: Path, repo: str, *args: Any, **kwargs: Any) -> None:
        self.repo = repo

    def git(self, *args: str) -> str:
        if args[0] == "show" and self.guide and args[1] == "f" * 40 + ":CONTRIBUTING.md":
            return self.guide
        raise errors.Error(f"no {args[-1]}")

    def snapshot(self, sha: str, destination: Path) -> None:
        if sha in self.missing:
            raise errors.Error(f"unknown revision {sha}")
        (destination / "src").mkdir(parents=True)
        (destination / "src/plan.rs").write_text(f"tree at {sha[:1]}\nfn plan() {{}}\n")

    def parent(self, sha: str) -> str:
        return "p" + sha[1:]

    def diff(self, before: str, after: str) -> str:
        return f"diff of {after[:1]} from {before[:1]}\n"


@pytest.fixture(autouse=True)
def clone(monkeypatch: pytest.MonkeyPatch) -> None:
    Repository.missing, Repository.guide = set(), None
    monkeypatch.setattr(repository, "Repository", Repository)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, Agent())


def review(world: Bench, shas: tuple[str, ...] = (FIRST, SECOND), superseded: tuple = ()) -> dict:
    claim = "This branch carries superseded work already present on main: " + ", ".join(
        f"{sha} -> {'e' * 40}" for sha in superseded
    )
    history = [{"scope": "pr", "evidence": {"kind": "history", "claim": claim}}]

    def write(run: Path) -> None:
        commits = [{"sha": sha, "commit": {"message": MESSAGES[sha]}} for sha in shas]
        disk.write(run / "commits.json", commits)
        disk.write(
            run / "candidates.json", {"post": history if superseded else [], "suppressed": []}
        )

    return checking.reviewed(world, shas[-1], write=write)


def check(
    world: Bench, agent: Agent, pr: dict, crossing: Crossing | None = None, **settings: Any
) -> list:
    section = {"run": "dry", "repos": ["acme/widget"]} | settings
    world.crossing.dismiss = crossing.dismiss if crossing else set()
    world.crossing.fail = crossing.fail if crossing else False
    pipeline = world.rebuild({"commit_messages": section}, agent)
    return commit_messages.run(pipeline, [pr])


def records(world: Bench) -> dict:
    return world.document("commit-messages")


def test_each_commit_is_checked_against_its_own_change_and_only_recorded(world: Bench) -> None:
    agent = Agent({SECOND: [FALSE]})
    check(world, agent, review(world))
    assert [s["commit"] for s in agent.seen] == [
        {"sha": sha, "message": MESSAGES[sha]} for sha in (FIRST, SECOND)
    ]
    assert [(s["diff"], s["tree"].splitlines()[0]) for s in agent.seen] == [
        ("diff of a from p\n", "tree at a"),
        ("diff of b from p\n", "tree at b"),
    ]
    assert records(world)[f"acme/widget@{FIRST}"]["issues"] == []
    [issue] = records(world)[f"acme/widget@{SECOND}"]["issues"]
    assert (issue["quote"], records(world)[f"acme/widget@{SECOND}"]["pr"]) == (FALSE["quote"], 5)


def test_a_subject_is_held_to_the_base_guide(world: Bench) -> None:
    Repository.guide = "Avoid `feat(crap)` boilerplate.\n"
    check(world, Agent(), review(world, (FIRST, SECOND, THIRD)))
    [typed] = records(world)[f"acme/widget@{SECOND}"]["issues"]
    assert (typed["quote"], typed["evidence"]) == (
        "fix(plan): rename Plan to PlanIntent",
        "CONTRIBUTING.md:1",
    )
    assert records(world)[f"acme/widget@{THIRD}"]["issues"] == []


def test_a_commit_checked_at_an_earlier_head_is_not_checked_again(world: Bench) -> None:
    check(world, Agent(), review(world))
    agent = Agent()
    check(world, agent, review(world, (FIRST, SECOND, THIRD)))
    assert [s["commit"]["sha"] for s in agent.seen] == [THIRD]


def test_only_what_the_verifier_and_the_cross_check_confirm_is_kept(world: Bench) -> None:
    crossing = Crossing(dismiss=(WRONG["problem"],))
    agent = Agent({FIRST: [WRONG], SECOND: [FALSE]}, dismiss=(FALSE["problem"],))
    check(world, agent, review(world), crossing)
    [call] = world.crossing.calls
    assert call["prompt"] == prompts.message("comment-commits-crosscheck", bot="reviewer-bot")
    assert call["repo"] == "acme/widget"
    assert [i["problem"] for i in call["offered"]["issues"]] == [WRONG["problem"]]
    assert call["commit"] == {"sha": FIRST, "message": MESSAGES[FIRST]}
    entries = records(world)
    assert (
        entries[f"acme/widget@{FIRST}"]["issues"],
        entries[f"acme/widget@{SECOND}"]["issues"],
    ) == (
        [],
        [],
    )
    assert entries[f"acme/widget@{FIRST}"]["dismissed"][0]["by"] == "codex"
    assert entries[f"acme/widget@{SECOND}"]["dismissed"][0]["problem"] == FALSE["problem"]


def test_when_no_cross_checker_answers_the_commit_is_checked_again_later(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    check(world, Agent({SECOND: [FALSE]}), review(world), Crossing(fail=True))
    assert set(records(world)) == {f"acme/widget@{FIRST}"}
    agent = Agent({SECOND: [FALSE]})
    check(world, agent, review(world))
    assert agent.seen == []
    checking.later(monkeypatch, hours=1)
    check(world, Agent({SECOND: [FALSE]}), review(world))
    assert len(records(world)[f"acme/widget@{SECOND}"]["issues"]) == 1


def test_a_claim_that_does_not_quote_the_message_records_nothing(world: Bench) -> None:
    wrong = dict(FALSE, quote="Removes the scheduler.")
    check(world, Agent({FIRST: [wrong]}), review(world))
    assert set(records(world)) == {f"acme/widget@{SECOND}"}


def test_at_most_per_tick_commits_are_checked(world: Bench) -> None:
    agent = Agent()
    check(world, agent, review(world, (FIRST, SECOND, THIRD)), per_tick=2)
    assert [s["commit"]["sha"] for s in agent.seen] == [FIRST, SECOND]


def test_nothing_runs_where_the_check_does_not_apply(world: Bench) -> None:
    agent = Agent()
    check(world, agent, review(world), repos=["acme/other"])
    check(world, agent, review(world), run="off")
    assert (agent.calls, records(world)) == ([], {})


def test_a_head_not_reviewed_yet_is_left_for_later(world: Bench) -> None:
    pr = review(world)
    agent = Agent()
    check(world, agent, dict(pr, head={"sha": THIRD}))
    assert agent.calls == []


def test_the_check_and_its_verifier_are_bounded_like_other_decisions() -> None:
    assert {"comment-commits", "comment-commits-verify"} <= DECIDING


def test_a_commit_missing_from_the_clone_is_tried_again_later(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    Repository.missing = {FIRST}
    check(world, Agent(), review(world))
    assert set(records(world)) == {f"acme/widget@{SECOND}"}
    Repository.missing = set()
    checking.later(monkeypatch, hours=1)
    check(world, Agent(), review(world))
    assert set(records(world)) == {f"acme/widget@{FIRST}", f"acme/widget@{SECOND}"}


def test_an_older_copy_of_a_commit_that_landed_on_the_base_is_left_to_the_rebase_notice(
    world: Bench,
) -> None:
    agent = Agent()
    check(world, agent, review(world, superseded=(FIRST,)))
    assert [s["commit"]["sha"] for s in agent.seen] == [SECOND]
    assert set(records(world)) == {f"acme/widget@{SECOND}"}


def test_an_ack_waits_for_every_commit_and_open_points_name_what_was_confirmed(
    world: Bench,
) -> None:
    pr = review(world)
    snapshot = Snapshot.from_pr(pr)
    run = Run(Path(world.ctx.ledger.entry(snapshot.key)["run_dir"]), snapshot, "r")
    check(world, Agent({SECOND: [FALSE]}), pr, run="live")
    pipeline = world.pipeline
    assert commit_messages.blocker(pipeline, snapshot, run) is None
    [point] = commit_messages.points(pipeline, snapshot, run)
    assert point["kind"] == "commit-message"
    assert point["body"].startswith(f'The message of {SECOND[:7]} says "No behaviour change."')
    disk.write(world.ctx.store.root / "commit-messages.json", {})
    assert commit_messages.blocker(pipeline, snapshot, run) == "commit messages not checked yet"


def test_a_check_failure_does_not_stop_the_next_commit(world: Bench) -> None:
    class Failing(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            if disk.read(inputs / "commit.json")["sha"] == FIRST:
                raise errors.ContractError("bad reply")
            return super().run(inputs, stage, prompt, validate, **kw)

    check(world, Failing(), review(world))
    assert set(records(world)) == {f"acme/widget@{SECOND}"}


def test_a_failed_commit_waits_but_a_new_head_tries_it_again(world: Bench) -> None:
    class Failing(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            if disk.read(inputs / "commit.json")["sha"] == FIRST:
                self.calls.append("failed")
                raise errors.ContractError("bad reply")
            return super().run(inputs, stage, prompt, validate, **kw)

    agent = Failing()
    check(world, agent, review(world))
    check(world, agent, review(world))
    assert agent.calls.count("failed") == 1
    check(world, agent, review(world, (FIRST, SECOND, THIRD)))
    assert agent.calls.count("failed") == 2


def test_the_tick_deadline_is_not_absorbed(world: Bench) -> None:
    class Late(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            raise errors.Expired("time is up")

    with pytest.raises(errors.Expired):
        check(world, Late(), review(world))


def test_summary_counts_checked_and_contradicted(world: Bench) -> None:
    check(world, Agent({SECOND: [FALSE]}), review(world))
    assert commit_messages.summary(world.ctx.store) == {"checked": 2, "contradicted": 1}


def test_the_deadline_is_not_absorbed_while_reading_the_guide() -> None:
    class Late(Repository):
        def git(self, *args: str) -> str:
            raise errors.Expired("time is up")

    with pytest.raises(errors.Expired):
        commit_messages.guide(Late(Path("."), "acme/widget", None), "f" * 40)


class Forging(Agent):
    """The checker writes into its own workspace before it reports."""

    def __init__(self, found: dict, forge: Any) -> None:
        super().__init__(found)
        self.forge = forge

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        if stage == "comment-commits":
            self.forge(inputs / "repo")
        return super().run(inputs, stage, prompt, validate, **kw)


def created(repo: Path) -> None:
    (repo / "src/forged.rs").write_text("fn plan() { reject_empty() }\n")


def edited(repo: Path) -> None:
    (repo / "src/plan.rs").write_text("tree\nfn plan() {}\nfn reject_empty() {}\n")


@pytest.mark.parametrize(
    ("forge", "evidence"), [(created, "src/forged.rs:1"), (edited, "src/plan.rs:3")]
)
def test_a_line_the_checker_writes_itself_is_no_evidence(
    world: Bench, forge: Any, evidence: str
) -> None:
    agent = Forging({FIRST: [WRONG | {"evidence": evidence}]}, forge)
    check(world, agent, review(world))
    assert agent.calls == ["comment-commits", "comment-commits"]
    assert set(records(world)) == {f"acme/widget@{SECOND}"}


def test_a_line_of_the_commit_holds_whatever_the_checker_writes(world: Bench) -> None:
    check(world, Forging({FIRST: [WRONG]}, created), review(world))
    [issue] = records(world)[f"acme/widget@{FIRST}"]["issues"]
    assert issue["evidence"] == WRONG["evidence"]
