import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent.basis import disk, errors, github
from oakagent.feedback import acceptance, replies
from oakagent.feedback import harvest as harvesting
from oakagent.feedback.labels import waiting

KEY = "acme/widget#1"
OPEN = {"state": "open", "head": {"sha": "h"}}


class API:
    """Nothing on the pull request but what a test puts there."""

    def __init__(self, **found: list[dict[str, Any]]) -> None:
        self.found = found
        self.reads = 0
        self.failing: errors.Error | None = None

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if self.failing:
            raise self.failing
        return next((v for suffix, v in self.found.items() if path.endswith(suffix)), [])

    def threads(self, repo: str, number: int) -> list[Any]:
        return []

    def get(self, path: str) -> Any:
        self.reads += 1
        return OPEN


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, None)


def harvest(world: Bench, api: API, **kw: Any) -> dict[str, Any]:
    ctx = dataclasses.replace(world.ctx, github=cast(Any, api))
    return harvesting.harvest(ctx, [KEY], **kw)


def labels(world: Bench) -> dict[str, Any]:
    return world.document("eval/auto-labels")


def write(world: Bench, name: str, value: Any) -> None:
    disk.write(world.ctx.store.root / f"{name}.json", value)


def test_a_typo_review_is_not_followed_as_a_finding(world: Bench) -> None:
    reviews = [
        {
            "id": 8,
            "body": "the branch needs a rebase",
            "user": {"login": "reviewer-bot"},
            "submitted_at": "2026-09-26T00:00:00Z",
        },
        {
            "id": 9,
            "body": "Typos in what this pull request adds (automated):\n<!-- oakagent:typos -->",
            "user": {"login": "reviewer-bot"},
            "submitted_at": "2026-09-26T00:00:00Z",
        },
    ]
    harvest(world, API(**{"/pulls/1/reviews": reviews}))
    assert [k for k in labels(world) if ":r" in k] == [f"{KEY}:r8"]


def test_a_review_body_keeps_its_category_once_its_publication_is_forgotten(world: Bench) -> None:
    review = {
        "id": 8,
        "body": "the branch needs a rebase",
        "user": {"login": "reviewer-bot"},
        "submitted_at": "2026-09-26T00:00:00Z",
    }
    write(world, "eval/auto-labels", {f"{KEY}:r8": {"category": "history"}})
    harvest(world, API(**{"/pulls/1/reviews": [review]}))
    assert labels(world)[f"{KEY}:r8"]["category"] == "history"


def test_an_inline_comment_takes_its_category_from_the_finding_posted_there(world: Bench) -> None:
    finding = {"id": "f", "path": "a.rs", "line": 3, "title": "Off by one", "body": "claim"}
    post = {"key": KEY, "review_id": 7, "comments": [finding | {"category": "correctness"}]}
    write(world, "state", {"reviewed": {}, "publications": [post]})
    comment = {
        "id": 1,
        "pull_request_review_id": 7,
        "body": "**Off by one**\n\nclaim\n\n<sub>oakagent at abc1234</sub>",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "line": None,
        "original_line": 3,
        "created_at": "2026-09-26T00:00:00Z",
    }
    harvest(world, API(**{"/pulls/1/comments": [comment]}))
    assert labels(world)[f"{KEY}:c1"]["category"] == "correctness"


def test_a_bug_in_one_pull_request_s_harvest_is_logged_with_its_traceback(
    world: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    comment = {"id": 1, "body": "claim", "user": {"login": "reviewer-bot"}, "path": "a.rs"}
    status = harvest(world, API(**{"/pulls/1/comments": [comment], "/reactions": [{}]}))
    assert [f["pr"] for f in status["failures"]] == [KEY]
    err = capsys.readouterr().err
    assert f"feedback crashed: {KEY}" in err and "Traceback (most recent call last)" in err


def test_refresh_retains_category_and_human_label_then_tombstones(world: Bench) -> None:
    key = f"{KEY}:c1"
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "created_at": "2026-09-26T00:00:00Z",
    }
    api = API(**{"/pulls/1/comments": [comment]})
    write(world, "eval/auto-labels", {key: {"category": "correctness", "outcome": "ack"}})
    harvest(world, api)
    entry = labels(world)[key]
    assert entry["category"] == "correctness"
    human = {
        "category": "correctness",
        "outcome": "ack",
        "actor": "human",
        "human_reviewed": True,
        "rationale": "checked",
        "source_revision": acceptance.revision(entry),
    }
    assert acceptance.annotate(world.ctx.store, {"entries": {key: human}}) == 1
    harvest(world, api)
    assert labels(world)[key]["outcome"] == "ack"
    assert labels(world)[key]["outcome_src"] == "human"
    before = labels(world)
    api.failing = github.APIError("unavailable")
    assert harvest(world, api)["failures"]
    assert labels(world) == before
    api.failing = None
    api.found = {}
    harvest(world, api)
    entry = labels(world)[key]
    assert entry["deleted"]
    assert entry["comment"]["body"] == "claim"
    assert entry["annotation"]["status"] == "deleted"
    assert acceptance.acceptance_report(world.ctx.store)["comments"][0]["status"] == "deleted"


