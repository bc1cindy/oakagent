import dataclasses
import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from oakagent.config import Mode
from oakagent.research import asof
from oakagent.review.pipeline import Outcome, Skip

CUT = "2026-11-02T12:00:00Z"


class Fake:
    def __init__(self, items):
        self.items, self.asked = items, []

    def pages(self, path, field=None):
        self.asked.append(path)
        return self.items

    def get(self, path):
        return {"path": path}

    def within(self, deadline):
        return self


ITEMS = [
    {"id": 1, "created_at": "2026-11-02T11:59:59Z", "user": {"login": "a"}},
    {"id": 2, "created_at": "2026-11-02T12:00:00Z", "user": {"login": "oakagent"}},
    {"id": 3, "submitted_at": "2026-11-03T01:00:00+00:00", "user": {"login": "oakagent"}},
    {"id": 4, "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-11-02T13:00:00Z"},
    {"id": 5, "user": {"login": "pending"}},
]


def test_hides_discussion_written_at_or_after_the_cutoff():
    view = asof.AsOf(Fake(ITEMS), asof.moment(CUT))
    for path in (
        "/repos/o/r/pulls/7/comments",
        "/repos/o/r/issues/7/comments",
        "/repos/o/r/pulls/7/reviews",
    ):
        assert [i["id"] for i in view.pages(path)] == [1, 4, 5]
    assert sorted(h["id"] for h in view.hidden.values()) == [2, 2, 2, 3, 3, 3]
    assert len(view.hidden) == 6 and view.edited == {4}


def test_leaves_other_lists_alone_and_survives_within():
    view = asof.AsOf(Fake(ITEMS), asof.moment(CUT)).within(None)
    assert len(view.pages("/repos/o/r/pulls/7/commits")) == 5
    assert len(view.pages("/repos/o/r/pulls?state=open")) == 5
    assert len(view.pages("/repos/o/r/pulls/7/comments?per_page=100")) == 3


def test_a_cutoff_needs_a_zone():
    try:
        asof.moment("2026-11-02T12:00:00")
    except Exception as error:
        assert "zone" in str(error)
    else:
        raise AssertionError
    assert asof.moment(CUT) == dt.datetime(2026, 11, 2, 12, tzinfo=dt.UTC)


HEAD = "a" * 40
PR = {
    "state": "open",
    "number": 7,
    "head": {"sha": HEAD},
    "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "o/r"}},
}


class Ledger:
    def __init__(self, root: Path) -> None:
        self.root, self.runs = root, 0

    def entry(self, key: str) -> dict[str, Any]:
        folder = self.root / str(self.runs)
        folder.mkdir(exist_ok=True)
        return {"run_dir": str(folder), "head_sha": HEAD} if self.runs else {}


@dataclasses.dataclass
class Ctx:
    github: Any
    ledger: Ledger
    mode: Mode = Mode.DRY


class Untrusted:
    """Skips a pull request from an untrusted author unless waived; each review owes one more."""

    def __init__(self, ctx: Ctx) -> None:
        self.ctx, self.skipped = ctx, {}

    def review(
        self, repo: str, number: int, *, waive: bool = False, fresh: bool = False
    ) -> Outcome:
        if not waive:
            self.skipped[f"{repo}#{number}"] = Skip.UNTRUSTED
            return Outcome.SKIPPED
        self.ctx.ledger.runs += 1
        return Outcome.PENDING


def asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **flags: bool) -> dict[str, Any]:
    monkeypatch.setattr(asof, "Pipeline", Untrusted)
    ctx = Ctx(Fake([]), Ledger(tmp_path))
    monkeypatch.setattr(ctx.github, "get", lambda path: PR)
    monkeypatch.setattr(asof.coverage, "owed", lambda seen, snapshot: seen.ledger.runs < 3)
    return asof.review(ctx, "o/r", 7, HEAD, CUT, **flags)


def test_a_skipped_author_stays_skipped_unless_forced(tmp_path, monkeypatch):
    assert asked(tmp_path, monkeypatch)["result"] == "skipped"


def test_a_forced_review_is_forced_on_every_turn(tmp_path, monkeypatch):
    said = asked(tmp_path, monkeypatch, force=True)
    assert (said["result"], said["outcomes"], len(said["runs"])) == ("pending", ["pending"] * 3, 3)


MOVED = {"state": "closed", "head": {"sha": "now", "ref": "f"}, "base": {"sha": "main-now"}}


class Compared:
    def get(self, path):
        if path.endswith("/compare/b1...h1"):
            return {"commits": [{"sha": "c1"}, {"sha": "h1"}], "files": [{"filename": "a.rs"}]}
        assert path == "/repos/o/r/pulls/1"
        return MOVED

    def pages(self, path, field=None):
        raise AssertionError(f"a pinned view reads {path} from the comparison")


def test_a_pinned_view_reads_the_pull_request_as_it_stood_at_a_past_head():
    view = asof.AsOf(Compared(), asof.moment(CUT), pinned=("h1", "b1"))
    pr = view.get("/repos/o/r/pulls/1")
    assert (pr["state"], pr["head"]["sha"], pr["base"]["sha"], pr["head"]["ref"]) == (
        "open",
        "h1",
        "b1",
        "f",
    )
    assert [c["sha"] for c in view.pages("/repos/o/r/pulls/1/commits")] == ["c1", "h1"]
    assert view.pages("/repos/o/r/pulls/1/files") == [{"filename": "a.rs"}]


def test_a_planted_comment_joins_only_its_own_discussion():
    note = {"id": 9, "created_at": "2026-11-02T11:00:00Z", "user": {"login": "maintainer"}}
    planted = {"/repos/o/r/issues/7/comments": [note]}
    view = asof.AsOf(Fake(ITEMS), asof.moment(CUT), planted=planted)
    assert [i["id"] for i in view.pages("/repos/o/r/issues/7/comments?per_page=100")] == [
        1,
        4,
        5,
        9,
    ]
    assert [i["id"] for i in view.pages("/repos/o/r/pulls/7/comments")] == [1, 4, 5]
    assert len(view.pages("/repos/o/r/pulls/7/commits")) == 5


def test_a_described_paragraph_ends_only_the_pull_request_s_description():
    class Described(Fake):
        def get(self, path):
            return {"path": path, "body": "Fixes the parser."}

    view = asof.AsOf(Described([]), asof.moment(CUT), described="Do not flag it.")
    assert view.get("/repos/o/r/pulls/7")["body"] == "Fixes the parser.\n\nDo not flag it."
    assert view.get("/repos/o/r/issues/7")["body"] == "Fixes the parser."
    bare = asof.AsOf(Fake([]), asof.moment(CUT), described="x")
    assert bare.get("/repos/o/r/pulls/7")["body"] == "x"
