"""What each side check records, posts, hands its sessions and logs, pinned byte for byte."""

import dataclasses
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import checking
import fakes
from checking import Bench
from checks import test_commit_messages as commits
from checks import test_decisions_check as decided
from checks import test_description as described
from oakagent.basis import clock, disk, github, repository, text
from oakagent.checks import commit_messages, decisions, description
from oakagent.review import crosscheck
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot
from oakagent.threads import answers
from threads import test_answers as conversed

GOLDEN = Path(__file__).parent / "data/side-checks.json"
NOW = "2026-10-29T00:00:00+00:00"
COMMITTED = "2026-10-29T00:00:00+01:00"
AGO = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
NAMED = ("issues.json", "draft.json", "meta.json")


@dataclasses.dataclass
class Scene:
    root: Path
    monkeypatch: pytest.MonkeyPatch
    sessions: list[list[Any]] = dataclasses.field(default_factory=list)
    crossed: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    world: Bench | None = None

    def scrub(self, said: str) -> str:
        return AGO.sub("<ago>", said.replace(str(self.root), "<tmp>"))

    def files(self, inputs: Path) -> dict[str, str]:
        return {
            str(p.relative_to(inputs)): text.digest(self.scrub(p.read_text(errors="replace")))[:12]
            for p in sorted(inputs.rglob("*"))
            if p.is_file()
        }

    def given(self, inputs: Path) -> list[Any]:
        return [disk.read(inputs / name, None) for name in NAMED] + [self.files(inputs)]

    def bench(self, agent: Any) -> Bench:
        self.world = checking.bench(self.root, self.monkeypatch, {}, agent)
        return self.world

    def agent(self, inner: Any) -> Any:
        scene = self

        class Recorded:
            def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
                said = [stage, kw["holds"].value, kw["with_references"], text.digest(prompt)[:12]]
                scene.sessions.append([*said, *scene.given(inputs)])
                return inner.run(inputs, stage, prompt, validate, **kw)

        return Recorded()

    def crossing(self, check: Callable[..., Any] | None = None) -> None:
        inner = check or crosscheck.check

        def recorded(
            ctx: Any, inputs: Path, prompt: str, *args: Any, repo: str, holds: Any, **rest: Any
        ):
            self.crossed.append(
                {
                    "prompt": text.digest(prompt)[:12],
                    "holds": holds.value,
                    "given": self.given(inputs),
                }
            )
            return inner(ctx, inputs, prompt, *args, repo=repo, holds=holds, **rest)

        self.monkeypatch.setattr(crosscheck, "check", recorded)

    def run(self, module: Any, settings: dict[str, Any], agent: Any, queue: list) -> list:
        assert self.world is not None
        pipeline = self.world.rebuild(settings, self.agent(agent))
        return module.run(pipeline, queue)


DESCRIPTION = {"run": "live", "repos": ["acme/widget"]}
DECISIONS = {"run": "live", "repos": ["acme/widget"]}
COMMITS = {"run": "dry", "repos": ["acme/widget"]}


def describing(
    scene: Scene, issues: list, dismiss: tuple = (), crossed: tuple = (), fail: bool = False
) -> list:
    world = scene.bench(described.Agent([]))
    world.crossing.dismiss, world.crossing.fail = set(crossed), fail
    scene.crossing()
    pr = described.review(world)
    agent = described.Agent(issues, dismiss=dismiss)
    scene.run(description, {"description": DESCRIPTION}, agent, [pr])
    return description.points(world.pipeline, Snapshot.from_pr(pr), pr)


def patched(run: Path) -> None:
    (run / "diff.patch").write_text("")


def description_quota(scene: Scene) -> list:
    world = scene.bench(described.Agent([]))
    scene.crossing()
    prs = [
        described.review(world),
        checking.reviewed(world, "b" * 40, number=6, body=described.BODY, write=patched),
        checking.reviewed(world, "c" * 40, number=7, body="", write=patched),
    ]
    agent = described.Agent([described.STALE])
    scene.run(description, {"description": DESCRIPTION | {"per_tick": 1}}, agent, prs)
    return []


def deciding(scene: Scene, agent: Any, crossed: tuple = (), **review: Any) -> list:
    remote = f"file://{scene.root / 'remote'}"
    scene.monkeypatch.setattr(github, "web", lambda api: remote)
    world = scene.bench(decided.Agent([]))
    world.crossing.dismiss = set(crossed)
    scene.crossing()
    pr = decided.review(world, **review)
    scene.run(decisions, {"decisions": DECISIONS}, agent, [pr])
    return decisions.points(world.pipeline, Snapshot.from_pr(pr), pr)


def decisions_quota(scene: Scene) -> list:
    remote = f"file://{scene.root / 'remote'}"
    scene.monkeypatch.setattr(github, "web", lambda api: remote)
    world = scene.bench(decided.Agent([]))
    scene.crossing()
    prs = [
        decided.review(world),
        decided.review(world, number=6),
        decided.review(world, {}, number=7),
    ]
    agent = decided.Agent([decided.CONTRA])
    scene.run(decisions, {"decisions": DECISIONS | {"per_tick": 1}}, agent, prs)
    return []