def test_the_tick_running_out_stops_the_harvest(world: Bench) -> None:
    api = API()
    api.failing = errors.Expired("run deadline exceeded")
    with pytest.raises(errors.Expired):
        harvest(world, api)


def test_a_harvest_the_deadline_cuts_keeps_what_it_read_and_goes_on_next_tick(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = [f"acme/widget#{n}" for n in range(100)]
    read: list[str] = []

    def one(ctx: Any, key: str, *_: Any) -> dict[str, Any]:
        if len(read) == 30:
            raise errors.Expired("run deadline exceeded")
        read.append(key)
        return {key + ":c1": {"x": 1}}

    monkeypatch.setattr(harvesting, "_harvest_one", one)
    for tick in range(4):
        read.clear()
        with pytest.raises(errors.Expired):
            harvesting.harvest(world.ctx, keys)
        assert len(world.document("eval/harvest-seen")) == min(100, 30 * (tick + 1))
        assert not world.document("eval/harvest-status")["completed"]
    assert len(labels(world)) == 100


def test_an_open_pr_unchanged_since_its_last_read_waits_for_the_full_read(world: Bench) -> None:
    api = API()
    harvest(world, api, updated={KEY: "t1"})
    harvest(world, api, updated={KEY: "t1"})
    assert api.reads == 1
    harvest(world, api, updated={KEY: "t2"})
    assert api.reads == 2

    # Reactions and resolved threads leave the PR's own time unchanged; a tick lasts two hours.
    def earlier(minutes: int) -> str:
        return (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes)).isoformat(
            timespec="seconds"
        )

    write(world, "eval/harvest-seen", {KEY: earlier(150)})
    harvest(world, api, updated={KEY: "t2"})
    assert api.reads == 2
    write(world, "eval/harvest-seen", {KEY: earlier(6 * 60 + 1)})
    harvest(world, api, updated={KEY: "t2"})
    assert api.reads == 3
    harvest(world, api)
    assert api.reads == 4


def test_history_notice_is_harvested_and_resolved_when_named_commits_leave(world: Bench) -> None:
    stale = "a" * 7 + "0" * 33
    today = dt.datetime.now(dt.UTC)

    def stamp(days: int) -> str:
        return (today - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    review = {
        "id": 9,
        "body": "I think you meant to rebase onto `main`: this branch carries `aaaaaaa`.\n"
        "<!-- oakagent:review x -->",
        "user": {"login": "reviewer-bot"},
        "submitted_at": stamp(1),
    }
    marker = {"id": 10, "body": "\n<!-- oakagent:review y -->", "user": {"login": "reviewer-bot"}}
    commits = [{"sha": stale, "commit": {"committer": {"date": stamp(2)}}}]
    api = API(**{"/reviews": [review, marker], "/commits": commits})
    harvest(world, api)
    found = labels(world)
    assert f"{KEY}:r10" not in found
    assert found[f"{KEY}:r9"]["observed_outcome"] == "no-signal"
    api.found["/commits"] = [
        {"sha": "c" * 40, "commit": {"committer": {"date": "2026-09-27T00:00:00Z"}}}
    ]
    harvest(world, api)
    entry = labels(world)[f"{KEY}:r9"]
    assert entry["observed_outcome"] == "resolved"
    assert entry["outcome_src"] == "harvest"
    assert f"{KEY}:r9" in acceptance.annotation_template(world.ctx.store)["entries"]


def test_closed_pull_requests_are_harvested_daily_until_they_go_quiet() -> None:
    now = dt.datetime(2026, 9, 28, tzinfo=dt.UTC)
    found = {
        "acme/widget#1:c1": {"updated_at": "2026-09-27T00:00:00+00:00"},
        "acme/widget#2:c2": {"updated_at": "2026-07-01T00:00:00+00:00"},
    }
    assert harvesting.due("acme/widget#1", found, {}, now)
    assert not harvesting.due(
        "acme/widget#1", found, {"acme/widget#1": "2026-09-27T12:00:00+00:00"}, now
    )
    assert not harvesting.due("acme/widget#2", found, {}, now)
    found["acme/widget#2:c2"]["settled"] = {"outcome": "resolved"}
    assert harvesting.due("acme/widget#2", found, {}, now)
    found["acme/widget#2:c2"]["settled"] |= {"signals": {}, "final": True}
    assert not harvesting.due("acme/widget#2", found, {}, now)


def test_a_quiet_pull_request_not_yet_final_waits_for_its_close() -> None:
    now = dt.datetime(2026, 9, 28, tzinfo=dt.UTC)
    settled = {"outcome": "no-signal", "signals": {}, "final": False}
    found = {"acme/widget#2:c2": {"updated_at": "2026-07-01T00:00:00+00:00", "settled": settled}}
    assert not harvesting.due("acme/widget#2", found, {}, now)
    assert waiting("acme/widget#2", found)
    found["acme/widget#2:c2"]["deleted"] = True
    assert not waiting("acme/widget#2", found)


def aged(world: Bench, api: API) -> None:
    """One comment harvested open, then nothing for two months."""
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "position": 1,
        "created_at": "2026-08-01T00:00:00Z",
    }
    api.found["/pulls/1/comments"] = [comment]
    harvest(world, api)
    quiet = labels(world)
    for entry in quiet.values():
        entry["updated_at"] = "2026-08-02T00:00:00+00:00"
    write(world, "eval/auto-labels", quiet)
    write(world, "eval/harvest-seen", {})


