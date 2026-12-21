import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any, cast

import pytest

import stages
from fake_github import FakeGitHub
from oakagent.basis import disk
from oakagent.basis.github import APIError
from oakagent.config import Mode
from oakagent.runtimes import checked, history

NOW = dt.datetime(2026, 12, 20, 12, tzinfo=dt.UTC)
OLD = "2026-12-10T08:00:00Z"


def comment(id: int, at: str = OLD, login: str = "reviewer-bot", to: int | None = None) -> dict:
    found: dict[str, Any] = {"id": id, "created_at": at, "user": {"login": login}}
    return found | ({"in_reply_to_id": to} if to else {})


class Listing(FakeGitHub):
    """GitHub listing `said` on the lines of every repository."""

    said: tuple[dict, ...] = ()
    merged_at: str | None = None

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == "/repos/acme/widget/pulls?state=open":
            return []
        assert path == "/repos/acme/widget/pulls/comments?since=2026-11-20T12:00:00Z"
        return list(self.said)

    def get(self, path: str) -> Any:
        assert path == "/repos/acme/widget/pulls/5"
        return {"merged_at": self.merged_at}


@pytest.fixture
def home(tmp_path: Path):
    """Returns a context whose GitHub lists the comments given and whose labels hold the others."""

    def build(listed: list[dict], labels: dict[int, list[dict]], **label: Any):
        world = stages.World(tmp_path).context()
        client = Listing(stages.SNAPSHOT, world.identity.login)
        client.said = tuple(listed)
        ctx = dataclasses.replace(world, github=client, mode=Mode.LIVE)
        held = {
            f"acme/widget#5:c{id}": {"comment": {"created_at": OLD}, "replies": replies} | label
            for id, replies in labels.items()
        }
        disk.write(ctx.home / "state/eval/auto-labels.json", held)
        return ctx

    return build


def test_records_that_match_github_are_vouched_for(home):
    said = [comment(1), comment(2, login="alice", to=1), comment(3, login="alice")]
    ctx = home([*said, comment(4, "2026-12-19T08:00:00Z")], {1: [{"created_at": OLD}]})
    found = checked.check(ctx, NOW)
    assert found and (found["comments"], found["missing"], found["extra"]) == (1, [], [])
    shown = checked.latest(ctx.home, NOW)
    assert shown and (shown["differ"], shown["stale"]) == (0, False)
    assert history.history(ctx.home, None, NOW)["checked"] == shown


def test_each_kind_of_difference_is_counted(home):
    listed = [comment(1), comment(2), comment(3, login="alice", to=2)]
    ctx = home(listed, {2: [], 9: []})
    found = checked.check(ctx, NOW)
    assert found and (found["missing"], found["extra"], found["replies"]) == ([1], [9], [2])
    shown = checked.latest(ctx.home, NOW)
    assert shown and shown["differ"] == 3
    assert "3 differ" in checked.said(shown)


def test_a_merge_only_one_side_shows_is_a_difference(home):
    ctx = home([comment(1)], {1: []})
    cast(Listing, ctx.github).merged_at = OLD
    found = checked.check(ctx, NOW)
    assert found and found["merges"] == ["acme/widget#5"]


def test_a_merge_both_sides_show_is_none(home):
    ctx = home([comment(1)], {1: []}, settled={"merged": True, "at": OLD})
    cast(Listing, ctx.github).merged_at = OLD
    found = checked.check(ctx, NOW)
    assert found and found["merges"] == []


def test_a_comment_deleted_on_github_is_no_difference(home):
    found = checked.check(home([], {1: []}, deleted=True), NOW)
    assert found and found["extra"] == []


def test_the_check_runs_once_a_day_and_only_where_the_bot_posts(home):
    ctx = home([comment(1)], {1: []})
    assert checked.check(dataclasses.replace(ctx, mode=Mode.DRY), NOW) is None
    assert checked.latest(ctx.home, NOW) is None
    assert checked.check(ctx, NOW)
    assert checked.check(ctx, NOW + dt.timedelta(hours=23)) is None


def test_a_failed_listing_keeps_the_last_check_until_it_is_stale(home, monkeypatch):
    ctx = home([comment(1)], {1: []})
    checked.check(ctx, NOW)

    def down(*_: Any) -> list[Any]:
        raise APIError("down")

    monkeypatch.setattr(ctx.github, "pages", down)
    later = NOW + dt.timedelta(days=4)
    with pytest.raises(APIError):
        checked.check(ctx, later)
    shown = checked.latest(ctx.home, later)
    assert shown and shown["stale"]
    assert "too long ago" in checked.said(shown)
