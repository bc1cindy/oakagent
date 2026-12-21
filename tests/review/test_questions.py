import dataclasses
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent import ledger
from oakagent.basis import disk, errors
from oakagent.config import Mode
from oakagent.feedback import harvest
from oakagent.review import publish, questions
from oakagent.review.context import Context
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

PEOPLE = {"carol": ["carol", "dave"]}


def question(body: str, category: str = "question") -> dict[str, Any]:
    return {"category": category, "body": body}


class API:
    def __init__(self, **found: list[dict[str, Any]]) -> None:
        self.found = found

    def get(self, path: str) -> Any:
        return {"state": "open", "head": {"sha": "h"}}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        return next((v for suffix, v in self.found.items() if path.endswith(suffix)), [])

    def threads(self, repo: str, number: int) -> list[Any]:
        return []


class Place:
    """One home, its configuration, and the forge each call talks to."""

    def __init__(self, world: Bench, ask: dict[str, Any]) -> None:
        self.world = world
        world.rebuild({"ask": ask})

    def ctx(self, api: API | None = None) -> Context:
        return dataclasses.replace(self.world.ctx, github=cast(Any, api or API()))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, None)


@pytest.fixture
def one(world: Bench) -> Place:
    return Place(world, {"people": PEOPLE, "per_week": 1})


# Review questions


def test_every_person_in_the_conversation_can_be_asked(one: Place) -> None:
    pr = {"user": {"login": "bob"}}
    comments = {
        "inline": [{"user": {"login": "dave"}}, {"user": {"login": "reviewer-bot"}}],
        "conversation": [
            {"user": {"login": "alice"}},
            {"user": {"login": "github-actions[bot]", "type": "Bot"}},
        ],
        "reviews": [{"user": None}],
    }
    assert questions.participants(pr, comments, one.world.ctx.config) == ["alice", "bob", "dave"]


def test_someone_not_listed_has_a_weekly_allowance_of_their_own(one: Place) -> None:
    ctx, asking = one.ctx(), {}
    assert publish.may_ask(ctx, question("@bob is this left out on purpose?"), asking)
    assert not publish.may_ask(ctx, question("@bob and this one?"), asking)
    assert publish.may_ask(ctx, question("@carol is this pending?"), asking)


def test_a_question_names_a_participant_and_asks_one_thing() -> None:
    questions.check_review(
        [
            question("@dave is the pointer left for #7, or meant to dangle?"),
            question("Plain finding.", "correctness"),
        ],
        ["dave"],
    )
    for body in ("@dave the pointer dangles.", "@alice is it meant to dangle?"):
        with pytest.raises(errors.ContractError):
            questions.check_review([question(body)], ["dave"])


def test_publication_keeps_questions_within_the_weekly_allowance(one: Place) -> None:
    ctx, asking = one.ctx(), {}
    assert publish.may_ask(ctx, question("@carol is this pending?"), asking)
    # Both logins are one person, so the second question exceeds that person's allowance.
    assert not publish.may_ask(ctx, question("@dave and this one, pending too?"), asking)
    assert not publish.may_ask(ctx, question("is this pending?"), {})


@pytest.mark.parametrize(
    ("body", "plain"),
    [
        ("@carol is the pointer left for #7?", "Is the pointer left for #7?"),
        (
            "the branch drops the checks; should it carry them, @carol?",
            "The branch drops the checks; should it carry them?",
        ),
        ("@carol, @dave: is `Foo` meant to be public?", "Is `Foo` meant to be public?"),
        ("@carol and @dave is it pending?", "Is it pending?"),
    ],
)
def test_a_published_question_names_nobody_and_keeps_whom_it_asks(body: str, plain: str) -> None:
    published = questions.unmentioned(question(body))
    assert published["body"] == plain
    assert published["asks"] == questions.addressed(body)


def test_a_question_published_without_a_mention_still_spends_the_allowance(one: Place) -> None:
    ctx = one.ctx()
    snapshot = Snapshot("acme/widget", 7, "a" * 40, "b" * 40, "main")
    asked = question("@carol is this pending?") | {
        "id": "q",
        "scope": "pr",
        "evidence": {"claim": "pending"},
    }
    run = Run(one.world.root / "run", snapshot, "r")
    survivors, _ = publish.unposted(ctx, run, {"post": [asked]}, [], [], None)
    assert [c["body"] for c in survivors] == ["Is this pending?"]
    ctx.ledger.finish(snapshot, "r", run.root, ledger.Status.PENDING, mode=Mode.LIVE)
    ctx.ledger.published(snapshot, 1, "m", survivors)
    assert not publish.may_ask(ctx, question("@dave is that pending too?"), {})


def test_a_plain_reply_needs_no_reading() -> None:
    for body, verdict in (
        ("@bob LGTM!", "approve"),
        ("yes.", "approve"),
        ("no", "reject"),
        ("hmm, maybe", None),
    ):
        assert questions.plain(body) == verdict


def test_a_stored_rule_question_spends_no_allowance(one: Place) -> None:
    rule_question = {
        "kind": "inclusion",
        "document": "acme-widget/conventions/a.md",
        "persons": ["carol"],
        "repo": "acme/widget",
        "number": 7,
        "posted": True,
        "at": "9999-01-01T00:00:00Z",
    }
    disk.write(one.world.ctx.store.root / "questions.json", [rule_question])
    assert publish.may_ask(one.ctx(), question("@carol is this pending?"), {})


def test_a_reply_to_a_published_question_is_read_as_its_answer(one: Place) -> None:
    asked = {
        "id": 1,
        "body": "Is the pointer left for #7?",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "position": 3,
        "created_at": "2026-09-26T00:00:00Z",
    }
    reply = {
        "id": 2,
        "in_reply_to_id": 1,
        "body": "yes",
        "user": {"login": "carol"},
        "created_at": "2026-09-27T00:00:00Z",
    }
    ctx = one.ctx(API(**{"/pulls/7/comments": [asked, reply]}))
    harvest.harvest(ctx, ["acme/widget#7"])
    entry = one.world.document("eval/auto-labels")["acme/widget#7:c1"]
    assert [r["body"] for r in entry["replies"]] == ["yes"]
    signals = entry["settled"]["signals"]
    assert signals["agreed"] and signals["replied"]
