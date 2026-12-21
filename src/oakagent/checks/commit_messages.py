"""The check that each commit's message describes its own change and follows the base's
contributing guide."""

import functools
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, text
from oakagent.basis.markdown import code
from oakagent.basis.privacy import Visibility
from oakagent.basis.repository import Repository
from oakagent.basis.store import Store
from oakagent.checks import claims, sweep
from oakagent.checks.claims import Issue, Point
from oakagent.checks.service import Phase, Service
from oakagent.review import context, crosscheck
from oakagent.review.pipeline import Pipeline
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

DOCUMENT = "commit-messages"
# Why an ACK waits until the message of every commit at its head was checked.
UNCHECKED = "commit messages not checked yet"
GUIDES = ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md")
AVOID = re.compile(r"\b(?:avoid|don't|do not|never|no)\b", re.I)
# `ci:` or `docs:` can name a component, as `nix:` does; with a scope they are a type.
TYPED = re.compile(
    r"(?:(?:feat|fix|chore|refactor|perf|style|revert)(?:\([^)]*\))?"
    r"|(?:docs|tests?|ci|build)\([^)]*\))!?:\s"
)


def check_validator(message: str) -> Any:
    """Returns a validator that accepts the checker's issues only when each quotes `message` word
    for word, states its problem in at most two lines and cites a line of the tree."""

    def validate(value: Any, work: Path) -> Any:
        issues = value.get("issues") if isinstance(value, dict) else None
        if not isinstance(issues, list):
            raise errors.ContractError("comment-commits needs an issues list")
        for index, issue in enumerate(issues):
            with errors.located(f"issues[{index}]"):
                if not isinstance(issue, dict):
                    raise errors.ContractError("each issue is an object")
                quote = issue.get("quote")
                if (
                    not isinstance(quote, str)
                    or not claims.flat(quote)
                    or claims.flat(quote) not in claims.flat(message)
                ):
                    raise errors.ContractError("each issue quotes the commit message word for word")
                if not claims.two_lines(issue.get("problem")):
                    raise errors.ContractError("each issue states its problem in at most two lines")
                if not isinstance(issue.get("evidence"), str) or not claims.cited(
                    issue["evidence"], work
                ):
                    raise errors.ContractError("each issue cites path:line in repo/")
        return value

    return validate


def guide(git: Repository, base: str) -> tuple[str, str] | None:
    """Returns the base's contributing guide as (path, text), or None. The guide is read at the
    base because a pull request does not get to change the rules its own messages are held to."""
    for path in GUIDES:
        try:
            return path, git.git("show", f"{base}:{path}")
        except errors.Error:
            continue
    return None


def subject(message: str, rules: tuple[str, str] | None) -> list[Issue]:
    """Flags a `feat:`-style type prefix on the subject line when the contributing guide asks to
    avoid one. The prefix is matched, not judged by a model. The subject's length is left to the
    people reviewing."""
    if not rules:
        return []
    path, said = rules
    line = (message.strip().splitlines() or [""])[0].strip()
    # Only a guide that asks to avoid the form counts against it; some guides ask for it.
    avoid = next(
        (n for n, row in enumerate(said.splitlines(), 1) if "feat(" in row and AVOID.search(row)),
        None,
    )
    typed = TYPED.match(line)
    if not typed or avoid is None:
        return []
    return [
        Issue(
            id="subject-prefix",
            quote=line,
            evidence=f"{path}:{avoid}",
            problem=f"{code(typed.group(0).strip())} is a type prefix, which {path} asks to avoid; "
            "a component prefix is fine.",
        )
    ]


def materialize(git: Repository, sha: str, inputs: Path) -> None:
    """Writes the commit's own change against its parent, and the tree it leaves, into
    `inputs`."""
    git.snapshot(sha, inputs / "repo")
    (inputs / "diff.patch").write_text(git.diff(git.parent(sha), sha))


def workspace(
    store: Store, prepared: Path, commit: dict[str, Any], payload: Mapping[str, Any] | None = None
) -> Path:
    """Copies the prepared commit inputs into a fresh workspace for one stage, adding the commit
    and, for a verifier, the issues it rules on. `claims.stage` removes the workspace once the
    stage ends."""
    inputs = store.workdir(DOCUMENT) / "input"
    shutil.copytree(prepared, inputs)
    disk.write(inputs / "commit.json", commit)
    if payload is not None:
        disk.write(inputs / "issues.json", payload)
    return inputs


def check(
    pipeline: Pipeline,
    git: Repository,
    commit: dict[str, Any],
    repo: str,
    *,
    holds: Visibility,
    untrusted: bool,
) -> tuple[list[Issue], list[Issue]]:
    """Returns the issues the checker reports against the commit's message that an independent
    verifier and then a checker of another model confirm, and the issues they dismissed. Raises
    when no other checker answers."""
    prepared = pipeline.ctx.store.workdir(DOCUMENT)
    try:
        materialize(git, commit["sha"], prepared)
        return confirmed(pipeline, prepared, commit, repo, holds=holds, untrusted=untrusted)
    finally:
        disk.remove_tree(prepared)


def confirmed(
    pipeline: Pipeline,
    prepared: Path,
    commit: dict[str, Any],
    repo: str,
    *,
    holds: Visibility,
    untrusted: bool,
) -> tuple[list[Issue], list[Issue]]:
    """Works as `check`, on a commit already written to `prepared`."""
    ctx = pipeline.ctx
    inputs = functools.partial(workspace, ctx.store, prepared, commit)
    found = claims.stage(
        ctx, inputs(), "comment-commits", check_validator(commit["message"]), repo=repo, holds=holds
    )
    issues = [
        Issue(
            id=f"issue-{n}",
            quote=i["quote"],
            problem=i["problem"].strip(),
            evidence=i["evidence"],
        )
        for n, i in enumerate(found["issues"], 1)
    ]
    result = claims.confirm(
        ctx,
        issues,
        inputs,
        verifier="comment-commits-verify",
        verify=claims.verdicts("comment-commits-verify", [i["id"] for i in issues]),
        crosschecker="comment-commits-crosscheck",
        repo=repo,
        holds=holds,
        untrusted=untrusted,
    )
    return result.kept, result.dismissed


