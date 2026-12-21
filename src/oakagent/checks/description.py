"""The check that a pull request's description still matches the changes its head makes."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, identity, text
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Store
from oakagent.checks import claims, sweep
from oakagent.checks.claims import Issue, Point
from oakagent.checks.service import Phase, Service, at
from oakagent.review import context, crosscheck
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

KINDS = ("stale", "missing")
DOCUMENT = "descriptions"
# Why an ACK waits until the description of its head was checked.
UNCHECKED = "description not checked yet"


class Stale(Issue):
    """A claim that the description is stale or missing something. A `missing` claim may leave
    `quote` empty, since it has nothing of the description to quote."""

    kind: str


def check_validator(body: str, commits: list[dict[str, Any]]) -> Any:
    """Returns a validator that accepts the checker's issues only when each is stale or missing,
    cites the tree or a commit, and quotes `body` word for word if stale. Any issue requires a
    corrected description that differs from `body`."""

    def validate(value: Any, work: Path) -> Any:
        issues = value.get("issues") if isinstance(value, dict) else None
        if not isinstance(issues, list):
            raise errors.ContractError("comment-description needs an issues list")
        for index, issue in enumerate(issues):
            with errors.located(f"issues[{index}]"):
                if not isinstance(issue, dict) or issue.get("kind") not in KINDS:
                    raise errors.ContractError("each issue is stale or missing")
                if not claims.two_lines(issue.get("problem")):
                    raise errors.ContractError("each issue states its problem in at most two lines")
                quote = issue.get("quote") or ""
                if issue["kind"] == "stale" and (
                    not isinstance(quote, str)
                    or not claims.flat(quote)
                    or claims.flat(quote) not in claims.flat(body)
                ):
                    raise errors.ContractError("a stale issue quotes the description word for word")
                if not isinstance(issue.get("evidence"), str) or not claims.cited(
                    issue["evidence"], work, commits
                ):
                    raise errors.ContractError(
                        "each issue cites path:line in repo/ or a commit of the pull request"
                    )
        proposed = value.get("proposed")
        if issues and (
            not isinstance(proposed, str)
            or not proposed.strip()
            or claims.flat(proposed) == claims.flat(body)
        ):
            raise errors.ContractError("a stale description comes with a corrected one")
        return value

    return validate


def verify_validator(ids: list[str]) -> Any:
    """Returns a validator that accepts the verifier's answer when it rules on every one of `ids`
    and judges the corrected description accurate or not."""

    def validate(value: Any, work: Path) -> Any:
        claims.verdicts_ok(value, ids, "comment-description-verify")
        proposed = value.get("proposed")
        if not isinstance(proposed, dict) or not isinstance(proposed.get("accurate"), bool):
            raise errors.ContractError("the suggested description is judged accurate or not")
        return value

    return validate


def check(
    ctx: Context, snapshot: Snapshot, source: Path, title: str, body: str, *, holds: Visibility
) -> tuple[list[Stale], list[Stale], str | None]:
    """Returns the issues the checker reports that an independent verifier and then a checker of
    another model confirm at the head, the issues they dismissed, and the corrected description
    when it is accurate. Raises when no other checker answers."""
    commits = [
        {"sha": c["sha"], "message": (c.get("commit") or {}).get("message", "")}
        for c in disk.read(source / "commits.json", [])
    ]
    meta = {"repo": snapshot.repo, "number": snapshot.number, "head_sha": snapshot.head}

    def workspace(payload: Mapping[str, Any] | None = None) -> Path:
        texts = {"title.txt": title, "description.md": body}
        data = {"commits.json": commits, "meta.json": meta}
        data |= {"issues.json": payload} if payload is not None else {}
        return claims.workspace(ctx, DOCUMENT, source, texts, data)

    found = claims.stage(
        ctx,
        workspace(),
        "comment-description",
        check_validator(body, commits),
        repo=snapshot.repo,
        holds=holds,
    )
    issues = [
        Stale(
            id=f"issue-{n}",
            kind=i["kind"],
            quote=i.get("quote") or "",
            problem=i["problem"].strip(),
            evidence=i["evidence"],
        )
        for n, i in enumerate(found["issues"], 1)
    ]
    result = claims.confirm(
        ctx,
        issues,
        workspace,
        verifier="comment-description-verify",
        verify=verify_validator([i["id"] for i in issues]),
        crosschecker="comment-description-crosscheck",
        extra={"proposed": found.get("proposed")},
        repo=snapshot.repo,
        holds=holds,
        untrusted=crosscheck.untrusted(source),
    )
    # The suggestion is left out when an issue was dismissed, since it would fix that issue too,
    # and when the verifier judged it inaccurate.
    kept, dismissed = result.kept, result.dismissed
    accurate = bool(kept) and not dismissed and result.verified["proposed"]["accurate"]
    return kept, dismissed, found["proposed"] if accurate else None


def current(entry: dict[str, Any], snapshot: Snapshot, body: str) -> bool:
    """Returns whether `entry` checked this head and this description text. An edit of the
    description that only reflows its text keeps the entry current."""
    return (
        bool(entry)
        and entry.get("head") == snapshot.head
        and entry.get("description") == text.digest(claims.flat(body))
    )


def published(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> dict[str, Any] | None:
    """Returns the stored entry, or an empty one, when the check speaks on the pull request and
    its description is not empty; None otherwise."""
    ctx = pipeline.ctx
    body = pr.get("body") or ""
    if not sweep.speaks(ctx.config.description, snapshot.repo) or not body.strip():
        return None
    return ctx.store.document(DOCUMENT).read({}).get(snapshot.key) or {}


def blocker(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> str | None:
    """Returns why an ACK waits on the description, or None. An issue of a checked description
    is no reason: the ACK names it."""
    entry = published(pipeline, snapshot, pr)
    if entry is not None and not current(entry, snapshot, pr.get("body") or ""):
        return UNCHECKED
    return None


def points(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> list[Point]:
    """Returns the issues of the checked description of this head as open points. Each point is
    settled by editing the description or by the author or a maintainer saying it stays."""
    entry = published(pipeline, snapshot, pr)
    if not entry or not current(entry, snapshot, pr.get("body") or ""):
        return []
    author = identity.author(pr)
    items = []
    for i in entry["issues"]:
        key = text.digest([i["kind"], claims.flat(i["quote"]), i["problem"]])[:12]
        if i["kind"] == "stale":
            said = f'The description says "{claims.flat(i["quote"])}", but {i["problem"]}'
        else:
            said = f"Not mentioned in the description: {i['problem']}"
        items.append(
            claims.open_point(
                id=f"description-{key}",
                kind="description",
                issue=i,
                author=author,
                body=f"{said} ({i['evidence']})",
                at=entry.get("at"),
            )
        )
    return items


def run(pipeline: Pipeline, queue: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Checks at most `per_tick` reviewed heads whose description was not checked at that head
    yet, so a new head or an edited description is checked again. The results are only recorded,
    never posted here."""
    ctx = pipeline.ctx
    settings = ctx.config.description
    done: list[tuple[str, dict[str, Any]]] = []
    checks = 0
    document = ctx.store.document(DOCUMENT)
    failures = sweep.Failures(ctx.store, DOCUMENT, ctx.config.tick.interval_secs)
    with ctx.store.lock("checks/descriptions", timeout=10):
        reviewed = sweep.reviewed(pipeline, queue, settings, ("head", "diff.patch"))
        for pr, snapshot, source in failures.last(reviewed, lambda r: r[1].key):
            body = pr.get("body") or ""
            previous = document.read({}).get(snapshot.key) or {}
            if current(previous, snapshot, body):
                continue
            found = [], [], None
            if body.strip():
                case = [snapshot.head, text.digest(claims.flat(body))]
                if checks >= settings.per_tick or failures.waiting(snapshot.key, case):
                    continue
                checks += 1
                found = None
                with failures.attempt("description check failed", snapshot.key, case):
                    title, holds = pr.get("title") or "", context.visibility(pr)
                    found = check(ctx, snapshot, source, title, body, holds=holds)
                if found is None:
                    continue
            issues, dismissed, proposed = found
            result = {
                "head": snapshot.head,
                "description": text.digest(claims.flat(body)),
                "at": clock.now(),
                "issues": issues,
                "dismissed": dismissed,
                "proposed": proposed,
                "run": str(source),
                "history": previous.get("history", [])
                + sweep.earlier(previous, ("head", "at", "issues")),
            }
            done.append(sweep.record(document, snapshot.key, result))
    return done


def summary(store: Store) -> dict[str, int]:
    """Returns the description counts for the tick's totals: checked, and those out of date."""
    return sweep.tally(store, DOCUMENT, "out_of_date")


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"description {'out of date' if entry['issues'] else 'current'}: {at(key, entry)}"


SERVICE = Service(
    "description checks", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line
)
