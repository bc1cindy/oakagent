from pathlib import Path
from typing import Any

import pytest
from test_issues import Agent, ago, chat, checkout, items, mention

import checking
from checking import Bench
from oakagent.chat import answer, discussions, mode
from oakagent.config import ChatMode
from oakagent.review.context import Context

MODES = {"other": ChatMode("test/model-c")}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setattr(answer, "checkout", checkout)
    return checking.bench(tmp_path, monkeypatch, {}, Agent())


def test_a_known_command_picks_its_mode() -> None:
    assert mode("/other why?", MODES) == ("other", "why?")
    assert mode("/other", MODES) == ("other", "")
    assert mode("/other\nwhy?", MODES) == ("other", "why?")
    assert mode("", MODES) == (None, "")


def test_an_unknown_command_stays_in_the_question() -> None:
    assert mode("/whatever why?", MODES) == (None, "/whatever why?")
    assert mode("why /other?", MODES) == (None, "why /other?")
    assert mode("/others why?", MODES) == (None, "/others why?")
    assert mode("/other why?", {}) == (None, "/other why?")


def test_the_record_keeps_the_mode_and_models(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Context, "agent_for", lambda self, m, stages: self.agent)
    mention(world, 21, "alice", "@reviewer-bot /other why?", ago(hours=2))
    agent = Agent()
    modes = {"other": {"model": "test/model-c"}}
    ((_, entry),) = chat(world, agent, modes=modes)
    assert entry["mode"] == "other"
    assert entry["models"] == {
        "comment-chat": "test/model-c",
        "comment-chat-verify": "test/model-a",
    }
    assert agent.seen[0]["message"]["question"] == "why?"
    assert items(world)["acme/widget:comment:21"]["mode"] == "other"


def test_an_unknown_command_is_answered_with_the_default_mode(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot /whatever why?", ago(hours=2))
    agent = Agent()
    ((_, entry),) = chat(world, agent, modes={"other": {"model": "test/model-c"}})
    assert entry["mode"] is None
    assert agent.seen[0]["message"]["question"] == "/whatever why?"


def test_a_discussion_follow_up_picks_a_mode_from_its_first_word(world: Bench) -> None:
    def message(id: str, body: str, at: str) -> dict[str, Any]:
        return {"id": id, "author": "alice", "body": body, "createdAt": at, "replyTo": None}

    item = message("D_1", "Hi", ago(hours=4)) | {"repo": "acme/widget", "number": 3}
    item["author"] = "carol"
    item["comments"] = [
        message("C1", "@reviewer-bot /other why?", ago(hours=3)),
        message("C2", "/other and then?", ago(hours=1)),
        message("C3", "/whatever and then?", ago(minutes=30)),
    ]
    raw = {
        "github": {"owner": "acme", "trusted_authors": ["alice"]},
        "chat": {"modes": {"other": {"model": "test/model-c"}}},
    }
    ctx = world.rebuild(raw, Agent()).ctx
    found = discussions.cases(ctx, [item], {"alice"}, set())
    assert [(c["mode"], c["question"]) for c in found] == [
        ("other", "why?"),
        ("other", "and then?"),
        (None, "/whatever and then?"),
    ]
