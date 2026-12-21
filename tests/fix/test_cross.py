import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import stages
from oakagent import config
from oakagent.basis import agents, errors
from oakagent.basis.agents import claude, codex
from oakagent.basis.privacy import Visibility
from oakagent.fix import gate
from oakagent.fix import run as run_module
from oakagent.fix.run import Fixer
from oakagent.review import crosscheck

CRITERIA: Any = [
    {"id": "C1", "says": "parse rejects an empty input", "verify": {"kind": "diff"}, "paths": ["*"]}
]
CHANGE = "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+new\n"
JUDGED = {
    "checked": {"C1": "a.rs:1"},
    "defects": [],
    "scores": {name: {"score": 10, "reason": ""} for name in gate.DIMENSIONS},
}
FALLBACK = {"models": {**stages.MINIMAL["models"], "crosscheck_fallback_model": "claude-opus"}}


class Runtime:
    """What a command line answers: a judgement, or the failure it ends with."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.seen: list[dict[str, Any]] = []

    def __call__(self, work: Path, prompt: str, session: agents.Session) -> Any:
        self.seen.append({"work": work, "prompt": prompt, **vars(session)})
        answers = self.answer if isinstance(self.answer, list) else [self.answer]
        answer = answers[min(len(self.seen), len(answers)) - 1]
        if isinstance(answer, BaseException):
            raise answer
        session.log.write_text(f"model: {session.model}\n")
        return agents.Invocation(session.log, json.dumps(answer), None)


def fixer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, live: bool) -> Fixer:
    """A fix over a fixture world whose Codex and Claude command lines answer as told."""
    world = stages.World(tmp_path, FALLBACK)
    monkeypatch.setattr(claude.Claude, "token", lambda self: "t")
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")
    made = object.__new__(Fixer)
    made.ctx = world.context()
    made.case = run_module.Case("acme/widget", 1, "maintainer", "reject empty input")
    made.found = run_module.Target("h", Visibility.PUBLIC, "t", "main", None)
    made.root = tmp_path / "run"
    made.settings = made.ctx.config.fix
    made.lock, made.labels, made.live = threading.Lock(), {}, live
    made.history = lambda paths: ""  # type: ignore[method-assign]
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "a.rs").write_text("new\n")
    return made


def answering(monkeypatch: pytest.MonkeyPatch, by_codex: Any, by_claude: Any) -> tuple:
    found = Runtime(by_codex), Runtime(by_claude)
    monkeypatch.setattr(codex.Codex, "login", lambda self: None)
    monkeypatch.setattr(codex.Codex, "invoke", lambda self, *a, **k: found[0](*a, **k))
    monkeypatch.setattr(claude.Claude, "invoke", lambda self, *a, **k: found[1](*a, **k))
    return found


def judge(made: Fixer, tmp_path: Path) -> Any:
    return made.cross(CRITERIA, CHANGE, {"barriers": {}}, tmp_path / "tree")


def test_codex_judges_when_it_can(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    by_codex, by_claude = answering(monkeypatch, JUDGED, JUDGED)
    scores, crossed = judge(made, tmp_path)
    assert scores["correctness"]["score"] == 10
    assert crossed["status"] == "judged" and crossed["tool"] == "codex"
    assert len(by_codex.seen) == 1 and not by_claude.seen
    assert "diff.patch" in {p.name for p in by_codex.seen[0]["work"].iterdir()}


def test_claude_judges_when_codex_is_out_of_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    _, by_claude = answering(monkeypatch, errors.ProviderError("usage limit"), JUDGED)
    scores, crossed = judge(made, tmp_path)
    assert scores["alignment"]["score"] == 10
    assert crossed == {
        "status": "judged",
        "tool": "claude",
        "requested": "claude-opus",
        "model": "claude-opus",
    }
    [seen] = by_claude.seen
    assert seen["model"] == "claude-opus"
    assert "generated.json" not in {p.name for p in seen["work"].iterdir()}


def test_a_live_fix_with_no_cross_judge_fails_and_a_dry_one_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    answering(monkeypatch, errors.ProviderError("usage limit"), errors.Error("exited 1"))
    with pytest.raises(errors.ProviderError, match="no cross-provider judge"):
        judge(made, tmp_path)
    made.live = False
    scores, crossed = judge(made, tmp_path)
    assert scores is None and crossed["status"] == "unavailable"
    assert "usage limit" in crossed["reason"] and "exited 1" in crossed["reason"]


def test_a_live_fix_does_not_start_without_a_cross_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = stages.World(tmp_path, FALLBACK)
    settings = world.context().config
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    assert run_module.unjudged(settings) == "codex missing; claude missing"
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")
    monkeypatch.setattr(claude.Claude, "token", lambda self: "t")
    assert run_module.unjudged(settings) is None
    ctx = SimpleNamespace(home=tmp_path, config=settings)
    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: None)
    case = run_module.Case("acme/widget", 1, "maintainer", "x")
    with pytest.raises(errors.ProviderError, match="no cross-provider judge"):
        run_module.fix(ctx, case, live=True)  # type: ignore[arg-type]


SLIPPED = {**JUDGED, "defects": [{"dimension": "correctness"}]}


def test_a_reply_refused_for_its_shape_is_asked_for_again_with_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    _, by_claude = answering(monkeypatch, errors.ProviderError("usage limit"), [SLIPPED, JUDGED])
    scores, crossed = judge(made, tmp_path)
    assert scores["correctness"]["score"] == 10 and crossed["tool"] == "claude"
    first, second = (seen["prompt"] for seen in by_claude.seen)
    assert "previous reply" not in first and "result.schema.json" in first
    _, told, refusal = second.partition("\n\nYour previous reply was refused: ")
    assert told and "defects" in refusal.partition(". Reply again")[0]
    assert (by_claude.seen[0]["work"] / "result.schema.json").is_file()


def test_three_refused_replies_fail_that_checker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    by_codex, _ = answering(monkeypatch, [SLIPPED] * 3, JUDGED)
    scores, crossed = judge(made, tmp_path)
    assert len(by_codex.seen) == 3 and crossed["tool"] == "claude" and scores is not None


def test_a_round_whose_judges_all_fail_is_judged_once_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=True)
    out = errors.ProviderError("usage limit")
    _, by_claude = answering(monkeypatch, out, [out, JUDGED])
    scores, crossed = judge(made, tmp_path)
    assert scores is not None and crossed["tool"] == "claude" and len(by_claude.seen) == 2


def test_no_command_line_judge_reads_a_strangers_pull_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fixer(tmp_path, monkeypatch, live=False)
    theirs = {"user": {"login": "stranger"}, "author_association": "NONE"}
    made.found = run_module.Target("h", Visibility.PUBLIC, "t", "main", theirs)
    by_codex, by_claude = answering(monkeypatch, JUDGED, JUDGED)
    scores, crossed = judge(made, tmp_path)
    assert scores is None and crossed["reason"] == "the pull request's author is not trusted"
    mode = config.ChatMode("gpt", "codex")
    with pytest.raises(errors.ProviderError, match="author is not trusted"):
        made.judge_one(mode, CRITERIA, CHANGE, {"barriers": {}}, tmp_path / "tree")
    assert not by_codex.seen and not by_claude.seen
