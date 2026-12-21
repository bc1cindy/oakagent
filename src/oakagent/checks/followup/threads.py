"""The review points of a pull request as GitHub shows them: its threads, its reviews and the issues
the side checks found, with what people replied."""

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from oakagent.basis import (
    disk,
    errors,
    github,
    identity,
    once,
)
from oakagent.checks import commit_messages, decisions, description
from oakagent.checks.claims import Point, Reply
from oakagent.config import Config, Running
from oakagent.review import questions, recheck, repro
from oakagent.review.pipeline import Pipeline
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

FORMAL = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")

# The kinds of points a check found rather than a reviewer: the description, decisions and
# commit messages.
STATED = ("description", "decision", "commit-message")

SAID_LIMIT = 1200


def requests(reviews: Sequence[Mapping[str, Any]], *, login: str | None = None) -> dict[str, Any]:
    """Returns each reviewer whose standing verdict is a request for changes, with that review and
    the ids of every review they submitted from it on. A later plain comment does not withdraw the
    request."""
    standing: dict[str, dict[str, Any] | None] = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        who = str(identity.author(review))
        if who == login:
            continue
        if review.get("state") in FORMAL:
            standing[who] = (
                {"review": review, "ids": {review["id"]}}
                if review["state"] == "CHANGES_REQUESTED"
                else None
            )
        elif (held := standing.get(who)) is not None:
            held["ids"].add(review["id"])
    return {who: value for who, value in standing.items() if value}


def reply(c: Mapping[str, Any]) -> Reply:
    """Returns the `Reply` a GitHub comment gives, with `None` where GitHub left a field out."""
    return Reply(
        id=c["id"],
        author=identity.author(c),
        association=c.get("author_association"),
        body=c.get("body", ""),
        at=c.get("created_at"),
    )


def person(c: Mapping[str, Any], me: identity.Identity) -> bool:
    """Returns whether a person wrote the comment: neither the bot itself nor any other bot."""
    return not identity.is_self(c, me) and (c.get("user") or {}).get("type") != "Bot"


def asks(thread: Sequence[Mapping[str, Any]], me: identity.Identity) -> bool:
    """Returns whether the last word in a thread is a person's that names the bot outside quoted
    lines. Only the bot's replies to what people say to it answer; its other notes, such as the
    one that resolves a thread, do not."""
    spoke = [
        c
        for c in sorted(thread, key=lambda c: c.get("created_at") or "")
        if person(c, me) or (identity.is_self(c, me) and once.carries(c.get("body"), "reply"))
    ]
    if not spoke or identity.is_self(spoke[-1], me):
        return False
    lines = (spoke[-1].get("body") or "").splitlines()
    spoken = "\n".join(line for line in lines if not line.lstrip().startswith(">"))
    return bool(identity.named(me.login).search(spoken))


def settled_by(thread: Mapping[str, Any], author: str | None, me: identity.Identity) -> bool:
    """Returns whether a resolved thread was resolved by someone who settles it: a person other
    than the pull request's author. The author, the bot itself, any other bot (a workflow token
    acts as one), or a resolver GitHub no longer names, settles nothing."""
    by = thread.get("resolvedBy") or {}
    login = str(by.get("login") or "")
    bot = by.get("__typename") == "Bot" or login.endswith("[bot]")
    return bool(login) and not bot and login not in (author, me.login)


