"""A captured run directory and a scripted agent for the stages after generation."""

import copy
import dataclasses
import hashlib
import json
import shutil
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

from fakes import Unconfined
from oakagent import config, ledger
from oakagent.basis import agents, clock, disk, errors, identity, store, text
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.review import run
from oakagent.review.context import Context
from oakagent.snapshot import Snapshot

BOT = identity.Token("reviewer-bot", "synthetic-secret")
MINIMAL: dict[str, Any] = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}
# A home that posts, with the image a live mode waits for.
LIVE: dict[str, Any] = {**MINIMAL, "mode": "live", "sandbox": {"capsem_image": "oak"}}
PATCH = "diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+new\n"
SNAPSHOT = Snapshot("acme/widget", 1, "a" * 40, "b" * 40, "main")
PROOF = b"observed result"


def finding(claim: str = "bad result", **extra: Any) -> dict[str, Any]:
    name = hashlib.sha256(PROOF).hexdigest()
    return {
        "id": text.digest(claim),
        "path": "a.rs",
        "line": 1,
        "side": "RIGHT",
        "quote": "new",
        "body": claim,
        "category": "correctness",
        "numeric_claims": [],
        "evidence": {
            "kind": "run",
            "claim": claim,
            "artifact": f"evidence/{name}.txt",
            "sha256": name,
        },
        **extra,
    }


def confirm(
    candidate: dict[str, Any],
    supported: bool = True,
    objection: str = "example requires correction",
    reportable: bool = True,
) -> dict[str, Any]:
    return {
        "id": candidate["id"],
        "verdict": "confirm",
        "reason": "checked actual code",
        "checked_against_code": True,
        "as_written": {
            "supported": supported,
            "reason": "all assertions verified" if supported else objection,
        },
        "relevance": {
            "reportable": reportable,
            "reason": "breaks the caller contract" if reportable else "grammar only",
            **(
                {"consequence": "callers receive the wrong value"}
                if reportable
                else {"grounds": "cosmetic"}
            ),
        },
        "artifact": "evidence/proof.txt",
        "numeric_checks": [],
    }


def dismiss(candidate: dict[str, Any], code: str = "false") -> dict[str, Any]:
    return {
        "id": candidate["id"],
        "verdict": "dismiss",
        "reason": "the head has no such defect",
    } | ({"code": code} if code else {})


Step = Callable[[Path, Any], Any]


@dataclasses.dataclass(frozen=True)
class Settings:
    """The part of a stage's settings a route changes: the model of each stage."""

    models: dict[str, str] = dataclasses.field(default_factory=dict)


class Stages:
    """Stands in for the agent: each stage answers through its script, validated as for real.

    Curator and challenger keep what they are given unless scripted otherwise; the verifier
    confirms everything with a fresh proof, the blind judge finds no dropped finding real, and the
    defer stage names no ground.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, Path, dict[str, Any]]] = []
        self.references = None
        self.repository = Visibility.PUBLIC
        self.sandbox = Unconfined()
        self.script: dict[str, Step] = {}
        self.cache: Path | None = None
        self.fetched: list[tuple[Path, Visibility]] = []
        self.settings = Settings()
        self.hooks = None
        self.runtime = None
        self.hiding: list[Path] = []

    def hidden(self) -> list[Path]:
        return list(self.hiding)

    def fetch_crates(self, inputs: Path, holds: Visibility) -> None:
        self.fetched.append((inputs, holds))

    def cargo(
        self, holds: Visibility, folders: Sequence[Path]
    ) -> tuple[dict[str, str], list[Path]]:
        if self.cache is None:
            return {}, []
        return {"CARGO_HOME": str(self.cache), "CARGO_NET_OFFLINE": "true"}, [self.cache]

    def bound(self, references: Any, **settings: Any) -> "Stages":
        """The same script and record, as the runner's own bound agent shares its runtime."""
        other = copy.copy(self)
        other.references = references
        other.settings = settings.get("settings", self.settings)
        other.runtime = settings.get("runtime", self.runtime)
        return other

    def over(self, repository: Visibility) -> "Stages":
        other = copy.copy(self)
        other.repository = repository
        return other

    def holds(self, selected: Any) -> Visibility:
        return Agent.holds(cast(Agent, self), selected)

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kwargs: Any):
        held = kwargs.get("holds", Visibility.PUBLIC) | self.repository
        model = self.settings.models.get(stage)
        self.calls.append((stage, inputs, kwargs | {"holds": held, "model": model}))
        # As the real agent: one fixed workspace per attempt, never reused.
        work = inputs.parent / "attempt-1"
        if work.exists():
            raise errors.Error("attempt workspace already exists")
        if (inputs / "result.json").exists():
            raise errors.Error("input directory contains a stale reserved output")
        shutil.copytree(inputs, work)
        (work / "evidence").mkdir(exist_ok=True)
        (work / "evidence/proof.txt").write_text("new independent source proof")
        if stage in self.script:
            result = self.script[stage](work, prompt)
        elif stage in ("review-curate", "review-challenge"):
            result = disk.read(work / "candidates.json")
        elif stage == "review-verify":
            result = {"verdicts": [confirm(c) for c in disk.read(work / "candidates.json")]}
        elif stage == "review-rewrite":
            result = {"rewrites": []}
        elif stage == "review-recheck":
            result = {"verdicts": [dismiss(c) for c in disk.read(work / "findings.json")]}
        elif stage == "review-defer":
            found = disk.read(work / "findings.json")
            result = {"claims": [{"id": f["id"], "ground": "none", "reason": "no"} for f in found]}
        elif stage == "review-crosscheck":
            result = {"verdicts": [confirm(c) for c in disk.read(work / "candidates.json")]}
        else:
            raise AssertionError(stage)
        return validate(result, work), work

    def stages(self) -> list[str]:
        return [stage for stage, _, _ in self.calls]


