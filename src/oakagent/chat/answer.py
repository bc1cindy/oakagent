"""One answer to a question put to the bot: facts whose cited line holds their quote, reasoning
marked as such, and a verifier on another model that decides whether the answer may go out."""

import contextlib
import re
import shutil
import urllib.parse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypedDict

from oakagent.basis import disk, errors, github, stage
from oakagent.basis.markdown import inert, inline, quoted
from oakagent.basis.privacy import Visibility
from oakagent.checks import claims
from oakagent.config import ChatMode, stage_settings
from oakagent.review.context import Context, clone

DOCUMENT = "chat"
WRITE = "comment-chat"
VERIFY = "comment-chat-verify"
KINDS = ("answer", "unsure", "ignore")
NO_SOURCE = "I found no source for this."


class Fact(TypedDict):
    """A claim in an answer. `evidence` cites `folder/path:line`, and the fact is kept only when
    that line holds `quote`."""

    says: str
    evidence: str
    quote: str


class Case(TypedDict):
    """A question put to the bot. `key` identifies it in the `chat` document, so each question is
    answered once; `reply_to` is the Discussion comment to reply under, `None` for an issue."""

    key: str
    repo: str
    number: int
    where: Literal["issue", "discussion"]
    author: str
    at: str
    question: str
    mode: str | None
    messages: list[dict[str, Any]]
    reply_to: str | None


class Answer(TypedDict):
    """The outcome of one question. Only a `recorded` answer may be posted; `cut` holds the facts
    whose quote was not found at their cited line."""

    verdict: Literal["silent", "dropped", "recorded"]
    kind: Literal["answer", "unsure", "ignore"]
    answered: bool
    facts: list[Fact]
    cut: list[Fact]
    reasoning: str | None
    body: str | None
    reason: str
    by: str | None
    models: dict[str, str]


def checkout(ctx: Context, repo: str, dest: Path) -> tuple[str, Visibility]:
    """Checks out the default branch of `repo` at `dest` from the cached clone, and returns its sha
    and visibility."""
    meta = ctx.github.get(f"/repos/{repo}")
    branch = urllib.parse.quote(meta["default_branch"], safe="")
    sha = ctx.github.get(f"/repos/{repo}/commits/{branch}")["sha"]
    git = clone(ctx, repo)
    git.fetch(refs=(sha,))
    git.snapshot(sha, dest)
    return sha, Visibility.of(meta.get("private"))


def _prepare(ctx: Context, case: Case, sources: Sequence[str]) -> tuple[Path, Visibility]:
    inputs = ctx.store.workdir(DOCUMENT) / "input"
    inputs.mkdir()
    try:
        sha, holds = checkout(ctx, case["repo"], inputs / "repo")
        trees = {"repo/": {"repo": case["repo"], "sha": sha}}
        for source in sources:
            folder = inputs / "sources" / source
            sha, held = checkout(ctx, source, folder)
            if holds is Visibility.PUBLIC and held is Visibility.PRIVATE:
                # A reply in a public place uses only public material.
                disk.remove_tree(folder)
                for empty in folder.relative_to(inputs).parents[:-1]:
                    with contextlib.suppress(OSError):
                        (inputs / empty).rmdir()
                continue
            trees[f"sources/{source}/"] = {"repo": source, "sha": sha}
    except BaseException:
        disk.remove_tree(inputs.parent)
        raise
    disk.write(inputs / "trees.json", trees)
    disk.write(inputs / "message.json", {"author": case["author"], "question": case["question"]})
    messages = case["messages"]
    if holds is Visibility.PRIVATE:
        # Over private code the session reads only what the bot and trusted people wrote.
        kept, left = ctx.config.github.kept(
            messages, ctx.identity.login, lambda m: (m["author"], None)
        )
        stage.hold_trusted(inputs, {"context.json": {"messages": kept}}, {"comments": left})
    else:
        disk.write(inputs / "context.json", {"messages": messages})
    return inputs, holds


def _located(
    evidence: str, trees: Mapping[str, Mapping[str, str]]
) -> tuple[str, Mapping[str, str], str, int] | None:
    """Returns the tree folder a `folder/path:line` citation falls in, that tree, the path within
    it and the line."""
    for folder, tree in trees.items():
        match = re.fullmatch(rf"{re.escape(folder)}(.+):(\d+)", evidence)
        if match:
            return folder, tree, match.group(1), int(match.group(2))
    return None


def _holds(fact: Fact, trees: Mapping[str, Mapping[str, str]], work: Path) -> bool:
    located = _located(fact["evidence"], trees)
    if located is None:
        return False
    folder, _, path, line = located
    return claims.quoted(f"{path}:{line}", fact["quote"], work / folder)


