"""The check that a pull request's head does not contradict a decision in force at its base."""

import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, identity, repository, text
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Store
from oakagent.checks import claims, sweep
from oakagent.checks.claims import Issue, Point
from oakagent.checks.service import Phase, Service, at
from oakagent.memory import decisions
from oakagent.memory.decisions import Found, Record
from oakagent.review import context, crosscheck
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

DOCUMENT = "decisions"
# Why an ACK waits until the head was checked against the decisions.
UNCHECKED = "decisions not checked yet"


class Contradiction(Issue):
    """A claim that the head contradicts a decision record. `quote` is whole sentences of the
    record at `decision`, and `url` links the record at the base."""

    decision: str
    url: str


def quoted(quote: Any, decision: str) -> bool:
    """Returns whether `quote` is one or more consecutive whole sentences of the decision
    text."""
    said = decisions.sentences(decision)
    wanted = claims.flat(quote) if isinstance(quote, str) else ""
    return any(
        " ".join(said[i:j]) == wanted for i in range(len(said)) for j in range(i + 1, len(said) + 1)
    )


def check_validator(offered: dict[str, Record], touched: set[str]) -> Any:
    """Returns a validator that accepts the checker's issues only when each names an offered
    record, quotes its decision word for word and cites a line the diff adds. An issue against a
    record in `touched` passes unvalidated, since `check` drops it."""

    def validate(value: Any, work: Path) -> Any:
        issues = value.get("issues") if isinstance(value, dict) else None
        if not isinstance(issues, list):
            raise errors.ContractError("comment-decisions needs an issues list")
        added = {
            (path, line)
            for path, line, side in repository.anchors(repository.read_patch(work / "diff.patch"))
            if side == "RIGHT"
        }
        for index, issue in enumerate(issues):
            with errors.located(f"issues[{index}]"):
                path = issue.get("decision") if isinstance(issue, dict) else None
                record = offered.get(path) if isinstance(path, str) else None
                if record is None:
                    raise errors.ContractError("each issue names a decision it was offered")
                # A claim against a record the pull request changes is dropped unread, so it
                # is not validated.
                if path in touched:
                    continue
                if not quoted(issue.get("quote"), record.decision):
                    raise errors.ContractError(
                        "each issue quotes whole sentences of its decision word for word"
                    )
                if not claims.two_lines(issue.get("problem")):
                    raise errors.ContractError("each issue states its problem in at most two lines")
                evidence = issue.get("evidence")
                if not isinstance(evidence, str) or not claims.cited(evidence, work):
                    raise errors.ContractError("each issue cites path:line in repo/")
                where, _, line = evidence.rpartition(":")
                if (where, int(line)) not in added:
                    raise errors.ContractError("each issue cites a line of the diff at the head")
        return value

    return validate


def changed(git: repository.Repository, snapshot: Snapshot, offered: dict[str, Record]) -> set[str]:
    """Returns the records the pull request deletes or renames, or whose status or decision text
    it changes, since it left its base."""
    out = git.git("diff", "--name-status", "-z", "-M", f"{snapshot.base}...{snapshot.head}")
    fields = out.split("\0")
    named: list[tuple[str, str]] = []
    # Each entry is its status and path; a rename or copy names the old path, then the new one.
    while len(fields) > 1 and fields[0]:
        named.append((fields[0], fields[1]))
        fields = fields[3:] if fields[0][:1] in "RC" else fields[2:]
    found = set()
    for status, path in named:
        record = offered.get(path)
        if record is None:
            continue
        if status != "M":
            found.add(path)
            continue
        try:
            now = decisions.parse(path, git.git("show", f"{snapshot.head}:{path}"))
        except errors.ContractError:
            found.add(path)
            continue
        if (now.status, claims.flat(now.decision)) != (record.status, claims.flat(record.decision)):
            found.add(path)
    return found