class Checking:
    """A crosscheck runtime whose reply is computed from the candidates it is shown."""

    def __init__(self, name: str, answer: Callable[[list[dict[str, Any]]], Any]) -> None:
        self.name = name
        self.answer = answer
        self.seen: list[dict[str, Any]] = []

    def invoke(self, work: Path, prompt: str, session: agents.Session) -> agents.Invocation:
        candidates = disk.read(work / "candidates.json")
        self.seen.append(
            {"candidates": candidates, "prompt": prompt, "work": work, **vars(session)}
        )
        reply = self.answer(candidates)
        if isinstance(reply, BaseException):
            raise reply
        log = session.log
        log.write_text("model: test/model-b\n")
        return agents.Invocation(log, reply if isinstance(reply, str) else json.dumps(reply), None)


class World:
    """One run directory as the pack leaves it, with a single finding's proof in the pool."""

    def __init__(self, root: Path, settings: dict[str, Any] | None = None) -> None:
        self.home = root / "home"
        self.store = store.Disk(self.home / "state")
        self.agent = Stages()
        self.agent.hiding = [self.home]
        self.settings = settings or {}
        self.github = Forge()
        top = self.home / "runs" / "acme-widget-pr1" / "r1"
        (top / "head").mkdir(parents=True)
        (top / "head/a.rs").write_text("new\n")
        (top / "context").mkdir()
        (top / "diff.patch").write_text(PATCH)
        name = hashlib.sha256(PROOF).hexdigest()
        (top / "evidence").mkdir()
        (top / "evidence" / f"{name}.txt").write_bytes(PROOF)
        for path, value in (
            ("comments.json", {"inline": [], "conversation": [], "reviews": []}),
            ("comments-trusted.json", {"inline": [], "conversation": [], "reviews": []}),
            ("stack-comments-trusted.json", []),
            ("withheld.json", {"comments": 0, "stack_comments": 0}),
            ("stack.json", []),
            ("stack-comments.json", []),
            ("ask.json", ["alice"]),
            ("ask-trusted.json", ["alice"]),
        ):
            disk.write(top / path, value)
        self.run = run.Run(top, SNAPSHOT, "recipe")

    @staticmethod
    def models() -> dict[str, Any]:
        return dict(MINIMAL["models"])

    def context(self) -> Context:
        return Context(
            home=self.home,
            config=config.parse({**MINIMAL, **self.settings}),
            store=self.store,
            ledger=ledger.Ledger(self.store),
            github=cast(Any, self.github),
            identity=BOT,
            agent=cast(Agent, self.agent),
            deadline=clock.Deadline(60),
            references=None,
            mode=Mode.DRY,
        )

    def candidates(self, *items: dict[str, Any]) -> dict[str, Any]:
        return {"post": list(items or [finding()]), "suppressed": []}


class Forge:
    """No source a rule cites is reachable; the rules still apply."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def get(self, path: str) -> Any:
        self.asked.append(path)
        raise errors.Error("unreachable")

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        # The daily check lists the comments of a whole repository.
        if "/pulls/comments?since=" in path:
            return []
        raise AssertionError(path)

    def within(self, deadline: clock.Deadline) -> "Forge":
        return self
