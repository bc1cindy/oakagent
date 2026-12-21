"""A pipeline over a scripted agent and forge, for the checks that run beside the review."""

import dataclasses
import datetime as dt
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

import stages
from oakagent import config, ledger
from oakagent.basis import clock, disk, store
from oakagent.basis.github import APIError
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.review import crosscheck
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

REPO = "acme/widget"
BASE = "f" * 40


def later(monkeypatch: pytest.MonkeyPatch, **wait: float) -> None:
    """The clock moved on by `wait`, so a check that failed is due again."""
    moved = (dt.datetime.now(dt.UTC) + dt.timedelta(**wait)).isoformat(timespec="seconds")
    monkeypatch.setattr(clock, "now", lambda: moved)


def resolver(login: str) -> dict[str, str]:
    """GraphQL's resolver: a GitHub App, written here with its REST `[bot]` login, is a Bot."""
    if login.endswith("[bot]"):
        return {"__typename": "Bot", "login": login.removesuffix("[bot]")}
    return {"__typename": "User", "login": login}


class Forge:
    """Comments people left, and the calls the harness made."""

    def __init__(
        self,
        comments: Sequence[dict] = (),
        inline: Sequence[dict] = (),
        reviews: Sequence[dict] = (),
        resolved: Sequence[int] = (),
    ) -> None:
        self.comments, self.inline = list(comments), list(inline)
        self.reviews, self.resolved = list(reviews), set(resolved)
        self.outdated: set[int] = set()
        self.sent: list[tuple[str, Any]] = []
        self.edited: list[tuple[str, str, Any]] = []
        self.user = "reviewer-bot"
        self.head: str | None = None
        self.state = "open"
        self.closed: list[str] = []
        self.eyes: dict[int, list[dict]] = {}
        self.may_resolve, self.resolve_fails = True, False
        # Who resolved each resolved thread, by its first comment; GitHub names nobody otherwise.
        self.resolvers: dict[int, str] = {}

    def get(self, path: str) -> Any:
        return {"login": self.user, "state": self.state, "head": {"sha": self.head}}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path.endswith("/pulls/5/comments"):
            return self.inline
        if path.endswith("/pulls/5/reviews"):
            return self.reviews
        if "/pulls/comments/" in path and path.endswith("/reactions"):
            return self.eyes.get(int(path.split("/")[-2]), [])
        return self.comments if path.endswith("/issues/5/comments") else []

    def threads(self, repo: str, number: int) -> list[Any]:
        return [
            {
                "id": f"T{c['id']}",
                "isResolved": c["id"] in self.resolved,
                "isOutdated": c["id"] in self.outdated,
                "viewerCanResolve": self.may_resolve,
                "resolvedBy": resolver(self.resolvers[c["id"]])
                if c["id"] in self.resolvers
                else None,
                "comments": {"nodes": [{"databaseId": c["id"]}]},
            }
            for c in self.inline
            if not c.get("in_reply_to_id")
        ]

    def post(self, path: str, data: Any) -> Any:
        self.sent.append((path, data))
        return {"id": 7, "html_url": "u"}

    def resolve(self, thread: str) -> None:
        if self.resolve_fails:
            raise APIError("GraphQL resolve failed: something went wrong")
        self.closed.append(thread)

    def request(self, path: str, method: str = "GET", data: Any = None) -> Any:
        self.edited.append((path, method, data))
        return {"id": 7, "html_url": "u"}, {}


def _stated(offered: dict[str, Any]) -> str:
    """What the other model is asked about: a claim's statement, or the sentence of a frame."""
    return offered["problem"] if "problem" in offered else offered["said"]


class Crossing:
    """The other model confirms all but `dismiss`; with `fail` no checker answers."""

    def __init__(self, dismiss: Sequence[str] = (), fail: bool = False) -> None:
        self.dismiss, self.fail = set(dismiss), fail
        self.calls: list[dict[str, Any]] = []

    def check(
        self,
        ctx: Context,
        inputs: Path,
        prompt: str,
        validate: Callable[[Any], Any],
        found: Any,
        *,
        repo: str,
        holds: Visibility,
        stage_name: str | None = None,
    ) -> tuple[dict[str, Any] | None, list[str]]:
        offered = disk.read(inputs / "issues.json")
        listed = offered["issues"] if isinstance(offered, dict) else offered
        self.calls.append(
            {
                "prompt": prompt,
                "repo": repo,
                "holds": holds,
                "offered": offered,
                "commit": disk.read(inputs / "commit.json", None),
                "commits": disk.read(inputs / "commits.json", None),
                "body": (inputs / "description.md").read_text()
                if (inputs / "description.md").exists()
                else None,
            }
        )
        if self.fail:
            return None, ["codex: usage limit", "claude: missing"]
        value = {
            "verdicts": [
                {
                    "id": i["id"],
                    "verdict": "dismiss" if _stated(i) in self.dismiss else "confirm",
                    "reason": "read the diff",
                }
                for i in listed
            ]
        }
        validate(value)
        return value | {"checker": {"tool": "codex", "model": "m"}}, []