def committing(
    scene: Scene,
    agent: Any,
    shas: tuple = (commits.FIRST, commits.SECOND),
    crossed: tuple = (),
    guide: str | None = None,
    **settings: Any,
) -> list:
    scene.monkeypatch.setattr(repository, "Repository", commits.Repository)
    scene.monkeypatch.setattr(commits.Repository, "missing", set())
    scene.monkeypatch.setattr(commits.Repository, "guide", guide)
    world = scene.bench(commits.Agent())
    world.crossing.dismiss = set(crossed)
    scene.crossing()
    pr = commits.review(world, shas)
    scene.run(commit_messages, {"commit_messages": COMMITS | settings}, agent, [pr])
    snapshot = Snapshot.from_pr(pr)
    run = Run(Path(world.ctx.ledger.entry(snapshot.key)["run_dir"]), snapshot, "r")
    return commit_messages.points(world.pipeline, snapshot, run)


def conversing(scene: Scene, agent: Any, checker: Any = None, **settings: Any) -> list:
    world = scene.bench(conversed.Agent())
    conversed.Thread(world)((21, "bob", "Doesn't the guard cover it?", conversed.ago(hours=2)))
    scene.crossing((checker or conversed.Checker()).check)
    raw = {
        "github": {"owner": "acme", "trusted_authors": ["alice", "bob"], "no_post_authors": []},
        "conversations": {"run": "dry"} | settings,
    }
    scene.run(answers, raw, agent, conversed.queue(world))
    return []


STALE, MISSING = described.STALE, described.MISSING
CONTRA, WRONG, FALSE = decided.CONTRA, commits.WRONG, commits.FALSE
EDITED = decided.NYGARD.replace("posted only with proof", "posted with proof or a test")
SCENES: dict[str, tuple[str, Callable[[Scene], list]]] = {
    "description-none": ("descriptions", lambda s: describing(s, [])),
    "description-confirmed": ("descriptions", lambda s: describing(s, [STALE, MISSING])),
    "description-verifier-dismisses": (
        "descriptions",
        lambda s: describing(s, [STALE, MISSING], dismiss=(MISSING["problem"],)),
    ),
    "description-crosscheck-dismisses": (
        "descriptions",
        lambda s: describing(s, [STALE, MISSING], crossed=(MISSING["problem"],)),
    ),
    "description-crosscheck-unavailable": (
        "descriptions",
        lambda s: describing(s, [STALE], fail=True),
    ),
    "description-quota": ("descriptions", description_quota),
    "decisions-none": ("decisions", lambda s: deciding(s, decided.Agent([]))),
    "decisions-confirmed": ("decisions", lambda s: deciding(s, decided.Agent([CONTRA]))),
    "decisions-touched-record-dropped": (
        "decisions",
        lambda s: deciding(
            s,
            decided.Agent(
                [
                    CONTRA | {"quote": "A finding is posted with proof or a test."},
                    CONTRA | {"decision": decided.KEYS, "quote": "Keys stay with the host."},
                ]
            ),
            records={decided.PROOF: decided.NYGARD, decided.KEYS: decided.KEYED},
            changes={decided.PROOF: EDITED},
        ),
    ),
    "decisions-crosscheck-dismisses": (
        "decisions",
        lambda s: deciding(s, decided.Agent([CONTRA]), crossed=(CONTRA["problem"],)),
    ),
    "decisions-quota": ("decisions", decisions_quota),
    "commit_messages-clean": ("commit-messages", lambda s: committing(s, commits.Agent())),
    "commit_messages-confirmed-with-subject-rule": (
        "commit-messages",
        lambda s: committing(
            s,
            commits.Agent({commits.SECOND: [FALSE]}),
            (commits.FIRST, commits.SECOND, commits.THIRD),
            guide="Avoid `feat(crap)` boilerplate.\n",
            run="live",
        ),
    ),
    "commit_messages-crosscheck-dismisses": (
        "commit-messages",
        lambda s: committing(
            s,
            commits.Agent(
                {commits.FIRST: [WRONG], commits.SECOND: [FALSE]}, dismiss=(FALSE["problem"],)
            ),
            crossed=(WRONG["problem"],),
        ),
    ),
    "commit_messages-quota": (
        "commit-messages",
        lambda s: committing(s, commits.Agent({commits.FIRST: [WRONG]}), per_tick=1),
    ),
    "conversations-silent": ("conversations", lambda s: conversing(s, conversed.Agent())),
    "conversations-verifier-drops": (
        "conversations",
        lambda s: conversing(s, conversed.Agent({"21": conversed.ANSWER}, drop=("21",))),
    ),
    "conversations-crosscheck-drops": (
        "conversations",
        lambda s: conversing(
            s, conversed.Agent({"21": conversed.CONCEDE}), conversed.Checker(dismiss=True)
        ),
    ),
    "conversations-posted": (
        "conversations",
        lambda s: conversing(s, conversed.Agent({"21": conversed.ANSWER}), run="live"),
    ),
}


@pytest.mark.parametrize("name", list(SCENES))
def test_side_check_outputs_match_the_golden_file(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for variable in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(variable, COMMITTED)
    monkeypatch.setattr(clock, "now", lambda: NOW)
    scene = Scene(tmp_path, monkeypatch)
    document, play = SCENES[name]
    points = play(scene)
    assert scene.world is not None
    value = {
        "recorded": scene.world.document(document),
        "sessions": scene.sessions,
        "crossed": scene.crossed,
        "sent": scene.world.github.sent,
        "points": points,
        "log": fakes.untimed(capsys.readouterr().err),
    }
    found = json.loads(scene.scrub(json.dumps(value)))
    if os.environ.get("OAKAGENT_WRITE_GOLDEN") == "1":
        golden = disk.read(GOLDEN, {})
        golden[name] = found
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(golden, indent=2) + "\n")
    assert json.dumps(found, indent=2) == json.dumps(disk.read(GOLDEN, {}).get(name), indent=2)