def superseded(source: Path) -> set[str]:
    """Returns the commits the run's rebase notice names as older copies of commits that landed
    on the base. Their messages are asked about at the newer copy, and the notice already tells
    the author."""
    claims = [
        c["evidence"].get("claim", "")
        for c in disk.read(source / "candidates.json", {}).get("post", [])
        if c.get("evidence", {}).get("kind") == "history"
    ]
    return {
        old for claim in claims for old in re.findall(r"\b([0-9a-f]{40}) -> [0-9a-f]{40}\b", claim)
    }


def asked(source: Path) -> list[dict[str, Any]]:
    """Returns the commits at the run's head whose messages the pull request answers for. Its
    older copies of commits that landed on the base are left to the rebase notice."""
    older = superseded(source)
    return [c for c in disk.read(source / "commits.json", []) if c["sha"] not in older]


def published(pipeline: Pipeline, repo: str) -> bool:
    """Returns whether the commit message check posts on this repository's pull requests."""
    return sweep.speaks(pipeline.ctx.config.commit_messages, repo)


def blocker(pipeline: Pipeline, snapshot: Snapshot, run: Run) -> str | None:
    """Returns why an ACK waits on the commit messages, or None once every commit at the head was
    checked. An issue of a checked message is an open point of the note, which holds the ACK."""
    if not published(pipeline, snapshot.repo):
        return None
    record = pipeline.ctx.store.document(DOCUMENT).read({})
    unchecked = any(f"{snapshot.repo}@{c['sha']}" not in record for c in asked(run.root))
    return UNCHECKED if unchecked else None


def points(pipeline: Pipeline, snapshot: Snapshot, run: Run) -> list[Point]:
    """Returns the issues of the checked messages of the commits at this head as open
    points."""
    if not published(pipeline, snapshot.repo):
        return []
    record = pipeline.ctx.store.document(DOCUMENT).read({})
    items = []
    for c in asked(run.root):
        entry = record.get(f"{snapshot.repo}@{c['sha']}") or {}
        for i in entry.get("issues", []):
            key = text.digest([c["sha"], claims.flat(i["quote"]), i["problem"]])[:12]
            items.append(
                claims.open_point(
                    id=f"commit-{key}",
                    kind="commit-message",
                    issue=i | {"sha": c["sha"]},
                    author=None,
                    body=f'The message of {c["sha"][:7]} says "{claims.flat(i["quote"])}", '
                    f"but {i['problem']} ({i['evidence']})",
                    at=entry.get("at"),
                )
            )
    return items


def run(pipeline: Pipeline, queue: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Checks at most `per_tick` commits of reviewed heads that were never checked, oldest pull
    request first and those that failed before last."""
    ctx = pipeline.ctx
    settings = ctx.config.commit_messages
    done: list[tuple[str, dict[str, Any]]] = []
    document = ctx.store.document(DOCUMENT)
    failures = sweep.Failures(ctx.store, DOCUMENT, ctx.config.tick.interval_secs)
    with ctx.store.lock("checks/commit-messages", timeout=10):
        record = document.read({})
        unchecked: dict[str, tuple[dict[str, Any], Snapshot, Path, dict[str, Any]]] = {}
        for pr, snapshot, source in sweep.reviewed(pipeline, queue, settings):
            for c in asked(source):
                key = f"{snapshot.repo}@{c['sha']}"
                if key not in record:
                    unchecked.setdefault(key, (pr, snapshot, source, c))
        # A commit is checked against its message alone; the head only resets its failures.
        due = [
            k
            for k in failures.last(unchecked, str)
            if not failures.waiting(k, unchecked[k][1].head)
        ]
        rules: dict[tuple[str, str], tuple[Repository, tuple[str, str] | None]] = {}
        for key in due[: settings.per_tick]:
            pr, snapshot, source, c = unchecked[key]
            repo = snapshot.repo
            if (repo, snapshot.base) not in rules:
                git = context.clone(ctx, repo)
                rules[repo, snapshot.base] = git, guide(git, snapshot.base)
            git, guided = rules[repo, snapshot.base]
            said = (c.get("commit") or {}).get("message", "")
            commit = {"sha": c["sha"], "message": said}
            found = None
            with failures.attempt("commit message check failed", key, snapshot.head):
                found = check(
                    pipeline,
                    git,
                    commit,
                    repo,
                    holds=context.visibility(pr),
                    untrusted=crosscheck.untrusted(source),
                )
            if found is None:
                continue
            issues, dismissed = found
            result = {
                "pr": snapshot.number,
                "at": clock.now(),
                "issues": subject(said, guided) + issues,
                "dismissed": dismissed,
                "run": str(source),
            }
            done.append(sweep.record(document, key, result))
    return done


def summary(store: Store) -> dict[str, int]:
    """Returns the commit message counts for the tick's totals: checked, and those with an issue."""
    return sweep.tally(store, DOCUMENT, "contradicted")


def _line(key: str, entry: Mapping[str, Any]) -> str:
    found = f" ({len(entry['issues'])})" if entry["issues"] else ""
    state = "contradicted" if entry["issues"] else "holds"
    return f"commit message {state}: {key[: key.index('@') + 8]}{found}"


SERVICE = Service(
    "commit message checks", Phase.AFTER, lambda pipeline, queue: run(pipeline, queue), _line
)