@dataclasses.dataclass
class Bench:
    root: Path
    pipeline: Pipeline
    github: Forge
    agent: Any
    crossing: Crossing

    @property
    def ctx(self) -> Context:
        return self.pipeline.ctx

    def document(self, name: str) -> Any:
        return disk.read(self.ctx.store.root / f"{name}.json", {})

    def rebuild(
        self, settings: dict[str, Any], agent: Any = None, mode: Mode | None = None
    ) -> Pipeline:
        """A new pipeline over the same state, as the next tick would make."""
        changes: dict[str, Any] = {"config": config.parse({**stages.MINIMAL, **settings})}
        if agent is not None:
            changes["agent"] = agent
        if mode is not None:
            changes["mode"] = mode
        self.pipeline = Pipeline(dataclasses.replace(self.ctx, **changes))
        return self.pipeline


def bench(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: dict[str, Any],
    agent: Any,
    crossing: Crossing | None = None,
    github: Forge | None = None,
    mode: Mode = Mode.LIVE,
) -> Bench:
    held = store.Disk(root / "home" / "state")
    forge = github or Forge()
    crossing = crossing or Crossing()
    monkeypatch.setattr(crosscheck, "check", crossing.check)
    ctx = Context(
        home=root / "home",
        config=config.parse({**stages.MINIMAL, **settings}),
        store=held,
        ledger=ledger.Ledger(held),
        github=cast(Any, forge),
        identity=stages.BOT,
        agent=cast(Agent, agent),
        deadline=clock.Deadline(60),
        references=None,
        mode=mode,
    )
    return Bench(root, Pipeline(ctx), forge, agent, crossing)


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def commit(work: Path, files: dict[str, str | None], message: str) -> str:
    """Commit `files` in `work`, None deleting one, and serve every branch from the remote."""
    for name, content in files.items():
        if content is None:
            git(work, "rm", "-q", name)
            continue
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(content)
        git(work, "add", name)
    git(work, "commit", "-q", "--allow-empty", "-m", message)
    git(work, "push", "-q", "--force", str(work.parent / "remote" / REPO), "--all")
    return git(work, "rev-parse", "HEAD")


def origin(
    bench_: Bench, number: int, records: dict[str, str], changes: dict[str, str | None]
) -> tuple[str, str]:
    """A base on main that holds only `records`, and a head on it that makes `changes`, served
    from `<root>/remote`."""
    work = bench_.root / "origin"
    if not work.exists():
        work.mkdir()
        git(work, "init", "-q", "-b", "main")
        for key, value in (
            ("user.name", "alice"),
            ("user.email", "alice@example.invalid"),
            ("commit.gpgsign", "false"),
            ("core.hooksPath", "/dev/null"),
        ):
            git(work, "config", key, value)
        git(work, "init", "-q", "--bare", str(bench_.root / "remote" / REPO))
    else:
        git(work, "checkout", "-q", "main")
    stale = git(work, "ls-files").splitlines()
    base = commit(work, {n: None for n in stale if n not in records} | records, "base")
    git(work, "checkout", "-q", "-B", f"pr{number}")
    head = commit(work, changes, "change")
    git(work, "checkout", "-q", "main")
    return base, head


def advance(bench_: Bench, files: dict[str, str | None]) -> str:
    """Move main on with `files`; the new base of a pull request that did not change."""
    return commit(bench_.root / "origin", files, "move on")


def reviewed(
    bench_: Bench,
    head: str = "a" * 40,
    *,
    number: int = 5,
    body: str | None = "",
    title: str = "Plans",
    write: Callable[[Path], None] = lambda run: None,
    status: ledger.Status = ledger.Status.CLEAN,
    records: dict[str, str] | None = None,
    changes: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """A pull request whose head has a finished review; returns it as the queue holds it. With
    `records` its base and head are real commits of the remote `origin` serves."""
    base = BASE
    if records is not None:
        base, head = origin(bench_, number, records, changes or {})
    snapshot = Snapshot(REPO, number, head, base, "main")
    run = bench_.ctx.home / "runs" / f"acme-widget-pr{number}" / head[:8]
    (run / "head").mkdir(parents=True, exist_ok=True)
    write(run)
    bench_.ctx.ledger.finish(snapshot, "r", run, status, mode=Mode.LIVE)
    if isinstance(bench_.github, Forge):
        bench_.github.head = head
    return {
        "number": number,
        "title": title,
        "body": body,
        "user": {"login": "carol"},
        "head": {"sha": head, "ref": "feature"},
        "base": {
            "sha": base,
            "ref": "main",
            "repo": {"full_name": REPO, "html_url": f"https://github.com/{REPO}"},
        },
    }