def test_a_quiet_open_pull_request_costs_one_state_check_a_week(world: Bench) -> None:
    api = API()
    aged(world, api)
    pages: list[str] = []
    found = api.found
    api.pages = lambda path, field=None: (
        pages.append(path)
        or next(  # type: ignore[method-assign]
            (v for suffix, v in found.items() if path.endswith(suffix)), []
        )
    )
    ctx = dataclasses.replace(world.ctx, github=cast(Any, api))
    reads = api.reads
    harvesting.harvest(ctx, [])
    assert (api.reads - reads, pages) == (1, [])
    harvesting.harvest(ctx, [])
    assert api.reads - reads == 1
    seen = world.document("eval/harvest-seen")
    week = dt.datetime.fromisoformat(seen[KEY]) - dt.timedelta(days=8)
    write(world, "eval/harvest-seen", {KEY: week.isoformat()})
    harvesting.harvest(ctx, [])
    assert (api.reads - reads, pages) == (2, [])


def test_a_pull_request_that_cannot_be_read_waits_a_day(world: Bench) -> None:
    api = API()
    aged(world, api)
    labelled = labels(world)
    for entry in labelled.values():
        entry["updated_at"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    write(world, "eval/auto-labels", labelled)
    api.failing = github.APIError("not found", status=404)
    ctx = dataclasses.replace(world.ctx, github=cast(Any, api))
    assert harvesting.harvest(ctx, [])["failures"]
    assert KEY in world.document("eval/harvest-seen")
    assert not harvesting.harvest(ctx, [])["failures"]


MERGED = {
    "state": "closed",
    "merged_at": "2026-10-01T00:00:00Z",
    "closed_at": "2026-10-01T00:00:00Z",
    "head": {"sha": "h"},
}


def test_only_the_author_and_trusted_people_label_what_became_of_a_comment(world: Bench) -> None:
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "position": 1,
        "created_at": "2026-08-01T00:00:00Z",
    }
    reply = {
        "id": 2,
        "body": "intended",
        "user": {"login": "mallory"},
        "author_association": "NONE",
        "in_reply_to_id": 1,
        "created_at": "2026-08-02T00:00:00Z",
    }
    vote = {"content": "-1", "user": {"login": "mallory"}}
    api = API(**{"/pulls/1/comments": [comment, reply], "/reactions": [vote]})
    harvest(world, api)
    entry = labels(world)[f"{KEY}:c1"]
    # A passer-by's reply and thumbs down leave the comment as unanswered as it was.
    assert (entry["observed_outcome"], entry["down"]) == ("stale-unanswered", 0)
    assert not entry["settled"]["signals"]["objected"]
    assert [r["user"] for r in entry["replies"]] == ["mallory"]
    reply["author_association"] = "MEMBER"
    write(world, "eval/harvest-seen", {})
    harvest(world, api)
    entry = labels(world)[f"{KEY}:c1"]
    assert (entry["observed_outcome"], entry["down"]) == ("pushback", 1)


