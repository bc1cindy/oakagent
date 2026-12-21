import datetime as dt
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent.basis import disk, errors
from oakagent.checks import claims
from oakagent.feedback import landed
from oakagent.review import context

NOW = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)
STATUS = "<!-- oakagent:status -->\n**Fixed at `abc`**.\n<!-- /oakagent:status -->\n\n"


class Forge:
    def get(self, path: str) -> Any:
        assert path == "/repos/acme/widget/pulls/1"
        return {"merge_commit_sha": "m"}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        return [{"id": 1, "original_commit_id": "c0"}, {"id": 2, "original_commit_id": "c0"}]

    def within(self, deadline: Any) -> "Forge":
        return self


class Clone:
    """A clone whose every commit holds one file."""

    def fetch(self, number: int, refs: tuple[str, ...]) -> None:
        assert (number, refs) == (1, ("m",))

    def snapshot(self, sha: str, destination: Path) -> None:
        assert sha == "m"
        destination.mkdir()
        (destination / "a.rs").write_text("let total = price.checked_mul(count)?;\n")

    def git(self, *args: str) -> str:
        assert args == ("diff", "c0..m", "--", "a.rs")
        return "the change"


class Judge:
    """Answers each finding with the verdict set for it, and keeps what it was shown."""

    def __init__(self, **verdicts: str) -> None:
        self.verdicts = verdicts
        self.shown: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **_: Any):
        self.shown = disk.read(inputs / "findings.json")
        assert not (inputs / "comments.json").exists()
        said = [
            {
                "id": f["id"],
                "verdict": self.verdicts[f["id"].rpartition(":")[2]],
                "evidence": "a.rs:1",
                "reason": "the product is checked",
            }
            for f in self.shown
        ]
        return validate({"verdicts": said}, inputs), None


def label(id: int, **changed: Any) -> dict[str, Any]:
    return {
        "comment_id": id,
        "path": "a.rs",
        "line": 1,
        "comment": {"body": STATUS + "it overflows", "created_at": "2026-12-10T00:00:00Z"},
        "replies": [{"user": "alice", "body": "fixed"}],
        "private": False,
        "settled": {"merged": True, "final": True, "at": "2026-12-11T00:00:00Z"},
    } | changed


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    monkeypatch.setattr(context, "clone", lambda ctx, repo: Clone())
    return checking.bench(tmp_path, monkeypatch, {}, None, github=cast(Any, Forge()))


def read(
    world: Bench, monkeypatch: pytest.MonkeyPatch, judge: Judge, second: str = "confirm", **kw: Any
) -> dict[str, str]:
    def crossed(ctx: Any, inputs: Path, name: str, ids: Any, **_: Any) -> dict[str, Any]:
        assert (inputs / "repo" / "a.rs").is_file()
        return {i: {"id": i, "verdict": second, "reason": "r", "by": "codex"} for i in ids}

    monkeypatch.setattr(claims, "crossed", crossed)
    labels = kw.pop("labels", {"acme/widget#1:c1": label(1), "acme/widget#1:c2": label(2)})
    disk.write(world.ctx.home / "state/eval/auto-labels.json", labels)
    world.rebuild({}, judge)
    return landed.read_landed(world.ctx, kw.pop("limit", 10), NOW)


def test_each_comment_is_judged_once_at_the_commit_that_landed(world, monkeypatch):
    judge = Judge(c1="fixed", c2="present")
    found = read(world, monkeypatch, judge)
    assert found == {"acme/widget#1:c1": "fixed", "acme/widget#1:c2": "present"}
    kept = world.document("eval/landed")["acme/widget#1:c1"]
    assert (kept["commit"], kept["evidence"], kept["crossed"]["by"]) == ("m", "a.rs:1", "codex")
    assert read(world, monkeypatch, judge) == {}


def test_the_judge_sees_neither_replies_nor_the_status_written_above(world, monkeypatch):
    judge = Judge(c1="fixed", c2="fixed")
    read(world, monkeypatch, judge)
    assert [f["body"] for f in judge.shown] == ["it overflows"] * 2
    assert "replies" not in judge.shown[0]


@pytest.mark.parametrize("said", ["fixed", "present"])
def test_a_verdict_the_second_model_does_not_confirm_settles_nothing(world, monkeypatch, said):
    found = read(world, monkeypatch, Judge(c1=said, c2=said), second="dismiss")
    assert set(found.values()) == {"inconclusive"}
    assert world.document("eval/landed")["acme/widget#1:c1"]["read"] == said


def test_a_failed_reading_is_kept_as_failed_and_waits(world, monkeypatch):
    class Down(Judge):
        def run(self, *_: Any, **__: Any):
            raise errors.Error("no model")

    assert set(read(world, monkeypatch, Down()).values()) == {"failed"}
    assert read(world, monkeypatch, Judge(c1="fixed", c2="fixed")) == {}


def test_only_recent_comments_of_merged_pull_requests_are_read_within_the_limit(world, monkeypatch):
    old = {"body": "b", "created_at": "2026-11-01T00:00:00Z"}
    labels = {
        "acme/widget#1:c1": label(1),
        "acme/widget#1:c2": label(2),
        "acme/widget#1:c3": label(3, comment=old),
        "acme/widget#1:c4": label(4, deleted=True),
        "acme/widget#2:c5": label(5, settled={"merged": False}),
    }
    found = read(world, monkeypatch, Judge(c1="fixed", c2="fixed"), labels=labels, limit=1)
    assert list(found) == ["acme/widget#1:c1"]
