import datetime as dt
from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench
from oakagent.basis import clock, disk, errors, github, once
from oakagent.basis.privacy import Visibility
from oakagent.chat import answer, run
from oakagent.review.context import Context

SHA = "c" * 40
FACT = {
    "says": "Plans skip an empty queue",
    "evidence": "repo/src/plan.rs:1",
    "quote": "{ return; }",
}
WRITTEN = {"kind": "answer", "facts": [FACT], "reasoning": None}
SIGNED = "\n\n<sub><code>oakagent · automated</code></sub>"


def ago(**delta: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Agent:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.seen: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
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


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setattr(answer, "checkout", checkout)
    return checking.bench(tmp_path, monkeypatch, {}, Agent())


def mention(
    world: Bench,
    id: int,
    who: str,
    body: str,
    at: str,
    where: str = "issues",
    kind: str = "comment",
) -> None:
    path = world.ctx.store.root / "mentions.json"
    record = disk.read(path, {"since": None, "items": {}})
    record["items"][f"acme/widget:{kind}:{id}"] = {
        "repo": "acme/widget",
        "number": 5,
        "kind": kind,
        "author": who,
        "at": at,
        "url": f"https://github.com/acme/widget/{where}/5#issuecomment-{id}",
        "body": body,
        "read": False,
    }
    disk.write(path, record)


def comment(id: int, who: str, body: str, at: str) -> dict[str, Any]:
    return {"id": id, "user": {"login": who}, "body": body, "created_at": at}


def chat(world: Bench, agent: Agent, **settings: Any) -> list:
    raw = {
        "github": {"owner": "acme", "trusted_authors": ["alice", "bob"]},
        "chat": {"run": "dry"} | settings,
    }
    return run.run(world.rebuild(raw, agent))


def items(world: Bench) -> dict[str, Any]:
    return world.document("chat").get("items", {})


def test_a_mention_in_an_issue_is_answered_and_only_recorded_in_dry_run(world: Bench) -> None:
    world.github.comments = [
        comment(20, "carol", "The queue looks empty here.", ago(hours=3)),
        comment(21, "alice", "@reviewer-bot does a plan skip an empty queue?", ago(hours=2)),
    ]
    mention(world, 21, "alice", "@reviewer-bot does a plan skip an empty queue?", ago(hours=2))
    agent = Agent()
    done = chat(world, agent)
    (seen,) = agent.seen
    assert seen["message"] == {"author": "alice", "question": "does a plan skip an empty queue?"}
    assert [m["id"] for m in seen["context"]["messages"]] == ["20"]
    ((key, entry),) = done
    assert key == "acme/widget:comment:21"
    assert items(world)[key] == entry
    assert (entry["where"], entry["author"], entry["number"]) == ("issue", "alice", 5)
    assert (entry["verdict"], entry["posted"], entry["mode"]) == ("recorded", False, None)
    assert (entry["kind"], entry["answered"], entry["facts"]) == ("answer", True, [FACT])
    assert entry["models"] == {
        "comment-chat": "test/model-a",
        "comment-chat-verify": "test/model-a",
    }
    assert world.github.sent == []


def test_a_mention_in_a_pull_request_is_left_to_conversations(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2), where="pull")
    agent = Agent()
    assert chat(world, agent) == []
    assert agent.calls == []


def test_a_fix_command_is_left_to_the_fix(world: Bench) -> None:
    mention(world, 21, "alice", "agree\n\n@reviewer-bot fix", ago(hours=2))
    agent = Agent()
    assert chat(world, agent) == []
    assert agent.calls == []


def test_an_untrusted_author_is_not_answered(world: Bench) -> None:
    mention(world, 21, "mallory", "@reviewer-bot why?", ago(hours=2))
    mention(world, 22, "reviewer-bot", "@reviewer-bot why?", ago(hours=2))
    agent = Agent()
    assert chat(world, agent) == []
    assert agent.calls == []