def test_a_fixed_refusal_settles_a_merged_comment_as_pushback(world: Bench) -> None:
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "position": 1,
        "created_at": "2026-08-01T00:00:00Z",
    }
    reply = {
        "id": 2,
        "body": "Intended, the guard is upstream",
        "user": {"login": "bob"},
        "author_association": "MEMBER",
        "in_reply_to_id": 1,
        "created_at": "2026-08-02T00:00:00Z",
    }
    api = API(**{"/pulls/1/comments": [comment, reply]})
    api.get = lambda path: MERGED  # type: ignore[method-assign]
    harvest(world, api)
    entry = labels(world)[f"{KEY}:c1"]
    settled = entry["settled"]
    assert (entry["observed_grounds"], entry["observed_outcome"]) == ("intended", "pushback")
    # No reader reads a refusal in fixed words, so the comment must not wait for one.
    assert (settled["outcome"], settled["needs_reading"]) == ("pushback", False)
    assert acceptance.final(entry, None) == "pushback"


def test_a_pull_request_merged_after_a_quiet_month_is_settled_once(world: Bench) -> None:
    key = f"{KEY}:c1"
    api = API()
    aged(world, api)
    assert not labels(world)[key]["settled"]["final"]
    [comment] = api.found["/pulls/1/comments"]
    # Merged, it leaves the queue of open pull requests.
    api.get = lambda path: MERGED  # type: ignore[method-assign]
    harvesting.harvest(dataclasses.replace(world.ctx, github=cast(Any, api)), [])
    settled = labels(world)[key]["settled"]
    assert (settled["final"], settled["merged"], settled["outcome"]) == (True, True, "ignored")
    reply = {"id": 2, "body": "no", "user": {"login": "bob"}, "in_reply_to_id": 1}
    api.found["/pulls/1/comments"] = [comment, reply]
    api.found["/reactions"] = [{"content": "-1"}]
    harvest(world, api)
    assert labels(world)[key]["settled"] == settled


def test_edits_keep_their_earlier_revisions() -> None:
    first = harvesting.refresh_entry(
        {}, {"comment": {"body": "before"}}, "2026-09-01T00:00:00+00:00"
    )
    second = harvesting.refresh_entry(
        first, {"comment": {"body": "after"}}, "2026-09-02T00:00:00+00:00"
    )
    third = harvesting.refresh_entry(
        second, {"comment": {"body": "after"}}, "2026-09-03T00:00:00+00:00"
    )
    assert [h["comment"]["body"] for h in third["history"]] == ["before"]
    assert third["comment"]["body"] == "after"


def test_a_growing_thread_keeps_only_what_each_revision_dropped() -> None:
    entry: dict[str, Any] = {}
    comments: list[dict[str, Any]] = []
    for n in range(1, 101):
        comments.append({"id": n, "body": "y" * 400})
        entry = harvesting.refresh_entry(entry, {"sources": list(comments)}, f"t{n}")
    assert "history" not in entry
    comments[0] = {"id": 1, "body": "edited"}
    del comments[1]
    entry = harvesting.refresh_entry(entry, {"sources": list(comments)}, "t101")
    assert [h["sources"] for h in entry["history"]] == [
        [{"id": 1, "body": "y" * 400}, {"id": 2, "body": "y" * 400}]
    ]


def test_upkeep_drops_the_bulk_of_forgotten_pull_requests_feedback(world: Bench) -> None:
    gone, kept = "acme/widget#1", "acme/widget#2"
    comment = {"outcome": "ignored", "history": [{"comment": {}}]}
    write(
        world,
        "eval/auto-labels",
        {
            f"{gone}:c1": comment,
            f"{gone}::_thread": {"sources": []},
            f"{kept}:c1": comment,
            f"{kept}::_thread": {"sources": []},
        },
    )
    write(world, "eval/harvest-seen", {gone: "t", kept: "t", "acme/widget#3": "t"})
    harvesting.forget(world.ctx.store, {kept})
    assert labels(world) == {
        f"{gone}:c1": {"outcome": "ignored"},
        f"{kept}:c1": comment,
        f"{kept}::_thread": {"sources": []},
    }
    assert set(world.document("eval/harvest-seen")) == {gone, kept}
    with world.ctx.store.lock("feedback"):
        harvesting.forget(world.ctx.store, set())
    assert f"{kept}::_thread" in labels(world)