def points(
    github: github.Client,
    me: identity.Identity,
    snapshot: Snapshot,
    author: str | None = None,
    again: Collection[int] = (),
) -> list[Point]:
    """Returns the unresolved review threads, the threads other than the author's own that nobody
    who settles them resolved, the threads of the comments in `again`, whose findings the review
    of the head raised again, and the requests of each reviewer who requested changes: the words
    of that review and its threads, resolved or not, since anyone can press resolve. `waits` marks
    an unresolved thread a person left, which that person may be the one to resolve."""
    repo, n = snapshot.repo, snapshot.number
    inline = github.pages(f"/repos/{repo}/pulls/{n}/comments")
    threads = {
        t["comments"]["nodes"][0]["databaseId"]: t
        for t in github.threads(repo, n)
        if t["comments"]["nodes"]
    }
    resolved = {k: t["isResolved"] for k, t in threads.items()}
    asked = requests(github.pages(f"/repos/{repo}/pulls/{n}/reviews"), login=me.login)
    theirs = {review for value in asked.values() for review in value["ids"]}
    roots = [c for c in inline if not c.get("in_reply_to_id")]
    refound = {c.get("in_reply_to_id") or c["id"] for c in inline if c["id"] in again}
    result: list[Point] = []
    for root in roots:
        # The author may resolve any thread; only the code or someone else settles what another
        # left, though the author's own note is theirs to settle. A finding found again at the
        # head is there, whoever resolved it.
        own = author is not None and identity.author(root) == author
        if (
            resolved.get(root["id"])
            and root.get("pull_request_review_id") not in theirs
            and root["id"] not in refound
            and (own or settled_by(threads[root["id"]], author, me))
        ):
            continue
        # The bot's own replies, its reminders included, never answer a point.
        replies = [
            reply(c)
            for c in inline
            if c.get("in_reply_to_id") == root["id"] and not identity.is_self(c, me)
        ]
        point = Point(
            id=f"thread-{root['id']}",
            comment_id=root["id"],
            author=identity.author(root),
            association=root.get("author_association"),
            path=root.get("path"),
            line=root.get("line") or root.get("original_line"),
            commit=root.get("original_commit_id") or root.get("commit_id"),
            hunk=root.get("diff_hunk"),
            body=repro.unstated(root.get("body")),
            replies=replies,
            at=root.get("created_at"),
            url=root.get("html_url"),
        )
        if not resolved.get(root["id"]) and person(root, me):
            point["waits"] = True
        if asks([c for c in inline if c.get("in_reply_to_id") == root["id"]], me):
            point["asked"] = True
        if (threads.get(root["id"]) or {}).get("isOutdated"):
            point["outdated"] = True
        if resolved.get(root["id"]) and (by := (threads[root["id"]].get("resolvedBy") or {})):
            point["resolved_by"] = str(by.get("login") or "")
        result.append(point)
    conversation = github.pages(f"/repos/{repo}/issues/{n}/comments")
    for who, value in asked.items():
        review = value["review"]
        if not (review.get("body") or "").strip():
            continue
        # A range-diff or coverage bot writes in the conversation on every push; it answers nothing.
        replies = [
            reply(c)
            for c in conversation
            if c.get("created_at", "") > review.get("submitted_at", "") and person(c, me)
        ]
        result.append(
            Point(
                id=f"review-{review['id']}",
                comment_id=None,
                author=who,
                association=review.get("author_association"),
                path=None,
                line=None,
                commit=review.get("commit_id"),
                hunk=None,
                body=review["body"],
                replies=replies,
                at=review.get("submitted_at"),
                url=review.get("html_url"),
                threads=[
                    f"thread-{c['id']}"
                    for c in roots
                    if c.get("pull_request_review_id") in value["ids"]
                ],
            )
        )
    return result


def elsewhere(
    github: github.Client, me: identity.Identity, snapshot: Snapshot, run: Run
) -> list[dict[str, Any]]:
    """Returns the comments people left outside a point's own thread: in this pull request's
    other threads and conversation, and in the pull requests below it in the stack. A point
    answered there is answered."""
    said: list[dict[str, Any]] = []
    below = [
        s["number"] for s in disk.read(run.root / "stack.json", []) if s["repo"] == snapshot.repo
    ]
    for number in [snapshot.number, *below]:
        try:
            inline = github.pages(f"/repos/{snapshot.repo}/pulls/{number}/comments")
            conversation = github.pages(f"/repos/{snapshot.repo}/issues/{number}/comments")
        except errors.Error:
            # A pull request below that cannot be read leaves the point to its own thread.
            continue
        for c in inline:
            if person(c, me):
                said.append(_said(c, number, c.get("in_reply_to_id") or c["id"], c.get("path")))
        for c in conversation:
            if person(c, me):
                said.append(_said(c, number, None, "conversation"))
    return sorted(said, key=lambda c: c.get("at") or "")


def _said(
    c: Mapping[str, Any], number: int, thread: int | None, where: str | None
) -> dict[str, Any]:
    return {
        "id": c["id"],
        "pull": number,
        "thread": thread,
        "where": where,
        "author": identity.author(c),
        "association": c.get("author_association"),
        "body": (c.get("body") or "")[:SAID_LIMIT],
        "at": c.get("created_at"),
    }