def _fact(value: Any) -> Fact:
    if not isinstance(value, dict) or not all(
        isinstance(value.get(k), str) and value[k].strip() for k in Fact.__annotations__
    ):
        raise errors.ContractError(
            "each fact says something, cites folder/path:line, and quotes it"
        )
    return Fact(says=value["says"], evidence=value["evidence"], quote=value["quote"])


def write_validator(value: Any, work: Path) -> Any:
    """Keeps the facts whose cited line holds their quote and moves the rest to `cut`. An `ignore`
    answer keeps no facts."""
    if not isinstance(value, dict) or value.get("kind") not in KINDS:
        raise errors.ContractError(f"{WRITE} needs a kind: answer, unsure or ignore")
    found, reasoning = value.get("facts"), value.get("reasoning")
    if not isinstance(found, list):
        raise errors.ContractError(f"{WRITE} lists its facts")
    if reasoning is not None and not isinstance(reasoning, str):
        raise errors.ContractError("reasoning is text or null")
    facts = [_fact(f) for f in found]
    if value["kind"] == "ignore":
        return {"kind": "ignore", "facts": [], "cut": [], "reasoning": None}
    trees = disk.read(work / "trees.json")
    kept = [f for f in facts if _holds(f, trees, work)]
    cut = [f for f in facts if f not in kept]
    return {"kind": value["kind"], "facts": kept, "cut": cut, "reasoning": reasoning or None}


def render(
    facts: Sequence[Fact],
    reasoning: str | None,
    trees: Mapping[str, Mapping[str, str]],
    answered: bool = True,
    web: str = "https://github.com",
) -> str:
    """Returns the reply: verified facts, each linked to its line on the GitHub at `web`, then the
    reasoning marked as such. Facts that do not answer the question follow the line that says no
    source does."""
    parts = [] if answered and facts else [NO_SOURCE]
    if facts:
        bullets = []
        for n, fact in enumerate(facts, 1):
            located = _located(fact["evidence"], trees)
            assert located is not None
            _, tree, path, line = located
            url = f"{web}/{tree['repo']}/blob/{tree['sha']}/{urllib.parse.quote(path)}#L{line}"
            bullets.append(f"- {inline(fact['says'])} [{n}]({url})")
        heading = "**From the sources**" if answered else "**Related in the sources**"
        parts.append(f"{heading}\n\n" + "\n".join(bullets))
    if reasoning:
        parts.append("**Reasoning (not from a source)**\n\n" + quoted(inert(reasoning.strip())))
    return "\n\n".join(parts)


def _model(ctx: Context, mode: ChatMode | None, stage: str) -> str:
    return mode.model if mode else stage_settings(ctx.config).model_for(stage)


def answer(ctx: Context, case: Case) -> Answer:
    """Writes an answer on the case's mode, checks each cited line, then has another model judge
    whether it may go out."""
    chat = ctx.config.chat
    mode = chat.modes.get(case["mode"]) if case["mode"] else None
    verifying = chat.modes[chat.verify_mode] if mode is None and chat.verify_mode else None
    verifier = ctx.agent_for(verifying, {VERIFY})
    models = {WRITE: _model(ctx, mode, WRITE)}
    repo = case["repo"]
    inputs, holds = _prepare(ctx, case, chat.sources)
    trees = disk.read(inputs / "trees.json")
    checking = ctx.store.workdir(DOCUMENT) / "input"
    try:
        # The writer's inputs are removed once it answers; the verifier reads the same trees.
        shutil.copytree(inputs, checking, symlinks=True)
        written = claims.stage(
            ctx,
            inputs,
            WRITE,
            write_validator,
            repo=repo,
            holds=holds,
            agent=ctx.agent_for(mode, {WRITE}),
        )
        facts, cut, reasoning = written["facts"], written["cut"], written["reasoning"]
        if written["kind"] == "ignore":
            return Answer(
                verdict="silent",
                kind="ignore",
                answered=False,
                facts=[],
                cut=[],
                reasoning=None,
                body=None,
                reason="the message asks nothing",
                by=None,
                models=models,
            )
        answered = written["kind"] == "answer" and bool(facts)
        body = render(facts, reasoning, trees, answered, github.web(ctx.config.github.api))
        disk.write(
            checking / "draft.json",
            {"kind": written["kind"], "facts": facts, "reasoning": reasoning, "reply": body},
        )
        models[VERIFY] = _model(ctx, verifying, VERIFY)
        checked = claims.stage(
            ctx,
            checking,
            VERIFY,
            claims.posted_or_dropped(VERIFY, "answer"),
            repo=repo,
            holds=holds,
            agent=verifier,
        )
    finally:
        disk.remove_tree(inputs.parent)
        disk.remove_tree(checking.parent)
    return Answer(
        verdict="recorded" if checked["verdict"] == "post" else "dropped",
        kind=written["kind"],
        answered=answered,
        facts=facts,
        cut=cut,
        reasoning=reasoning,
        body=body,
        reason=checked["reason"],
        by="verifier",
        models=models,
    )