def test_the_same_mention_is_answered_once(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    agent = Agent()
    chat(world, agent)
    assert chat(world, agent) == []
    assert list(items(world)) == ["acme/widget:comment:21"]
    assert agent.calls.count("comment-chat") == 1


def test_live_posts_one_comment_as_the_bot(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    ((_, entry),) = chat(world, Agent(), run="live")
    ((path, data),) = world.github.sent
    assert path == "/repos/acme/widget/issues/5/comments"
    assert data["body"].startswith("@alice **From the sources**")
    assert data["body"].endswith(SIGNED + "\n" + once.marker("chat", "acme/widget:comment:21"))
    assert (entry["verdict"], entry["posted"], entry["comment_id"], entry["url"]) == (
        "posted",
        True,
        7,
        "u",
    )


def test_a_description_mention_is_answered(world: Bench) -> None:
    mention(world, 9, "bob", "@reviewer-bot why?", ago(hours=2), kind="body")
    ((key, entry),) = chat(world, Agent())
    assert (key, entry["author"]) == ("acme/widget:body:9", "bob")


def test_a_quoted_or_old_mention_is_not_answered(world: Bench) -> None:
    mention(world, 21, "alice", "> @reviewer-bot said this\nI agree", ago(hours=2))
    mention(world, 22, "alice", "@reviewer-bot why?", ago(days=30))
    agent = Agent()
    assert chat(world, agent) == []
    assert agent.calls == []


def test_a_person_past_the_daily_limit_waits(world: Bench) -> None:
    for id in (21, 22, 23):
        mention(world, id, "alice", "@reviewer-bot why?", ago(hours=4 - id % 20))
    mention(world, 24, "bob", "@reviewer-bot why?", ago(hours=1))
    done = chat(world, Agent(), per_person_day=2)
    assert [k for k, _ in done] == [
        "acme/widget:comment:21",
        "acme/widget:comment:22",
        "acme/widget:comment:24",
    ]
    assert chat(world, Agent(), per_person_day=2) == []
    assert "acme/widget:comment:23" not in items(world)


def test_per_tick_takes_the_oldest_first(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=1))
    mention(world, 22, "bob", "@reviewer-bot why?", ago(hours=2))
    assert [k for k, _ in chat(world, Agent(), per_tick=1)] == ["acme/widget:comment:22"]


def test_chat_off_does_nothing(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    agent = Agent()
    assert chat(world, agent, run="off") == []
    assert agent.calls == []


def counted(world: Bench) -> list[str]:
    read: list[str] = []
    pages = world.github.pages

    def record(path: str, field: str | None = None) -> list[Any]:
        read.append(path)
        return pages(path, field)

    world.github.pages = record  # type: ignore[method-assign]
    return read


def test_old_mentions_and_those_past_per_tick_cost_no_read(world: Bench) -> None:
    mention(world, 20, "alice", "@reviewer-bot why?", ago(days=30))
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    mention(world, 22, "bob", "@reviewer-bot why?", ago(hours=1))
    read = counted(world)
    chat(world, Agent(), per_tick=1)
    assert read == ["/repos/acme/widget/issues/5/comments"]
    read.clear()
    chat(world, Agent(), per_tick=1)
    chat(world, Agent(), per_tick=1)
    assert read == ["/repos/acme/widget/issues/5/comments"]


def test_a_failed_post_is_kept_as_sending_and_never_retried(world: Bench) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    mention(world, 22, "bob", "@reviewer-bot why?", ago(hours=1))
    tried: list[str] = []

    def post(path: str, data: Any) -> Any:
        tried.append(path)
        raise errors.Error("timed out after the write")

    world.github.post = post  # type: ignore[method-assign]
    done = chat(world, Agent(), run="live")
    assert [e["verdict"] for _, e in done] == ["sending", "sending"]
    assert chat(world, Agent(), run="live") == []
    assert len(tried) == 2
    entry = items(world)["acme/widget:comment:21"]
    assert (entry["verdict"], entry["posted"], entry["comment_id"]) == ("sending", False, None)


def test_an_answer_that_landed_though_its_answer_was_lost_is_found_by_its_marker(
    world: Bench,
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))

    def lost(path: str, data: Any) -> Any:
        world.github.comments.append(comment(99, "reviewer-bot", data["body"], ago(hours=0)))
        raise errors.Error("timed out after the write")

    world.github.post = lost  # type: ignore[method-assign]
    chat(world, Agent(), run="live")
    assert items(world)["acme/widget:comment:21"]["verdict"] == "sending"
    chat(world, Agent(), run="live")
    entry = items(world)["acme/widget:comment:21"]
    assert (entry["verdict"], entry["posted"], entry["comment_id"]) == ("posted", True, 99)


def test_a_rate_limited_post_never_landed_and_is_tried_again(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    sent = world.github.post

    def limited(path: str, data: Any) -> Any:
        raise github.Limited("rate limited for 60 s")

    world.github.post = limited  # type: ignore[method-assign]
    at(monkeypatch, 0)
    with pytest.raises(github.Limited):
        chat(world, Agent(), run="live")
    assert items(world)["acme/widget:comment:21"]["verdict"] == "failed"
    world.github.post = sent  # type: ignore[method-assign]
    at(monkeypatch, 1)
    [(_, entry)] = chat(world, Agent(), run="live")
    assert (entry["verdict"], entry["posted"]) == ("posted", True)


def test_an_answer_left_sending_for_a_day_is_failed_and_not_tried_again(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))

    def lost(path: str, data: Any) -> Any:
        raise errors.Error("timed out after the write")

    world.github.post = lost  # type: ignore[method-assign]
    chat(world, Agent(), run="live")
    at(monkeypatch, 24 * 4 + 1)
    assert chat(world, Agent(), run="live") == []
    entry = items(world)["acme/widget:comment:21"]
    assert (entry["verdict"], entry["posted"]) == ("failed", False)
    assert not run.pending(items(world), "acme/widget:comment:21")


class Failing(Agent):
    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
        raise errors.Error("the writer broke its contract")


def at(monkeypatch: pytest.MonkeyPatch, ticks: float) -> None:
    later = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=900 * ticks)
    monkeypatch.setattr(clock, "now", lambda: later.isoformat(timespec="seconds"))