def eyed(github: github.Client, snapshot: Snapshot, items: Sequence[Point], author: str) -> None:
    """Marks each thread the author reacted to with 👀, saying the last push addressed it, with
    the time of their latest such reaction."""
    for item in items:
        if not item.get("comment_id"):
            continue
        reactions = github.pages(
            f"/repos/{snapshot.repo}/pulls/comments/{item['comment_id']}/reactions"
        )
        times = [
            r.get("created_at") or ""
            for r in reactions
            if r.get("content") == "eyes" and identity.author(r) == author
        ]
        if times:
            item["eyes"] = max(times)


def waiting(item: Point, author: str, config: Config) -> bool:
    """Returns whether the point waits for the person who left it to resolve it. The pull
    request's author and bots leave resolving to whoever handles the point. Such a point never
    holds the ACK back."""
    follow = config.followup
    return follow.reviewers_resolve and bool(item.get("waits")) and item["author"] != author


def gathered(
    pipeline: Pipeline, run: Run, snapshot: Snapshot, pr: dict[str, Any]
) -> tuple[list[Point], str]:
    """Returns the points the check weighs at this head, with the pull request's author: the
    review threads, with the author's 👀 and whether their file is still changed, and the issues
    the description, decision and commit message checks found, with the replies since."""
    ctx = pipeline.ctx
    github, me = ctx.github, ctx.identity
    author = str(identity.author(pr))
    again = [
        d["repeats"]
        for d in disk.read(run.root / "repeats.json", {}).get("dropped", [])
        if d.get("pull") in (None, snapshot.number)
    ]
    items = points(github, me, snapshot, author, again)
    follow = ctx.config.followup
    if follow.reviewers_resolve or follow.resolve is not Running.OFF:
        eyed(github, snapshot, items, author)
    allowed = sorted({author} | set(questions.people(ctx.config)))
    for point in items:
        point["answerable_by"] = allowed
    if (run.root / "diff.patch").is_file():
        # A thread whose file the pull request no longer changes was about code that left it.
        # GitHub's own list of the files stops at 3000, so the diff names them.
        changed = recheck.changed(run.root)
        for item in items:
            if item["path"]:
                item["in_diff"] = item["path"] in changed
    if checked := (
        description.points(pipeline, snapshot, pr)
        + decisions.points(pipeline, snapshot, pr)
        + commit_messages.points(pipeline, snapshot, run)
    ):
        # A comment people left in the conversation after the check may settle its issue.
        talk = [
            reply(c)
            for c in github.pages(f"/repos/{snapshot.repo}/issues/{snapshot.number}/comments")
            if person(c, me)
        ]
        for item in checked:
            item.update(
                replies=[r for r in talk if (r["at"] or "") > (item["at"] or "")],
                answerable_by=allowed,
            )
        items += checked
    return items, author


def later(point: Mapping[str, Any], verdict: Mapping[str, Any], author: str, bot: str) -> bool:
    """Returns whether the point was agreed to be handled in a follow-up by someone who may leave
    it for later: on the bot's own point anyone who settles points, since the author decides what
    to do with the bot's findings; on another person's, someone other than the author, since an
    author can postpone anything."""
    return (
        bool(verdict.get("later"))
        and verdict.get("verdict") in ("answered", "acknowledged")
        and (point["author"] == bot or verdict.get("by") not in (None, author))
    )


def discussed(point: Mapping[str, Any], author: str) -> bool:
    """Returns whether more than one person besides the pull request's author spoke in the
    thread: a discussion, which stays where people can find it."""
    return len({r["author"] for r in point["replies"] if r["author"] not in (None, author)}) > 1


def self_settled(point: Mapping[str, Any], verdict: Mapping[str, Any], author: str) -> bool:
    """Returns whether only the pull request's author settled a point someone else raised, by
    answering it. An author can say anything is intended or postponed, so the answer waits for
    the person who raised the point or a maintainer to take it. What the checks found in the
    author's own description, decisions and commit messages the author may still keep."""
    return (
        verdict["verdict"] == "answered"
        and point.get("kind") not in STATED
        and verdict.get("by") == author != point["author"]
    )