def test_an_edited_human_reply_is_marked_edited() -> None:
    old = harvesting.refresh_entry(
        {}, {"sources": [{"body": "before"}]}, "2026-01-01T00:00:00+00:00"
    )
    new = harvesting.refresh_entry(
        old, {"sources": [{"body": "after"}]}, "2026-09-26T00:00:00+00:00"
    )
    assert new["edited"]
    assert new["updated_at"] == "2026-09-26T00:00:00+00:00"


def test_commits_name_their_author_and_an_agent_s_hand() -> None:
    def commit(message: str, login: str = "a", kind: str = "User") -> dict[str, Any]:
        return {"author": {"login": login, "type": kind}, "commit": {"message": message}}

    assert harvesting.authorship(commit("fix: overflow")) == {
        "login": "a",
        "bot": False,
        "agent_marked": False,
    }
    marked = commit("fix: overflow\n\nCo-Authored-By: Claude <noreply@example.invalid>")
    assert harvesting.authorship(marked)["agent_marked"]
    assert not harvesting.authorship(commit("docs: mention the claude review"))["agent_marked"]
    assert harvesting.authorship(commit("bump", "dependabot[bot]", "Bot"))["bot"]
    assert harvesting.authorship({"commit": {}}) == {
        "login": None,
        "bot": False,
        "agent_marked": False,
    }


class Reader:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.seen: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.seen = disk.read(inputs / "comments.json")
        return validate({"comments": self.answer}, inputs), None


def test_prose_replies_are_read_only_with_the_deciding_words_quoted(world: Bench) -> None:
    def entry(body: str, **settled: Any) -> dict[str, Any]:
        return {
            "comment": {"body": "this overflows"},
            "path": "a.rs",
            "observed_outcome": "no-signal",
            "replies": [
                {"id": 7, "user": "bob", "body": body, "heard": True},
                {"id": 8, "user": "reviewer-bot", "body": "noted"},
            ],
            "settled": {
                "outcome": "no-signal",
                "needs_reading": True,
                "final": True,
                "mark": "m",
                "how": "answered in words; unchanged",
            }
            | settled,
        }

    write(
        world,
        "eval/auto-labels",
        {
            f"{KEY}:c1": entry("false positive, the stub only runs in CI"),
            f"{KEY}:c2": entry("what do you mean?", final=False),
            f"{KEY}:c3": entry("ok", needs_reading=False),
        },
    )

    readers: list[Reader] = []

    def read(answer: dict[str, Any]) -> dict[str, str]:
        readers.append(Reader(answer))
        world.rebuild({}, readers[-1])
        return replies.read_replies(world.ctx)

    unclear = {"verdict": "unclear"}
    with pytest.raises(errors.ContractError):
        read(
            {
                f"{KEY}:c1": {"verdict": "rejects", "reply": 7, "quote": "this is wrong"},
                f"{KEY}:c2": unclear,
            }
        )
    with pytest.raises(errors.ContractError):
        read(
            {
                f"{KEY}:c1": {"verdict": "rejects", "reply": 8, "quote": "noted"},
                f"{KEY}:c2": unclear,
            }
        )
    answer = {
        f"{KEY}:c1": {"verdict": "rejects", "reply": 7, "quote": "false positive"},
        f"{KEY}:c2": unclear,
    }
    assert read(answer) == {f"{KEY}:c1": "pushback", f"{KEY}:c2": "no-signal"}
    assert [[r["id"] for r in c["replies"]] for c in readers[-1].seen] == [[7], [7]]
    found = labels(world)
    one, two = found[f"{KEY}:c1"], found[f"{KEY}:c2"]
    assert (one["observed_outcome"], one["settled"]["read"]["quote"]) == (
        "pushback",
        "false positive",
    )
    assert one["outcome"] == "pushback"
    assert (two["observed_outcome"], two["settled"]["needs_reading"]) == ("no-signal", False)
    assert (one["settled"]["outcome_source"], two["settled"]["outcome_source"]) == (
        "replies",
        "replies",
    )
    assert read(answer) == {}


def test_a_closed_comment_whose_line_changed_is_left_to_the_outcome_reader(world: Bench) -> None:
    changed = {
        "comment": {"body": "this overflows"},
        "path": "a.rs",
        "replies": [{"id": 7, "user": "bob", "body": "hmm"}],
        "settled": {
            "outcome": "no-signal",
            "needs_reading": True,
            "final": True,
            "mark": "m",
            "signals": {"line_changed": True},
        },
    }
    write(world, "eval/auto-labels", {f"{KEY}:c1": changed})
    world.rebuild({}, Reader({f"{KEY}:c1": {"verdict": "unclear"}}))
    assert replies.read_replies(world.ctx) == {}