def check(
    ctx: Context,
    snapshot: Snapshot,
    source: Path,
    concepts: dict[str, str],
    offered: dict[str, Record],
    urls: dict[str, str],
    touched: set[str],
    *,
    holds: Visibility,
) -> tuple[list[Contradiction], list[Contradiction], list[Contradiction]]:
    """Returns the issues the checker reports against records the pull request leaves alone that
    an independent verifier and then a checker of another model confirm at the head, the issues
    they dismissed, and the issues against records the pull request changes. Those last issues
    are dropped unchecked. Raises when no other checker answers."""
    meta = {
        "repo": snapshot.repo,
        "number": snapshot.number,
        "head_sha": snapshot.head,
        "base_sha": snapshot.base,
    }

    def workspace(payload: Mapping[str, Any] | None = None) -> Path:
        inputs = ctx.store.workdir(DOCUMENT) / "input"
        inputs.mkdir()
        shutil.copytree(source / "head", inputs / "repo")
        (inputs / "diff.patch").write_text((source / "diff.patch").read_text())
        (inputs / "decisions").mkdir()
        for path, concept in concepts.items():
            (inputs / "decisions" / path.replace("/", "-")).write_text(concept)
        disk.write(inputs / "meta.json", meta)
        if payload is not None:
            disk.write(inputs / "issues.json", payload)
        return inputs

    found = claims.stage(
        ctx,
        workspace(),
        "comment-decisions",
        check_validator(offered, touched),
        repo=snapshot.repo,
        holds=holds,
    )
    said = [
        Contradiction(
            id=f"issue-{n}",
            decision=i["decision"],
            quote=i.get("quote"),
            problem=str(i.get("problem") or "").strip(),
            evidence=i.get("evidence"),
            url=urls[i["decision"]],
        )
        for n, i in enumerate(found["issues"], 1)
    ]
    # A pull request that changes a decision changes it on purpose.
    dropped = [c for c in said if c["decision"] in touched]
    issues = [c for c in said if c not in dropped]
    result = claims.confirm(
        ctx,
        issues,
        workspace,
        verifier="comment-decisions-verify",
        verify=claims.verdicts("comment-decisions-verify", [i["id"] for i in issues]),
        crosschecker="comment-decisions-crosscheck",
        repo=snapshot.repo,
        holds=holds,
        untrusted=crosscheck.untrusted(source),
    )
    return result.kept, result.dismissed, dropped


def current(entry: dict[str, Any], snapshot: Snapshot, records: str | None = None) -> bool:
    """Returns whether the entry was checked at this head against these records. Without the
    records' digest, the same base commit stands for the same records."""
    if not entry or entry.get("head") != snapshot.head:
        return False
    if records is None:
        return entry.get("base") == snapshot.base
    return entry.get("records") == records


