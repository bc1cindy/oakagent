from pathlib import Path
from typing import Any

import pytest
from test_discussions import Agent, Forum, ago, chat, checkout, discussion, said

import checking
from checking import Bench
from oakagent.basis import errors
from oakagent.basis.github import APIError, Delivery
from oakagent.chat import answer, opening
from oakagent.config import Mode
from oakagent.review.context import Context

URL = "https://github.com/acme/widget/discussions/8"
TEXT = "A place to ask about the code.\n"


class Board(Forum):
    """A `Forum` that opens Discussions. With `lost`, GitHub takes a new one and its answer never
    arrives; with `refused`, it answers the mutation with that error instead."""

    def __init__(self) -> None:
        super().__init__()
        self.categories = [{"id": "C_1", "name": "General"}, {"id": "C_2", "name": "Q&A"}]
        self.lost = False
        self.refused: str | None = None

    def post(self, path: str, data: Any) -> Any:
        query = data.get("query", "") if path == "/graphql" else ""
        if "discussionCategories" in query:
            self.queries.append(query)
            categories = {"nodes": self.categories}
            return {"data": {"repository": {"id": "R_1", "discussionCategories": categories}}}
        if "createDiscussion" not in query:
            return super().post(path, data)
        self.queries.append(query)
        if self.refused:
            return {"data": None, "errors": [{"message": self.refused}]}
        self.sent.append((path, data))
        body = data["variables"]["body"]
        self.discussions.append(discussion("reviewer-bot", body, ago()) | {"id": "D_8", "url": URL})
        if self.lost:
            raise APIError("connection reset", delivery=Delivery.UNKNOWN)
        return {
            "data": {"createDiscussion": {"discussion": {"id": "D_8", "number": 8, "url": URL}}}
        }


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setattr(answer, "checkout", checkout)
    return checking.bench(tmp_path, monkeypatch, {}, Agent(), github=Board())


def board(world: Bench) -> Board:
    assert isinstance(world.github, Board)
    return world.github


def context(world: Bench, mode: Mode = Mode.LIVE, **settings: Any) -> Context:
    raw = {
        "github": {"owner": "acme"},
        "opening": {"run": "live", "repo": "acme/widget"} | settings,
    }
    return world.rebuild(raw, mode=mode).ctx


def welcome(ctx: Context, written: str = TEXT, **options: Any) -> dict[str, Any]:
    return opening.open(ctx, "welcome", "Ask the reviewer", written, **options)


@pytest.mark.parametrize(("mode", "run"), [(Mode.DRY, "live"), (Mode.LIVE, "dry")])
def test_dry_records_the_opening_and_asks_github_nothing(
    world: Bench, mode: Mode, run: str
) -> None:
    entry = welcome(context(world, mode, run=run))
    assert (entry["verdict"], entry["url"]) == ("recorded", None)
    assert entry["body"].startswith("A place to ask about the code.\n\n<sub>")
    assert entry["body"].endswith(entry["marker"])
    assert world.document("openings") == {"welcome": entry}
    assert board(world).queries == [] and world.github.sent == []
    shown = opening.shown(entry)
    assert shown.startswith("recorded (dry)\n\nAsk the reviewer\n\n") and entry["body"] in shown


def test_live_opens_it_once_in_the_category(world: Bench) -> None:
    entry = welcome(context(world, category="Q&A"))
    ((_, data),) = world.github.sent
    assert data["variables"] == {
        "repository": "R_1",
        "category": "C_2",
        "title": "Ask the reviewer",
        "body": entry["body"],
    }
    assert (entry["verdict"], entry["id"], entry["number"]) == ("posted", "D_8", 8)
    assert opening.shown(entry) == URL
    assert welcome(context(world)) == entry
    assert welcome(context(world, Mode.DRY)) == entry
    assert len(world.github.sent) == 1
    assert opening.opened(world.ctx.store) == {"D_8"}


def test_a_recorded_opening_is_posted_once_live(world: Bench) -> None:
    welcome(context(world, run="dry"), "An earlier draft.")
    entry = welcome(context(world))
    assert entry["verdict"] == "posted" and entry["body"].startswith("A place")
    assert len(world.github.sent) == 1


def test_a_lost_answer_is_found_by_the_marker(world: Bench) -> None:
    board(world).lost = True
    with pytest.raises(APIError, match="connection reset"):
        welcome(context(world))
    assert world.document("openings")["welcome"]["verdict"] == "sending"
    board(world).discussions.insert(0, discussion("alice", "Something else", ago()))
    entry = welcome(context(world))
    assert (entry["verdict"], entry["id"], entry["url"]) == ("posted", "D_8", URL)
    assert len(world.github.sent) == 1