def test_a_passer_by_s_reply_is_not_read(world: Bench) -> None:
    said = {
        "comment": {"body": "this overflows"},
        "path": "a.rs",
        "observed_outcome": "no-signal",
        "replies": [
            {"id": 7, "user": "passer-by", "body": "false positive", "heard": False},
            {"id": 8, "user": "someone", "body": "this is intended"},
        ],
        "settled": {"outcome": "no-signal", "needs_reading": True, "final": True, "mark": "m"},
    }
    write(world, "eval/auto-labels", {f"{KEY}:c1": said})
    answer = {"verdict": "rejects", "reply": 7, "quote": "false positive"}
    world.rebuild({}, Reader({f"{KEY}:c1": answer}))
    assert replies.read_replies(world.ctx) == {}
    assert labels(world)[f"{KEY}:c1"]["observed_outcome"] == "no-signal"


def test_a_fixed_refusal_is_not_read_again(world: Bench) -> None:
    refused = {
        "comment": {"body": "this overflows"},
        "path": "a.rs",
        "observed_outcome": "pushback",
        "observed_grounds": "intended",
        "replies": [{"id": 7, "user": "bob", "body": "intended, the guard is upstream"}],
        "settled": {"outcome": "no-signal", "needs_reading": True, "final": True, "mark": "m"},
    }
    write(world, "eval/auto-labels", {f"{KEY}:c1": refused})
    reader = Reader({f"{KEY}:c1": {"verdict": "accepts", "reply": 7, "quote": "intended"}})
    world.rebuild({}, reader)
    assert replies.read_replies(world.ctx) == {}
    assert labels(world)[f"{KEY}:c1"]["observed_outcome"] == "pushback"


def test_a_deleted_account_does_not_break_harvest(world: Bench) -> None:
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "created_at": "2026-09-26T00:00:00Z",
    }
    reply = {
        "id": 2,
        "body": "thanks",
        "user": None,
        "path": "a.rs",
        "in_reply_to_id": 1,
        "created_at": "2026-09-26T01:00:00Z",
    }
    api = API(
        **{
            "/pulls/1/comments": [comment, reply],
            "/issues/1/comments": [{"id": 3, "body": "x", "user": None}],
        }
    )
    assert harvest(world, api)["failures"] == []
    assert labels(world)[f"{KEY}:c1"]["replies"][0]["user"] is None


def test_a_closed_pull_request_settles_what_became_of_each_comment() -> None:
    pr = {
        "merged_at": "2026-10-01T00:00:00Z",
        "closed_at": "2026-10-01T00:00:00Z",
        "head": {"sha": "h"},
        "state": "closed",
    }

    def base(**extra: Any) -> dict[str, Any]:
        found = {"path": "a.rs", "thread_resolved": False, "replies": [], "up": 0, "down": 0}
        return found | {"commits_after": []} | extra

    def raw(position: int | None = 5, line: int = 2) -> dict[str, Any]:
        return {"position": position, "original_commit_id": "c0", "original_line": line}

    was = "fn f() {\n    let total = price * count;\n}\n"

    def at(now: str | None) -> Any:
        return lambda path, ref: was if ref == "c0" else now

    there = at(was)
    cases = [
        (base(), raw(), at("let total = checked(price, count);\n"), "no-signal", True),
        (base(), raw(), at(None), "no-signal", True),
        (
            base(
                thread_resolved=True,
                replies=[{"body": "false positive, needs rebase", "user": "bob"}],
            ),
            raw(),
            there,
            "no-signal",
            True,
        ),
        (base(thread_resolved=True), raw(), there, "no-signal", True),
        (base(replies=[{"body": "no"}]), raw(), there, "pushback", False),
        (base(up=1), raw(), there, "ack", False),
        (base(replies=[{"body": "this is deliberate for now"}]), raw(), there, "no-signal", True),
        (base(commits_after=[{"files": ["a.rs"]}]), raw(), there, "no-signal", True),
        (base(), raw(position=None), there, "no-signal", True),
        (base(), raw(line=3), at("x\n"), "ignored", False),
        (base(), raw(), there, "ignored", False),
    ]
    for entry, comment, content, outcome, reading in cases:
        found = harvesting.settle(entry, comment, pr, content, bot="reviewer-bot")
        assert (found["outcome"], found["needs_reading"], found["merged"]) == (
            outcome,
            reading,
            True,
        )
    closed = harvesting.settle(base(), raw(), dict(pr, merged_at=None), there, bot="reviewer-bot")
    assert (closed["outcome"], closed["merged"], closed["final"]) == ("no-signal", False, True)
    still = harvesting.settle(base(), raw(), OPEN, there, bot="reviewer-bot")
    assert (still["outcome"], still["final"], still["how"]) == (
        "no-signal",
        False,
        "unchanged so far, with no reply",
    )
    resolved = harvesting.settle(base(thread_resolved=True), raw(), OPEN, there, bot="reviewer-bot")
    assert (resolved["outcome"], resolved["needs_reading"]) == ("no-signal", True)


