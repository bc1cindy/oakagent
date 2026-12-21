"""A pull request served from a local remote, and a pipeline whose stages are scripted."""

import dataclasses
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

import stages
from fake_github import FakeGitHub
from oakagent import config, ledger
from oakagent.basis import clock, disk, repository, store
from oakagent.basis.repository import Repository
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

BOT = stages.BOT


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=alice", "-c", "user.email=a@example.org", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


Changes = tuple[dict[str, str], ...]


def commit(work: Path, changes: Changes) -> None:
    """One commit per mapping of file names to their new content."""
    for files in changes:
        for name, content in files.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text(content)
        git(work, "add", ".")
        git(work, "commit", "-qm", "change")


def commits(work: Path) -> list[dict[str, str]]:
    return [{"sha": sha} for sha in git(work, "rev-list", "--reverse", "main..HEAD").split()]


def served(
    root: Path, changes: Changes = ({"a.rs": "new\n"},), base: dict[str, str] | None = None
) -> Snapshot:
    """acme/widget with one base commit and a pull request head on refs/pull/1/head."""
    work = root / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    for name, content in {"a.rs": "old\n", **(base or {})}.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
    git(work, "add", ".")
    git(work, "commit", "-qm", "base")
    base = git(work, "rev-parse", "HEAD")
    git(work, "checkout", "-qb", "feature")
    commit(work, changes)
    head = git(work, "rev-parse", "HEAD")
    bare = root / "remote/acme/widget"
    bare.parent.mkdir(parents=True)
    git(work, "clone", "-q", "--bare", str(work), str(bare))
    git(bare, "update-ref", "refs/pull/1/head", head)
    return Snapshot("acme/widget", 1, head, base, "main")


class Reviewer(stages.Stages):
    """Every sample reports one defect; curator and challenger keep it; the verifier confirms."""

    def __init__(self) -> None:
        super().__init__()
        self.supported = True
        self.reportable = True
        self.script["review-commit"] = self.sample
        self.script["review-verify"] = self.verify

    @staticmethod
    def sample(work: Path, prompt: str) -> dict[str, Any]:
        sha = disk.read(work / "meta.json")["commit_sha"]
        found = stages.finding()
        found["evidence"] = {"kind": "run", "claim": "bad result", "artifact": "evidence/proof.txt"}
        del found["id"]
        return {"commit_sha": sha, "post": [found], "suppressed": []}

    def verify(self, work: Path, prompt: str) -> dict[str, Any]:
        candidates = disk.read(work / "candidates.json")
        return {
            "verdicts": [
                stages.confirm(c, supported=self.supported, reportable=self.reportable)
                for c in candidates
            ]
        }

    def count(self, stage: str) -> int:
        return self.stages().count(stage)


def rebase(w: "World", base: dict[str, str]) -> Snapshot:
    """The pull request's commits replayed on a new base commit that writes `base`, both pushed."""
    root = w.ctx.home.parent
    work, bare = root / "work", root / "remote/acme/widget"
    git(work, "checkout", "-q", "main")
    commit(work, (base,))
    git(work, "checkout", "-q", "feature")
    git(work, "rebase", "-q", "main")
    git(work, "push", "-qf", str(bare), "main:main", "HEAD:refs/pull/1/head")
    head, main = git(work, "rev-parse", "HEAD"), git(work, "rev-parse", "main")
    w.snapshot = dataclasses.replace(w.snapshot, head=head, base=main)
    w.github.snapshot = w.snapshot
    w.github.commits = commits(work)
    return w.snapshot


@dataclasses.dataclass
class World:
    pipeline: Pipeline
    github: FakeGitHub
    agent: Reviewer
    snapshot: Snapshot

    @property
    def ctx(self) -> Context:
        return self.pipeline.ctx

    def rebuild(self, **changes: Any) -> Pipeline:
        """A new pipeline over the same home, as the next tick would make."""
        self.pipeline = Pipeline(dataclasses.replace(self.ctx, **changes))
        return self.pipeline

    def runs(self) -> list[Path]:
        return sorted((self.ctx.home / "runs" / "acme-widget-pr1").iterdir())

    def latest(self) -> Path:
        return self.runs()[-1]

    def final(self) -> dict[str, Any]:
        return disk.read(self.latest() / "final.json")


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, Any] | None = None,
    *,
    mode: Mode = Mode.LIVE,
    login: str = "reviewer-bot",
    changes: Changes = ({"a.rs": "new\n"},),
    base: dict[str, str] | None = None,
) -> World:
    snapshot = served(tmp_path, changes, base)
    remote = f"file://{tmp_path / 'remote'}"
    monkeypatch.setattr(
        repository, "Repository", lambda *args, **kw: Repository(*args, **kw | {"remote": remote})
    )
    # No hint tool and no second model on the test host.
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None)
    home = tmp_path / "home"
    held = store.Disk(home / "state")
    client = FakeGitHub(snapshot, login=login)
    client.commits = commits(tmp_path / "work")
    agent = Reviewer()
    ctx = Context(
        home=home,
        config=config.parse({**stages.MINIMAL, **(settings or {})}),
        store=held,
        ledger=ledger.Ledger(held),
        github=cast(Any, client),
        identity=BOT,
        agent=cast(Agent, agent),
        deadline=clock.Deadline(120),
        references=None,
        mode=mode,
    )
    return World(Pipeline(ctx), client, agent, snapshot)


def push(w: World, changes: Changes) -> Snapshot:
    """New commits on the pull request's branch, pushed to its head."""
    root = w.ctx.home.parent
    work = root / "work"
    commit(work, changes)
    git(work, "push", "-qf", str(root / "remote/acme/widget"), "HEAD:refs/pull/1/head")
    w.snapshot = dataclasses.replace(w.snapshot, head=git(work, "rev-parse", "HEAD"))
    w.github.snapshot = w.snapshot
    w.github.commits = commits(work)
    return w.snapshot
