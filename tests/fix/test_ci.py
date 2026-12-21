import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from oakagent import config
from oakagent.basis import clock, github, identity, store
from oakagent.config import Mode
from oakagent.fix import ci, live, trigger
from oakagent.ledger import FIXES

BOT = "reviewer-bot"
REPO = "acme/widget"
SHA = "c0ffee" + "0" * 34
NAME = f"{REPO}#1 comment 9"
SETTINGS: dict[str, Any] = {
    "identity": {"login": BOT},
    "github": {"owner": "acme", "trusted_authors": ["maintainer"]},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
    "fix": {"run": "live"},
}
DENIED = "could not post the comment; the token needs pull-requests: write"


class Checks:
    """GitHub as the watch sees it: the pull request's head, the check runs on a commit, their
    annotations and the comments posted."""

    def __init__(self, runs: list[dict[str, Any]], head: str = SHA) -> None:
        self.head = head
        self.runs = runs
        self.annotations: dict[int, list[dict[str, Any]]] = {}
        self.comments: list[dict[str, Any]] = []
        self.refuse = False

    def get(self, path: str) -> Any:
        if path == "/user":
            return {"login": BOT}
        assert path == f"/repos/{REPO}/pulls/1"
        return {"head": {"sha": self.head}}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path == f"/repos/{REPO}/commits/{SHA}/check-runs":
            assert field == "check_runs"
            return self.runs
        if path.endswith("/annotations"):
            return self.annotations.get(int(path.split("/")[-2]), [])
        if path == f"/repos/{REPO}/issues/1/comments":
            return self.comments
        return []

    def post(self, path: str, data: Any) -> Any:
        if self.refuse:
            raise github.APIError("forbidden", delivery=github.Delivery.REJECTED)
        made = {"id": len(self.comments), "body": data["body"], "user": {"login": BOT}}
        self.comments.append(made)
        return made

    def within(self, deadline: Any) -> "Checks":
        return self


def run(id: int, name: str, conclusion: str | None, status: str = "completed") -> dict[str, Any]:
    return {
        "id": id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "output": {"title": f"{name} title"},
    }


def setup(tmp_path: Path, hub: Checks, pushed: str | None = None) -> tuple[Any, Any]:
    ctx = SimpleNamespace(
        home=tmp_path,
        config=config.parse(SETTINGS),
        store=store.Disk(tmp_path / "state"),
        github=hub,
        identity=identity.Token(BOT, "secret"),
        deadline=None,
        mode=Mode.LIVE,
    )
    step = {
        "state": live.DONE,
        "action": live.AMEND,
        "repo": REPO,
        "number": 1,
        "at": clock.now(),
        "pushed": SHA,
        "pushed_at": pushed or clock.now(),
    }
    document = ctx.store.document(FIXES)
    with document.mutate({}) as record:
        record[NAME] = {"live": step}
    return ctx, document


def checks(document: Any) -> dict[str, Any]:
    return document.read({})[NAME]["live"].get("checks", {})


def test_a_failed_check_is_said_once_with_what_it_reported(tmp_path: Path) -> None:
    hub = Checks([run(1, "checks", "success"), run(2, "range-diff", "failure")])
    hub.annotations[2] = [
        {"annotation_level": "failure", "message": DENIED},
        {"annotation_level": "warning", "message": "slow"},
    ]
    ctx, document = setup(tmp_path, hub)
    ci.watch(ctx, document, NAME)
    [said] = hub.comments
    assert f"`{SHA[:7]}`" in said["body"]
    assert f"- `range-diff`: {DENIED}" in said["body"]
    assert "checks`" not in said["body"] and "slow" not in said["body"]
    assert checks(document)["state"] == ci.FAILING
    assert not ci.watched(document.read({})[NAME])
    ci.watch(ctx, document, NAME)
    assert len(hub.comments) == 1


def test_a_run_without_annotations_reports_its_title(tmp_path: Path) -> None:
    hub = Checks([run(3, "build", "timed_out")])
    ctx, document = setup(tmp_path, hub)
    ci.watch(ctx, document, NAME)
    assert "- `build`: build title" in hub.comments[0]["body"]


def test_checks_still_running_are_watched_again(tmp_path: Path) -> None:
    hub = Checks([run(1, "checks", None, status="in_progress")])
    ctx, document = setup(tmp_path, hub)
    ci.watch(ctx, document, NAME)
    assert "state" not in checks(document) and ci.watched(document.read({})[NAME])
    hub.runs = [run(1, "checks", "success")]
    ci.watch(ctx, document, NAME)
    assert checks(document)["state"] == ci.PASSED and not hub.comments
    assert not ci.watched(document.read({})[NAME])


def test_checks_that_never_end_are_let_go(tmp_path: Path) -> None:
    long_ago = dt.datetime.fromisoformat(clock.now()) - ci.WATCH - dt.timedelta(minutes=1)
    hub = Checks([])
    ctx, document = setup(tmp_path, hub, pushed=long_ago.isoformat())
    ci.watch(ctx, document, NAME)
    assert checks(document)["state"] == ci.UNFINISHED and not hub.comments


def test_a_commit_pushed_over_is_not_reported(tmp_path: Path) -> None:
    hub = Checks([run(2, "range-diff", "failure")], head="f" * 40)
    ctx, document = setup(tmp_path, hub)
    ci.watch(ctx, document, NAME)
    assert checks(document)["state"] == ci.SUPERSEDED and not hub.comments


def test_a_notice_github_refuses_is_not_tried_again(tmp_path: Path) -> None:
    hub = Checks([run(2, "range-diff", "failure")])
    hub.refuse = True
    ctx, document = setup(tmp_path, hub)
    ci.watch(ctx, document, NAME)
    assert checks(document)["sent"] is None
    assert not ci.watched(document.read({})[NAME])


def test_a_fix_tick_watches_the_checks_of_what_it_pushed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = Checks([run(2, "range-diff", "failure")])
    ctx, _ = setup(tmp_path, hub)
    trigger.pending(SimpleNamespace(ctx=ctx))
    assert len(hub.comments) == 1


def test_checks_github_never_gives_are_let_go(tmp_path: Path) -> None:
    def lost(path: str) -> Any:
        raise github.APIError("not found", status=404)

    hub = Checks([])
    hub.get = lost  # type: ignore[method-assign]
    ctx, document = setup(tmp_path, hub)
    with pytest.raises(github.APIError):
        ci.watch(ctx, document, NAME)
    long_ago = dt.datetime.fromisoformat(clock.now()) - ci.WATCH - dt.timedelta(minutes=1)
    with document.mutate({}) as record:
        record[NAME]["live"]["pushed_at"] = long_ago.isoformat()
    ci.watch(ctx, document, NAME)
    assert checks(document)["state"] == ci.UNFINISHED