def test_a_post_that_never_landed_is_sent_again(world: Bench) -> None:
    board(world).refused = "Resource not accessible by integration"
    with pytest.raises(APIError, match=r"failed: Resource not accessible by integration$"):
        welcome(context(world))
    assert world.github.sent == []
    board(world).refused = None
    # Someone else's Discussion that quotes the marker is not the bot's.
    marker = world.document("openings")["welcome"]["marker"]
    board(world).discussions.append(discussion("alice", marker, ago()))
    assert welcome(context(world))["verdict"] == "posted"
    assert len(world.github.sent) == 1


def test_a_missing_category_names_the_ones_there_are(world: Bench) -> None:
    with pytest.raises(
        errors.Error, match=r"no Discussion category 'Welcome'; it has: General, Q&A"
    ):
        welcome(context(world, category="Welcome"))
    assert world.github.sent == [] and world.document("openings") == {}


def test_a_mention_is_refused_unless_allowed(world: Bench) -> None:
    written = "Thanks to @alice for the help."
    for ctx in (context(world), context(world, Mode.DRY)):
        with pytest.raises(errors.Error, match="mentions someone"):
            welcome(ctx, written)
    with pytest.raises(errors.Error, match="mentions someone"):
        opening.open(context(world), "welcome", "For @acme/readers", TEXT)
    assert world.document("openings") == {} and board(world).queries == []
    assert welcome(context(world), "Write to help@example.org.", mentions=False)["url"] == URL


def test_an_allowed_mention_is_posted(world: Bench) -> None:
    entry = welcome(context(world), "Thanks to @alice for the help.", mentions=True)
    assert "@alice" in world.github.sent[0][1]["variables"]["body"]
    assert entry["verdict"] == "posted"


@pytest.mark.parametrize(("title", "written"), [("", TEXT), ("Welcome", " \n"), (" ", "")])
def test_an_empty_title_or_body_is_refused(world: Bench, title: str, written: str) -> None:
    with pytest.raises(errors.Error, match="needs a title and a body"):
        opening.open(context(world), "welcome", title, written)
    assert world.document("openings") == {}


@pytest.mark.parametrize("mode", [Mode.LIVE, Mode.DRY])
def test_a_changed_text_is_reported_and_not_posted(world: Bench, mode: Mode) -> None:
    posted = welcome(context(world))
    with pytest.raises(errors.Error, match=rf"welcome differs from what was posted at {URL}"):
        welcome(context(world, mode), "A different text.")
    with pytest.raises(errors.Error, match="differs"):
        opening.open(context(world, mode), "welcome", "Another title", TEXT)
    assert len(world.github.sent) == 1
    assert world.document("openings") == {"welcome": posted}


def test_another_name_opens_another_discussion(world: Bench) -> None:
    welcome(context(world))
    opening.open(context(world), "news", "News", TEXT)
    assert len(world.github.sent) == 2
    first, second = (data["variables"]["body"] for _, data in world.github.sent)
    assert first.splitlines()[-1] != second.splitlines()[-1]


def test_a_setting_that_is_off_or_names_no_repository_refuses(world: Bench) -> None:
    with pytest.raises(errors.ConfigError, match=r"opening\.run is off"):
        welcome(context(world, run="off"))
    with pytest.raises(errors.ConfigError, match=r"opening\.repo names no repository"):
        welcome(context(world, repo=""))
    assert world.document("openings") == {} and board(world).queries == []


def test_every_trusted_message_in_an_opened_discussion_is_answered(world: Bench) -> None:
    welcome(context(world, category="General"))
    (opened,) = board(world).discussions
    opened["category"] = {"name": "General"}
    comments = (
        said("DC_1", "alice", "Which file is it?", ago(hours=3)),
        said("DC_2", "reviewer-bot", "The one in the sources.", ago(hours=2)),
        said("DC_3", "mallory", "And who are you?", ago(hours=1)),
    )
    opened["comments"] = {"totalCount": 3, "nodes": list(comments)}
    elsewhere = discussion("alice", "No mention here", ago(hours=1), category="General")
    board(world).discussions.append(elsewhere)
    agent = Agent()
    ((key, entry),) = chat(world, agent, categories=[])
    assert key == "acme/widget:discussion:DC_1"
    assert (entry["author"], entry["number"]) == ("alice", 3)
    assert agent.seen[0]["message"]["question"] == "Which file is it?"
    assert chat(world, Agent(), categories=[]) == []