def test_the_bot_s_own_reply_says_nothing_about_its_comment() -> None:
    entry = {
        "path": "a.rs",
        "thread_resolved": True,
        "replies": [{"body": "no", "user": "reviewer-bot"}],
        "up": 0,
        "down": 0,
        "commits_after": [],
    }
    found = harvesting.settle(
        entry, {"position": 5}, OPEN, lambda path, ref: None, bot="reviewer-bot"
    )
    assert (found["outcome"], found["signals"]["replied"]) == ("no-signal", False)
    assert found["needs_reading"]


def test_settle_records_its_signals_and_interpretation() -> None:
    pr = {"merged_at": "2026-10-01T00:00:00Z", "head": {"sha": "h"}, "state": "closed"}
    entry = {
        "path": "a.rs",
        "thread_resolved": False,
        "replies": [],
        "up": 0,
        "down": 0,
        "commits_after": [],
    }
    raw = {"position": 5, "original_commit_id": "c0", "original_line": 1}
    was = "let total = price * count;\n"
    found = harvesting.settle(
        entry, raw, pr, lambda path, ref: was if ref == "c0" else "other\n", bot="reviewer-bot"
    )
    assert found["signals"] == {
        "line_changed": True,
        "thread_resolved": False,
        "resolved_by_heard": False,
        "objected": False,
        "agreed": False,
        "replied": False,
        "file_changed_after": False,
        "merged": True,
        "final": True,
    }
    assert (found["interpretation"], found["outcome_source"]) == ("words-first-v2", "signals")
    assert (found["outcome"], found["needs_reading"]) == ("no-signal", True)


def test_an_entry_settled_before_signals_is_settled_again(world: Bench) -> None:
    key = f"{KEY}:c1"
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "created_at": "2026-09-26T00:00:00Z",
    }
    api = API(**{"/pulls/1/comments": [comment]})
    harvest(world, api)
    stored = labels(world)
    assert "signals" in stored[key]["settled"]
    old = {
        k: v for k, v in stored[key]["settled"].items() if k not in ("signals", "interpretation")
    }
    write(
        world, "eval/auto-labels", {key: stored[key] | {"settled": old | {"outcome": "resolved"}}}
    )
    harvest(world, api)
    settled = labels(world)[key]["settled"]
    assert settled["interpretation"] == "words-first-v2"
    assert settled["outcome"] == "no-signal"


class Resolved(API):
    """Alice's pull request, whose one thread `resolver` resolved."""

    def __init__(self, resolver: str, **found: list[dict[str, Any]]) -> None:
        super().__init__(**found)
        self.resolver = resolver

    def threads(self, repo: str, number: int) -> list[Any]:
        first = {"nodes": [{"databaseId": 1}]}
        return [{"isResolved": True, "resolvedBy": {"login": self.resolver}, "comments": first}]

    def get(self, path: str) -> Any:
        self.reads += 1
        return OPEN | {"user": {"login": "alice"}}


def test_a_thread_resolved_by_the_author_counts_and_one_resolved_by_anyone_else_waits(
    world: Bench,
) -> None:
    comment = {
        "id": 1,
        "body": "claim",
        "user": {"login": "reviewer-bot"},
        "path": "a.rs",
        "position": 1,
        "created_at": "2026-08-01T00:00:00Z",
    }
    for resolver, outcome in (
        ("mallory", "no-signal"),
        ("reviewer-bot", "no-signal"),
        ("alice", "resolved"),
    ):
        write(world, "eval/harvest-seen", {})
        harvest(world, Resolved(resolver, **{"/pulls/1/comments": [comment]}))
        entry = labels(world)[f"{KEY}:c1"]
        assert entry["thread_resolved"]
        assert (entry["observed_outcome"], entry["settled"]["outcome"]) == (outcome, outcome)
        assert entry["settled"]["needs_reading"] is (outcome != "resolved")


