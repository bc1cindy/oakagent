import subprocess
from pathlib import Path
from typing import Any

import pytest

import world as worlds
from oakagent.basis import disk, errors, store
from oakagent.checks import acks
from oakagent.review import recheck, refuted
from oakagent.snapshot import Snapshot
from stages import dismiss


class Local:
    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, body in files.items():
            (self.root / name).write_text(body)
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
        return self.git("rev-parse", "HEAD")


CLAIM = "`parse` drops the trailing `checksum` byte, so `decode` reads past the frame"


def review(*posts: dict) -> dict:
    return {"pr": {}, "post": list(posts), "suppressed": []}


def test_a_claim_refuted_on_an_unchanged_file_is_not_weighed_again(tmp_path: Path) -> None:
    git = Local(tmp_path / "repo")
    git.root.mkdir()
    git.git("init", "-q")
    first = git.commit({"a.rs": "fn parse() {}\n", "b.rs": "fn other() {}\n"})
    held = store.Disk(tmp_path / "state")
    candidate = {"id": "1", "path": "a.rs", "line": 1, "body": CLAIM}
    final = {
        "pr": {},
        "post": [],
        "suppressed": [
            {
                "id": "1",
                "finding": CLAIM,
                "cause": "refuted",
                "reason": "the length check covers it",
            },
            {"id": "2", "finding": "cosmetic", "cause": "not_actionable", "reason": "style"},
        ],
    }
    refuted.remember(
        held, Snapshot("o/r", 1, first, "b", "main"), review(candidate), final, tmp_path
    )

    second = git.commit({"b.rs": "fn other() { 1 }\n"})
    again = {**candidate, "id": "9"}
    screened = refuted.screen(held, Snapshot("o/r", 1, second, "b", "main"), review(again), git)
    assert screened["post"] == []
    assert screened["suppressed"][0]["id"] == "9"
    assert "the length check covers it" in screened["suppressed"][0]["reason"]

    third = git.commit({"a.rs": "fn parse() { check() }\n"})
    screened = refuted.screen(held, Snapshot("o/r", 1, third, "b", "main"), review(again), git)
    assert screened["post"] == [again]
    assert held.document(refuted.DOCUMENT).read({})["o/r#1"] == []


def confirming(work: Path, prompt: str) -> Any:
    found = disk.read(work / "findings.json")
    real = {"verdict": "confirm", "reason": "real", "evidence": "a.rs:1"}
    return {"verdicts": [{"id": f["id"]} | real for f in found]}


def failing(work: Path, prompt: str) -> Any:
    raise errors.ProviderError("rate limited")


@pytest.mark.parametrize("code", ["intended", "false"])
@pytest.mark.parametrize("judge", [confirming, failing])
def test_a_push_to_another_file_clears_no_hold_of_the_blind_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, judge: Any
) -> None:
    w = worlds.build(tmp_path, monkeypatch, {"review": {"refuted_memory": True}})
    w.github.body = "bad result is intended"
    w.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [dismiss(c, code) for c in disk.read(work / "candidates.json")]
    }
    w.agent.script["review-recheck"] = judge
    w.pipeline.review("acme/widget", 1)
    reason = recheck.DISMISSED if judge is confirming else recheck.UNJUDGED
    assert acks.doubts(w.latest()) == [reason]
    worlds.push(w, ({"b.rs": "fn b() {}\n"},))
    w.pipeline.review("acme/widget", 1)
    assert acks.doubts(w.latest()) == [reason]
