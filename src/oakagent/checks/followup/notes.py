"""The one note that lists the points still open, edited at each new head."""

from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import signature
from oakagent.basis import (
    clock,
    disk,
    github,
    identity,
    once,
    text,
)
from oakagent.basis.markdown import code, inline
from oakagent.checks.claims import Point
from oakagent.checks.followup.record import DOCUMENT
from oakagent.checks.followup.threads import STATED
from oakagent.checks.followup.verdicts import unbacked
from oakagent.config import Config, Mode
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

WORDS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten")


def worked_on_since(point: Mapping[str, Any], commits: Sequence[Mapping[str, Any]]) -> bool:
    """Returns whether a commit came after the point and its last reply. Before such a commit, a
    reminder would only press the author."""
    times = [c.get("commit", {}).get("committer", {}).get("date") or "" for c in commits]
    last = max([point.get("at") or ""] + [r.get("at") or "" for r in point["replies"]])
    return bool(times) and max(times) > last


def agreed(point: Mapping[str, Any], verdict: Mapping[str, Any]) -> str:
    """Returns the author of the reply `verdict` cites, or "the author" when it cites none of the
    point's replies."""
    return next(
        (r["author"] for r in point["replies"] if r["id"] == verdict.get("reply")), "the author"
    )


def status(point: Mapping[str, Any], verdict: Mapping[str, Any]) -> str:
    """Returns the note's wording for a point still open: who agreed and that the code does not
    have it yet, or that nobody replied."""
    if verdict["verdict"] == "acknowledged":
        return f"{agreed(point, verdict)} agreed; not in the code yet"
    if verdict["verdict"] == "answered":
        return f"{verdict['by']} answered; waits for {point['author']} or a maintainer"
    return "not in the code yet" if point["replies"] else "no reply yet"


def awaited(point: Mapping[str, Any], verdict: Mapping[str, Any], author: str | None) -> str:
    """Returns the note's line for a thread the stage reads as settled that waits for the person
    who left it."""
    where = code(f"{point['path']}:{point['line']}") if point.get("path") else "review"
    if unbacked(verdict):
        said = "read as fixed, not shown in the code"
    elif verdict["verdict"] == "implemented":
        said = "fixed at the head"
    elif verdict["verdict"] == "answered" and verdict.get("by") == author:
        said = "answered by the author"
    else:
        said = verdict["verdict"]
    marked = ", marked 👀 by the author" if point.get("eyes") else ""
    # GitHub hides a thread whose lines changed, so its reviewer may not see it is still open.
    moved = ", on lines that changed since" if point.get("outdated") else ""
    return f"- [{where}]({point.get('url')}) {point['author']}: {said}{marked}{moved}"


def stated(point: Mapping[str, Any], verdict: Mapping[str, Any]) -> str:
    """Returns the note's line for a statement of the description that no longer holds, as the
    check found it, never a rewrite."""
    issue = point["issue"]
    problem = inline(issue["problem"])
    if issue["kind"] == "stale":
        line = f'- "{inline(issue["quote"])}": {problem} (`{issue["evidence"]}`)'
    else:
        line = f"- Not mentioned: {problem} (`{issue['evidence']}`)"
    if verdict["verdict"] == "acknowledged":
        line += f" ({agreed(point, verdict)} agreed; not updated yet)"
    return line


def worded(point: Mapping[str, Any], verdict: Mapping[str, Any]) -> str:
    """Returns the note's line for a statement of a commit message that its change contradicts,
    as the check found it."""
    issue = point["issue"]
    line = (
        f'- `{issue["sha"][:7]}` "{inline(issue["quote"])}": {inline(issue["problem"])} '
        f"(`{issue['evidence']}`)"
    )
    if verdict["verdict"] == "acknowledged":
        line += f" ({agreed(point, verdict)} agreed; not reworded yet)"
    return line


def contradicted(point: Mapping[str, Any], verdict: Mapping[str, Any]) -> str:
    """Returns the note's line for a decision record the change contradicts, as the check found
    it."""
    issue = point["issue"]
    line = (
        f'- "{inline(issue["quote"])}" ({issue["url"]}): {inline(issue["problem"])} '
        f"(`{issue['evidence']}`)"
    )
    if verdict["verdict"] == "acknowledged":
        line += f" ({agreed(point, verdict)} agreed; not changed yet)"
    return line


