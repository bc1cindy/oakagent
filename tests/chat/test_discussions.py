import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from test_issues import Failing, at

import checking
from checking import Bench
from oakagent.basis import disk
from oakagent.basis.github import APIError
from oakagent.basis.privacy import Visibility
from oakagent.chat import answer, discussions, run
from oakagent.chat.answer import Case
from oakagent.config import Mode
from oakagent.review.context import Context

SHA = "c" * 40
ASK = "@reviewer-bot"
FACT = {
    "says": "Plans skip an empty queue",
    "evidence": "repo/src/plan.rs:1",
    "quote": "{ return; }",
}
WRITTEN = {"kind": "answer", "facts": [FACT], "reasoning": None}


def ago(**delta: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Agent:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        if stage == "comment-chat":
            self.seen.append(
                {
                    "message": disk.read(inputs / "message.json"),
                    "context": disk.read(inputs / "context.json"),
                }
            )
            return validate(WRITTEN, inputs), inputs
        return validate({"verdict": "post", "reason": "checked"}, inputs), inputs


def checkout(ctx: Context, repo: str, dest: Path) -> tuple[str, Visibility]:
    (dest / "src").mkdir(parents=True)
    (dest / "src/plan.rs").write_text("if queue.is_empty() { return; }\nfn plan() {}\n")
    return SHA, Visibility.PUBLIC


def said(id: str, who: str, body: str, at: str, replies: tuple = ()) -> dict[str, Any]:
    node = {"id": id, "author": {"login": who}, "body": body, "createdAt": at}
    return node | {"replies": {"totalCount": len(replies), "nodes": list(replies)}}


def discussion(
    who: str, body: str, at: str, comments: tuple = (), category: str = "Q&A"
) -> dict[str, Any]:
    return {
        "id": "D_1",
        "number": 3,
        "url": "https://github.com/acme/widget/discussions/3",
        "author": {"login": who},
        "body": body,
        "createdAt": at,
        "updatedAt": max([at, *(c["createdAt"] for c in comments)]),
        "category": {"name": category},
        "comments": {"totalCount": len(comments), "nodes": list(comments)},
    }


class Forum(checking.Forge):
    """One repository whose Discussions GraphQL answers, keyed on the query text."""

    def __init__(self) -> None:
        super().__init__()
        self.discussions: list[dict[str, Any]] = []
        self.queries: list[str] = []
        self.found: Any = {"discussion": {"id": "D_1"}}
        self.added: Any = {"comment": {"id": "DC_9", "url": "u"}}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == "/orgs/acme/repos":
            return [{"full_name": "acme/widget"}]
        return super().pages(path, field)

    def post(self, path: str, data: Any) -> Any:
        if path != "/graphql":
            return super().post(path, data)
        query = data["query"]
        self.queries.append(query)
        if "mutation" in query:
            self.sent.append((path, data))
            return {"data": {"addDiscussionComment": self.added}}
        if "discussion(number" in query:
            return {"data": {"repository": self.found}}
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": self.discussions}
        return {"data": {"repository": {"discussions": page}}}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setattr(answer, "checkout", checkout)
    return checking.bench(tmp_path, monkeypatch, {}, Agent(), github=Forum())


def chat(world: Bench, agent: Agent, mode: Mode | None = None, **settings: Any) -> list:
    raw = {
        "github": {"owner": "acme", "trusted_authors": ["alice", "bob"]},
        "chat": {"run": "dry", "categories": ["Q&A"]} | settings,
    }
    return run.run(world.rebuild(raw, agent, mode))


def context(world: Bench) -> Context:
    raw = {"github": {"owner": "acme"}, "chat": {"categories": ["Q&A"]}}
    return world.rebuild(raw, Agent()).ctx


def forum(world: Bench) -> Forum:
    assert isinstance(world.github, Forum)
    return world.github


def answered(world: Bench, key: str) -> None:
    entry = {"author": "alice", "checked_at": ago(days=3)}
    disk.write(world.ctx.store.root / "chat.json", {"items": {key: entry}})


def test_a_mention_in_a_discussion_is_a_case(world: Bench) -> None:
    forum(world).discussions = [
        discussion(
            "carol",
            "How do plans work?",
            ago(hours=4),
            (said("DC_1", "alice", f"{ASK} does a plan skip an empty queue?", ago(hours=2)),),
        )
    ]
    agent = Agent()
    ((key, entry),) = chat(world, agent)
    assert key == "acme/widget:discussion:DC_1"
    assert (entry["where"], entry["author"], entry["number"]) == ("discussion", "alice", 3)
    (seen,) = agent.seen
    assert seen["message"] == {"author": "alice", "question": "does a plan skip an empty queue?"}
    assert [m["id"] for m in seen["context"]["messages"]] == ["D_1"]
    assert chat(world, Agent()) == []
    assert world.document("chat")["since"]["acme/widget"]


def test_a_follow_up_by_the_same_person_needs_no_new_mention(world: Bench) -> None:
    forum(world).discussions = [
        discussion(
            "alice",
            "@reviewer-bot how do plans work?",
            ago(hours=5),
            (
                said("DC_1", "reviewer-bot", "They skip an empty queue.", ago(hours=4)),
                said("DC_2", "alice", "And a full one?", ago(hours=3)),
            ),
        )
    ]
    answered(world, "acme/widget:discussion:D_1")
    ((key, entry),) = chat(world, Agent())
    assert key == "acme/widget:discussion:DC_2"
    assert entry["author"] == "alice"


def test_a_follow_up_by_someone_else_is_not_answered(world: Bench) -> None:
    forum(world).discussions = [
        discussion(
            "alice",
            "@reviewer-bot how do plans work?",
            ago(hours=5),
            (
                said("DC_1", "reviewer-bot", "They skip an empty queue.", ago(hours=4)),
                said("DC_2", "bob", "And a full one?", ago(hours=3)),
            ),
        )
    ]
    answered(world, "acme/widget:discussion:D_1")
    agent = Agent()
    assert chat(world, agent) == []
    assert agent.seen == []


def test_a_discussion_outside_the_categories_is_ignored(world: Bench) -> None:
    forum(world).discussions = [
        discussion("alice", "@reviewer-bot how?", ago(hours=2), category="Ideas")
    ]
    agent = Agent()
    assert chat(world, agent) == []
    assert chat(world, agent, categories=[]) == []
    assert agent.seen == []


def test_dry_run_records_and_sends_no_mutation(world: Bench) -> None:
    forum(world).discussions = [discussion("alice", "@reviewer-bot how?", ago(hours=2))]
    ((_, entry),) = chat(world, Agent(), mode=Mode.DRY, run="live")
    assert (entry["verdict"], entry["posted"]) == ("recorded", False)
    assert world.github.sent == []
    assert not any("mutation" in q for q in forum(world).queries)


def test_live_replies_under_the_right_comment(world: Bench) -> None:
    forum(world).discussions = [
        discussion(
            "carol",
            "How do plans work?",
            ago(hours=5),
            (
                said(
                    "DC_1",
                    "carol",
                    "Any idea?",
                    ago(hours=4),
                    (said("DC_2", "bob", "@reviewer-bot do they skip?", ago(hours=3)),),
                ),
            ),
        )
    ]
    ((key, entry),) = chat(world, Agent(), run="live")
    assert key == "acme/widget:discussion:DC_2"
    ((path, data),) = world.github.sent
    assert path == "/graphql"
    assert "addDiscussionComment" in data["query"]
    variables = data["variables"]
    assert (variables["discussion"], variables["replyTo"]) == ("D_1", "DC_1")
    assert variables["body"].startswith("@bob **From the sources**")
    assert (entry["verdict"], entry["comment_id"], entry["url"]) == ("posted", "DC_9", "u")


def test_a_case_past_per_tick_is_polled_again(world: Bench) -> None:
    forum(world).discussions = [
        discussion(
            "carol",
            "How do plans work?",
            ago(hours=5),
            (
                said("DC_1", "alice", "@reviewer-bot do they skip?", ago(hours=3)),
                said("DC_2", "bob", "@reviewer-bot do they wait?", ago(hours=2)),
            ),
        )
    ]
    assert [k for k, _ in chat(world, Agent(), per_tick=1)] == ["acme/widget:discussion:DC_1"]
    assert [k for k, _ in chat(world, Agent(), per_tick=1)] == ["acme/widget:discussion:DC_2"]
    assert chat(world, Agent(), per_tick=1) == []


def test_the_newest_comments_are_read_and_a_cap_is_logged_once(
    world: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    busy = discussion(
        "carol",
        "How do plans work?",
        ago(hours=5),
        (
            said("DC_2", "alice", f"{ASK} do they skip?", ago(hours=2)),
            said("DC_1", "carol", "Older", ago(hours=4)),
        ),
    )
    busy["comments"]["totalCount"] = 250
    forum(world).discussions = [busy, busy | {"number": 4}]
    found = discussions.recent(context(world), "acme/widget", ago(days=1))
    (query,) = forum(world).queries
    assert "comments(last:100)" in query and "replies(last:50)" in query
    assert [m["id"] for m in found[0]["comments"]] == ["DC_1", "DC_2"]
    assert capsys.readouterr().err.count("more comments than are read") == 1


def reply_case() -> Case:
    return Case(
        key="acme/widget:discussion:DC_1",
        repo="acme/widget",
        number=3,
        where="discussion",
        author="alice",
        at=ago(hours=1),
        question="q",
        mode=None,
        messages=[],
        reply_to=None,
    )


@pytest.mark.parametrize("broken", ["found", "added"])
def test_an_incomplete_send_answer_is_an_api_error(world: Bench, broken: str) -> None:
    setattr(forum(world), broken, {"discussion": None} if broken == "found" else {})
    with pytest.raises(APIError):
        discussions.send(context(world), reply_case(), "body")


def test_a_failing_case_keeps_its_discussion_in_the_poll_until_it_gives_up(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = ago(hours=3)
    forum(world).discussions = [
        discussion("carol", "How?", ago(hours=5), (said("DC_1", "alice", f"{ASK} why?", asked),))
    ]
    for ticks in (0, 1, 5):
        at(monkeypatch, ticks)
        chat(world, Failing())
        assert world.document("chat")["since"]["acme/widget"] == asked
    at(monkeypatch, 21)
    chat(world, Failing())
    assert world.document("chat")["since"]["acme/widget"] > asked