def published(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> dict[str, Any] | None:
    """Returns the stored entry, or an empty one, when the check speaks on the pull request;
    None otherwise."""
    ctx = pipeline.ctx
    if not sweep.speaks(ctx.config.decisions, snapshot.repo):
        return None
    return ctx.store.document(DOCUMENT).read({}).get(snapshot.key) or {}


def blocker(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> str | None:
    """Returns why an ACK waits on the decisions, or None. A contradiction found at the head is
    not a reason here: the note of open points asks about it, and that note holds the ACK."""
    entry = published(pipeline, snapshot, pr)
    if entry is not None and not current(entry, snapshot):
        return UNCHECKED
    return None


def points(pipeline: Pipeline, snapshot: Snapshot, pr: dict[str, Any]) -> list[Point]:
    """Returns the decisions this head contradicts as open points. Each point is settled by a
    change or by the author or a maintainer saying it stays."""
    entry = published(pipeline, snapshot, pr)
    if not entry or not current(entry, snapshot):
        return []
    author = identity.author(pr)
    items = []
    for i in entry["issues"]:
        key = text.digest([i["decision"], claims.flat(i["quote"]), i["problem"]])[:12]
        items.append(
            claims.open_point(
                id=f"decision-{key}",
                kind="decision",
                issue=i,
                author=author,
                body=(
                    f'This change contradicts "{claims.flat(i["quote"])}" ({i["url"]}): '
                    f"{i['problem']} ({i['evidence']})"
                ),
                at=entry.get("at"),
            )
        )
    return items


def read(ctx: Context, snapshot: Snapshot) -> tuple[repository.Repository, Found]:
    """Fetches the base and head, and returns the clone with the decision records found at the
    base."""
    git = context.clone(ctx, snapshot.repo)
    git.fetch(refs=(snapshot.base, snapshot.head))
    return git, decisions.discover(git, snapshot.base, ctx.config.decisions.paths)


def run(pipeline: Pipeline, queue: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Checks at most `per_tick` reviewed heads not checked yet against the decisions in force at
    their base, so a new head or a change in those decisions is checked again. The results are
    only recorded, never posted here."""
    ctx = pipeline.ctx
    settings = ctx.config.decisions
    done: list[tuple[str, dict[str, Any]]] = []
    checks = 0
    document = ctx.store.document(DOCUMENT)
    failures = sweep.Failures(ctx.store, DOCUMENT, ctx.config.tick.interval_secs)
    with ctx.store.lock("checks/decisions", timeout=10):
        reviewed = sweep.reviewed(pipeline, queue, settings, ("head", "diff.patch"))
        for pr, snapshot, source in failures.last(reviewed, lambda r: r[1].key):
            previous = document.read({}).get(snapshot.key) or {}
            if current(previous, snapshot):
                continue
            fetched = None
            with sweep.attempted("decisions not read", snapshot.key):
                fetched = read(ctx, snapshot)
            if fetched is None:
                continue
            git, found = fetched
            force = decisions.in_force(found)
            digest = decisions.digest(force)
            if current(previous, snapshot, digest):
                if previous.get("base") != snapshot.base:
                    with document.mutate({}) as record:
                        record[snapshot.key] = previous | {"base": snapshot.base}
                continue
            disk.write(source / "decision-warnings.json", list(found.warnings))
            claimed = [], [], []
            if force:
                case = [snapshot.head, digest]
                if checks >= settings.per_tick or failures.waiting(snapshot.key, case):
                    continue
                checks += 1
                claimed = None
                with failures.attempt("decisions check failed", snapshot.key, case):
                    web = (pr["base"].get("repo") or {}).get("html_url")
                    if not web:
                        raise errors.Error("the base repository has no web address")
                    at = git.git("show", "-s", "--format=%cI", snapshot.base)
                    concepts = {r.path: decisions.concept(r, web, snapshot.base, at) for r in force}
                    urls = {r.path: decisions.source_url(r, web, snapshot.base) for r in force}
                    offered = {r.path: r for r in force}
                    claimed = check(
                        ctx,
                        snapshot,
                        source,
                        concepts,
                        offered,
                        urls,
                        changed(git, snapshot, offered),
                        holds=context.visibility(pr),
                    )
                if claimed is None:
                    continue
            issues, dismissed, dropped = claimed
            result = {
                "head": snapshot.head,
                "base": snapshot.base,
                "records": digest,
                "read": [{"path": r.path, "status": r.status} for r in found.records],
                "at": clock.now(),
                "issues": issues,
                "dismissed": dismissed,
                "dropped": dropped,
                "run": str(source),
                "history": previous.get("history", [])
                + sweep.earlier(previous, ("head", "base", "at", "issues")),
            }
            done.append(sweep.record(document, snapshot.key, result))
    return done


def summary(store: Store) -> dict[str, int]:
    """Returns the decision counts for the tick's totals: checked heads, and those contradicted."""
    return sweep.tally(store, DOCUMENT, "contradicted")


def _line(key: str, entry: Mapping[str, Any]) -> str:
    return f"decisions {'contradicted' if entry['issues'] else 'consistent'}: {at(key, entry)}"


SERVICE = Service(
    "decisions checks", Phase.BEFORE, lambda pipeline, queue: run(pipeline, queue), _line
)