def test_derive_outcome_no_longer_short_circuits_a_resolved_thread() -> None:
    entry = {
        "thread_resolved": True,
        "path": "a.rs",
        "replies": [],
        "comment": {"created_at": "2026-01-01T00:00:00Z"},
    }
    current = dt.datetime(2026, 9, 26, tzinfo=dt.UTC)
    assert harvesting.derive_outcome(entry, [], current, bot="oak[bot]") == "no-signal"


def test_touch_is_scoped_to_actual_comment_path() -> None:
    entry = {
        "thread_resolved": False,
        "path": "a.rs",
        "replies": [],
        "comment": {"created_at": "2026-01-01T00:00:00Z"},
    }
    current = dt.datetime(2026, 9, 26, tzinfo=dt.UTC)
    assert (
        harvesting.derive_outcome(entry, [{"files": ["a.rs"]}], current, bot="oak[bot]")
        == "no-signal"
    )
    assert (
        harvesting.derive_outcome(entry, [{"files": ["other.rs"]}], current, bot="oak[bot]")
        == "stale-unanswered"
    )


@pytest.mark.parametrize("private", [False, True])
def test_a_harvested_comment_keeps_its_repository_s_visibility(world: Bench, private) -> None:
    comment = {"id": 1, "body": "claim", "user": {"login": "reviewer-bot"}, "path": "a.rs"}
    api = API(**{"/pulls/1/comments": [comment]})
    api.get = lambda path: OPEN | {"base": {"repo": {"private": private}}}  # type: ignore[method-assign]
    harvest(world, api)
    entry = labels(world)[f"{KEY}:c1"]
    assert entry["private"] is private
    harvest(world, api)
    assert "edited" not in labels(world)[f"{KEY}:c1"]


def refused(*replies: tuple[str, str]) -> dict[str, Any]:
    return {
        "thread_resolved": False,
        "path": "a.rs",
        "comment": {"created_at": "2026-01-01T00:00:00Z"},
        "replies": [
            {"user": user, "body": body, "created_at": f"2026-01-02T00:0{i}:00Z"}
            for i, (user, body) in enumerate(replies)
        ],
    }


CURRENT = dt.datetime(2026, 1, 3, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("phrase", "grounds"),
    list(harvesting.REFUSALS.items()),
)
def test_a_fixed_phrase_reads_as_pushback(phrase: str, grounds: Any) -> None:
    entry = refused(("dev", f"> **{phrase.upper()}**, see #12"))
    assert harvesting.derive_outcome(entry, [], CURRENT, bot="oak[bot]") == "pushback"
    assert harvesting.refusal(entry, bot="oak[bot]") is grounds


def test_a_fixed_phrase_counts_only_at_the_start() -> None:
    for body in ("intendedly so", "this is intended", "not neededly", "ok, by design"):
        entry = refused(("dev", body))
        assert harvesting.refusal(entry, bot="oak[bot]") is None
        assert harvesting.derive_outcome(entry, [], CURRENT, bot="oak[bot]") == "no-signal"
    assert harvesting.refusal(refused(("dev", "doesn\u2019t matter")), bot="b") is not None


def test_a_phrase_that_goes_on_with_to_is_no_refusal() -> None:
    for body in ("Intended to fix this, thanks", "intended\nto be fixed in the next push"):
        assert harvesting.refusal(refused(("dev", body)), bot="b") is None
    assert harvesting.refusal(refused(("dev", "intended, too")), bot="b") is not None


def test_the_bots_own_reply_is_not_a_refusal() -> None:
    entry = refused(("oak[bot]", "intended"))
    assert harvesting.refusal(entry, bot="oak[bot]") is None


def test_the_first_refusal_in_time_order_decides() -> None:
    entry = refused(("dev", "out of scope"), ("other", "intended"))
    entry["replies"].reverse()
    assert harvesting.refusal(entry, bot="oak[bot]") is harvesting.REFUSALS["out of scope"]


def test_the_bots_reply_does_not_make_derive_outcome_pushback() -> None:
    entry = refused(("oak[bot]", "intended"))
    assert harvesting.derive_outcome(entry, [], CURRENT, bot="oak[bot]") == "no-signal"


def test_an_undated_reply_does_not_win_a_tie() -> None:
    entry = refused(("dev", "intended"))
    entry["replies"].insert(0, {"user": "other", "body": "out of scope"})
    assert harvesting.refusal(entry, bot="oak[bot]") is harvesting.REFUSALS["intended"]


def test_there_are_six_fixed_refusals() -> None:
    assert len(harvesting.REFUSALS) == 6
    assert harvesting.refusal(refused(("dev", "Follow up: fixed in abc123")), bot="b") is None
