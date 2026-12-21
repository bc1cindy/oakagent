"""A command the conversations leave to a live fix is one the fix finds."""

from pathlib import Path

import pytest

import checking
from oakagent.fix import trigger
from oakagent.threads import answers
from threads import test_answers as conversed


@pytest.mark.parametrize("fix", ["live", "dry"])
@pytest.mark.parametrize("where", ["thread", "mention"])
def test_the_fix_finds_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fix: str, where: str
) -> None:
    writer = conversed.Agent({"31": conversed.ANSWER | {"kind": "request"}})
    world = checking.bench(tmp_path, monkeypatch, {}, writer)
    body, at = "@reviewer-bot fix the empty queue", conversed.ago(hours=1)
    if where == "thread":
        conversed.Thread(world)((31, "alice", body, at))
    else:
        conversed.mention(world, 31, "alice", body, at)
        world.github.comments = [
            {"id": 31, "user": {"login": "alice"}, "body": body, "created_at": at}
        ]
    entry = conversed.beside_a_fix(world, monkeypatch, writer, fix)["acme/widget#5:31"]
    assert (entry.get("reason") == answers.COMMANDED) is (fix == "live")
    [(case, outright)] = trigger.candidates(world.ctx.store, "reviewer-bot", {"alice"})
    assert outright and case.id == "31"