def note(
    snapshot: Snapshot,
    pr: Mapping[str, Any],
    listed: Sequence[tuple[Point, dict[str, Any]]],
    *,
    config: Config,
    waiting: Sequence[tuple[Point, dict[str, Any]]] = (),
) -> str:
    """Returns one comment for the whole pull request: the head is clean, and the ACK waits on the
    earlier points, the description, the decisions and then the commit messages. Handling a
    point, or a reply that leaves it out, settles it. Threads settled at the head that wait for
    their reviewers follow, though the ACK does not wait on them."""
    author = identity.author(pr)
    review = [(p, v) for p, v in listed if p.get("kind") not in STATED]
    told = [stated(p, v) for p, v in listed if p.get("kind") == "description"]
    chosen = [contradicted(p, v) for p, v in listed if p.get("kind") == "decision"]
    messages = [worded(p, v) for p, v in listed if p.get("kind") == "commit-message"]
    count = len(review)
    lines = []
    for point, verdict in review:
        where = code(f"{point['path']}:{point['line']}") if point.get("path") else "review"
        quote = text.flat(verdict["quote"])
        quote = quote if len(quote) <= 160 else quote[:157].rstrip() + "..."
        lines.append(
            f'- [{where}]({point.get("url")}) {point["author"]}: "{inline(quote)}" '
            f"({status(point, verdict)})"
        )
    counted = (WORDS[count] if count < len(WORDS) else str(count)).lower()
    sections = [
        (name, rows)
        for name, rows in (
            (f"{counted} open point{'s' if count != 1 else ''}", lines),
            ("the description", told),
            ("the decisions", chosen),
            (f"the commit message{'s' if len(messages) != 1 else ''}", messages),
        )
        if rows
    ]
    names = [name for name, _ in sections]
    waits = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    body = (
        "\n".join(sections[0][1])
        if len(sections) == 1
        else "\n\n".join(
            f"{name[0].upper()}{name[1:]}:\n\n" + "\n".join(rows) for name, rows in sections
        )
    )
    if waiting:
        left = len(waiting)
        named = (WORDS[left] if left < len(WORDS) else str(left)) + (
            " thread settled at this head waits for its reviewer"
            if left == 1
            else " threads settled at this head wait for their reviewers"
        )
        rows = "\n".join(awaited(p, v, author) for p, v in waiting)
        them = "it" if left == 1 else "them"
        body += f"\n\n{named} to resolve; the ACK does not wait on {them}:\n\n{rows}"
    return (
        f"@{author} `{snapshot.head[:7]}` is clean; the ACK waits on {waits}:\n\n"
        + body
        + "\n\n"
        + signature.footer(config=config)
    )


def noting(
    ctx: Context,
    snapshot: Snapshot,
    pr: dict[str, Any],
    run: Run,
    state: dict[str, Any],
    still: list[Point],
    pending: list[tuple[Point, dict[str, Any]]],
) -> bool:
    """Records the note to send when the points it lists changed: in the outbox when live, as a
    preview in a dry run. Returns True when a live note waits to be sent."""
    live = ctx.mode is Mode.LIVE
    commits = disk.read(run.root / "commits.json", [])
    # Description and commit message points arise at this head; no later commit is awaited.
    listed = [
        (i, state["verdicts"][i["id"]])
        for i in still
        if i.get("kind") in STATED
        or (worked_on_since(i, commits) and state["verdicts"][i["id"]].get("quote"))
    ]
    previous = state.get("note") or {}
    ids = [i["id"] for i, _ in [*listed, *pending]]
    changed = previous.get("head") != snapshot.head or previous.get("points") != ids
    if not (listed and changed):
        return False
    body = note(snapshot, pr, listed, config=ctx.config, waiting=pending)
    entry: dict[str, Any] = {
        "at": clock.now(),
        "head": snapshot.head,
        "posted": False,
        "body": body,
        "points": ids,
    }
    if live:
        comments = f"/repos/{snapshot.repo}/issues/{snapshot.number}/comments"
        tag = once.marker("note", f"{snapshot.key}@{snapshot.head}:{ids}")
        entry["sending"] = once.outbox(comments, {"body": f"{body}\n{tag}"}, comments, tag)
        if previous.get("posted"):
            entry.update(comment_id=previous["comment_id"], url=previous.get("url"))
    # A dry run shows the note it would write and leaves the posted one as it is.
    state["note" if live else "note_preview"] = entry
    return live


def publish(pipeline: Pipeline, snapshot: Snapshot) -> None:
    """Posts the note left sending at most once, or edits the note already on the pull request. A
    deleted note is posted again."""
    ctx, key = pipeline.ctx, snapshot.key
    document = ctx.store.document(DOCUMENT)
    entry = document.read({})[key]["note"]

    def save() -> None:
        with document.mutate({}) as record:
            record[key]["note"] = entry

    identity.verify(ctx.identity, ctx.github)
    outbox = entry["sending"]
    if entry.get("comment_id"):
        path = f"/repos/{snapshot.repo}/issues/comments/{entry['comment_id']}"
        try:
            ctx.github.request(path, "PATCH", outbox["payload"])
        except github.APIError as error:
            if error.status not in (404, 410):
                raise
            del entry["comment_id"]
            entry.pop("url", None)
        else:
            del entry["sending"]
            entry.update(posted=True, edited=True)
            return save()
    comment = once.deliver(ctx, outbox, save)
    del entry["sending"]
    if comment is None:
        entry["unsent"] = True
    else:
        entry.update(posted=True, comment_id=comment["id"], url=comment.get("html_url"))
    save()
