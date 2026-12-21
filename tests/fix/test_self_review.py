from pathlib import Path
from typing import Any

import pytest

import world
from oakagent import ledger
from oakagent.review.pipeline import Outcome

BOT = "reviewer-bot"
FORK = {"full_name": f"{BOT}/widget", "owner": {"login": BOT}}


def authored_by_bot(w: world.World, head: dict[str, Any]) -> None:
    """The pull request as the bot opened it: its author, and its head on `head`."""
    served = w.github.get

    def get(path: str) -> Any:
        found = served(path)
        if path.endswith("/pulls/1"):
            found |= {"user": {"login": BOT}, "author_association": "NONE"}
            found["head"] = found["head"] | {"repo": head}
        return found

    w.github.get = get  # type: ignore[method-assign]


def recorded(w: world.World, number: int = 1) -> None:
    with w.ctx.store.document(ledger.FIXES).mutate({}) as fixes:
        fixes["acme/widget#7:55"] = {
            "live": {"action": "open", "repo": "acme/widget", "pr": {"number": number}}
        }


def test_a_pull_request_a_fix_opened_is_reviewed_with_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    authored_by_bot(w, FORK)
    recorded(w)
    assert w.pipeline.review("acme/widget", 1) is Outcome.PUBLISHED
    [review] = w.github.sent
    assert review["event"] == "COMMENT" and review["comments"]


@pytest.mark.parametrize(
    ("head", "number"),
    [(FORK, 2), ({"full_name": "acme/widget", "owner": {"login": "acme"}}, 1)],
)
def test_no_other_pull_request_of_the_bot_is_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: dict[str, Any], number: int
) -> None:
    w = world.build(tmp_path, monkeypatch)
    authored_by_bot(w, head)
    recorded(w, number)
    assert w.pipeline.review("acme/widget", 1) is Outcome.SKIPPED
    assert not w.agent.calls and not w.github.sent