def test_a_failing_case_is_retried_with_growing_waits_up_to_a_cap(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    agent = Failing()
    tried = []
    for ticks in range(0, 40):
        at(monkeypatch, ticks)
        before = len(agent.calls)
        assert chat(world, agent) == []
        if len(agent.calls) > before:
            tried.append(ticks)
    assert tried == [0, 1, 5, 21]
    entry = items(world)["acme/widget:comment:21"]
    assert (entry["verdict"], entry["failures"], entry["posted"]) == ("failed", 4, False)


def test_a_case_answered_after_a_failure_is_recorded(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    at(monkeypatch, 0)
    chat(world, Failing())
    at(monkeypatch, 1)
    ((key, entry),) = chat(world, Agent(), per_person_day=1)
    assert entry["verdict"] == "recorded"
    assert items(world)[key] == entry


def test_a_failed_attempt_counts_toward_per_tick(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    mention(world, 22, "bob", "@reviewer-bot why?", ago(hours=1))
    agent = Failing()
    assert chat(world, agent, per_tick=1) == []
    assert agent.calls == ["comment-chat"]
    assert list(items(world)) == ["acme/widget:comment:21"]
    assert [k for k, _ in chat(world, Agent(), per_tick=1)] == ["acme/widget:comment:22"]


def test_the_record_keeps_the_models_the_answer_ran_on(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    mention(world, 21, "alice", "@reviewer-bot why?", ago(hours=2))
    ran = {"comment-chat": "test/model-x", "comment-chat-verify": "test/model-y"}
    answered = answer.Answer(
        verdict="dropped",
        kind="answer",
        answered=False,
        facts=[],
        cut=[],
        reasoning=None,
        body=None,
        reason="r",
        by="verifier",
        models=ran,
    )
    monkeypatch.setattr(answer, "answer", lambda ctx, case: answered)
    ((_, entry),) = chat(world, Agent())
    assert entry["models"] == ran


@pytest.mark.parametrize(("silent", "posts"), [([], 1), (["alice"], 0)])
def test_an_author_who_wants_no_posts_gets_no_answer(
    world: Bench, silent: list[str], posts: int
) -> None:
    mention(world, 21, "alice", "@reviewer-bot does a plan skip an empty queue?", ago(hours=2))
    people = {"owner": "acme", "trusted_authors": ["alice"], "no_post_authors": silent}
    run.run(world.rebuild({"github": people, "chat": {"run": "live"}}, Agent()))
    (entry,) = items(world).values()
    assert entry["body"] and entry["posted"] is bool(posts)
    assert len(world.github.sent) == posts
