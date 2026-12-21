"""What the bot does to its threads once their points are read: the status above a finding, the
reply that closes a thread, and the questions and warnings to people."""

from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import signature
from oakagent.basis import (
    clock,
    github,
    identity,
    log,
    once,
    text,
)
from oakagent.basis.markdown import code, inline
from oakagent.checks.claims import Point
from oakagent.checks.followup.record import DOCUMENT
from oakagent.checks.followup.threads import discussed, later, self_settled
from oakagent.checks.followup.verdicts import concern, opened, unbacked
from oakagent.config import Config, Mode, Running
from oakagent.review import repro
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

# The evidence kinds the code settles: a command that was run or compiled no longer fails at a
# fixed head.
SHOWN = ("run", "compile")


def closing(
    ctx: Context,
    snapshot: Snapshot,
    items: list[Point],
    state: dict[str, Any],
    pending: list[tuple[Point, dict[str, Any]]],
    author: str,
) -> None:
    """Records the bot's own threads to resolve and the 👀 to answer, on its threads and on other
    people's settled ones: in the outbox when resolving is live, as previews otherwise."""
    follow = ctx.config.followup
    resolving = ctx.mode is Mode.LIVE and follow.resolve is Running.LIVE
    for item, verdict, wide in closable(ctx, snapshot, items, state, author):
        entry = {
            "at": clock.now(),
            "head": snapshot.head,
            "comment_id": item["comment_id"],
            "evidence": verdict.get("evidence") or verdict.get("reply"),
        }
        if resolving and (not wide or follow.resolve_settled is Running.LIVE):
            entry["sending"] = fixed(ctx.config, snapshot, item, verdict)
            state.setdefault("resolved", {})[item["id"]] = entry
        else:
            state.setdefault("resolve_preview", {}).setdefault(item["id"], entry)
    # Each of the bot's findings checked again at this head shows the result above itself.
    stating = resolving and follow.resolve_settled is Running.LIVE
    for item, line in statuses(ctx, snapshot, items, state):
        entry = {"at": clock.now(), "head": snapshot.head, "line": line}
        if stating:
            state.setdefault("status", {})[item["id"]] = entry
            state.setdefault("status_sending", {})[item["id"]] = entry | {
                "comment_id": item["comment_id"],
                "body": with_status(line, item["body"]),
            }
        else:
            state.setdefault("status_preview", {})[item["id"]] = entry
    # A person's thread only the author resolved, whose code still has what it raised, gets one
    # reply telling that person, since GitHub hides it.
    for item in items:
        verdict = state["verdicts"].get(item["id"], {})
        said = verdict.get("recheck") or {}
        if not (
            concern(item, verdict, author, state)
            and said.get("head") == snapshot.head
            and said.get("verdict") == "present"
        ):
            continue
        entry = {"at": clock.now(), "head": snapshot.head, "evidence": said.get("evidence")}
        if stating:
            state.setdefault("watched", {})[item["id"]] = entry
            state.setdefault("eyes_sending", {})[f"watch-{item['id']}"] = warning(
                ctx.config, snapshot, item, said, author
            )
        else:
            state.setdefault("watch_preview", {})[item["id"]] = entry
    # The author's 👀 on a thread of the bot's that is still open gets one answer saying so.
    for item in unaddressed(ctx, items, state):
        entry = {"at": clock.now(), "head": snapshot.head, "eyes": item.get("eyes")}
        if resolving:
            said = still_open(ctx.config, snapshot, item, state["verdicts"][item["id"]])
            state.setdefault("eyes_answered", {})[item["id"]] = entry
            state.setdefault("eyes_sending", {})[item["id"]] = said
        else:
            state.setdefault("eyes_preview", {})[item["id"]] = entry
    # The author's 👀 on another person's thread the head settled asks them to resolve it.
    for item, verdict in unresolved(ctx, pending, state):
        entry = {"at": clock.now(), "head": snapshot.head, "eyes": item.get("eyes")}
        if resolving:
            state.setdefault("nudged", {})[item["id"]] = entry
            state.setdefault("eyes_sending", {})[item["id"]] = nudge(
                ctx.config, snapshot, item, verdict
            )
        else:
            state.setdefault("nudge_preview", {})[item["id"]] = entry


def statuses(
    ctx: Context, snapshot: Snapshot, items: Sequence[Point], state: Mapping[str, Any]
) -> list[tuple[Point, str]]:
    """Returns the bot's own threads whose finding was checked again at this head with a result,
    each with the status line to show, when it differs from the one shown."""
    result = []
    for item in items:
        said = (state["verdicts"].get(item["id"]) or {}).get("recheck") or {}
        if (
            item["author"] != ctx.identity.login
            or not item.get("comment_id")
            or said.get("head") != snapshot.head
            or said.get("verdict") not in ("fixed", "present")
        ):
            continue
        short = f"`{snapshot.head[:7]}`"
        if said["verdict"] == "fixed":
            line = f"**Fixed at {short}**: {code(str(said['evidence']))}."
        else:
            why = inline(text.flat(str(said.get("reason") or "")))
            left = "".join(f"\n- {inline(text.flat(str(x)))}" for x in said.get("left") or [])
            line = f"**Still present at {short}**: {why} ({code(str(said['evidence']))}){left}"
        if ((state.get("status") or {}).get(item["id"]) or {}).get("line") != line:
            result.append((item, line))
    return result


def with_status(line: str, body: str) -> str:
    """Returns a posted finding with `line` as its status above it."""
    return f"<!-- oakagent:status -->\n{line}\n<!-- /oakagent:status -->\n\n{repro.unstated(body)}"


def restate(pipeline: Pipeline, snapshot: Snapshot) -> None:
    """Edits each of the bot's findings left with a new status. A comment gone is left as it is,
    and an edit GitHub refuses otherwise is tried again at the next tick."""
    ctx, key = pipeline.ctx, snapshot.key
    document = ctx.store.document(DOCUMENT)
    sending = (document.read({}).get(key) or {}).get("status_sending") or {}
    if not sending:
        return
    identity.verify(ctx.identity, ctx.github)
    for pid, entry in sending.items():
        path = f"/repos/{snapshot.repo}/pulls/comments/{entry['comment_id']}"
        try:
            ctx.github.request(path, "PATCH", {"body": entry["body"]})
        except github.APIError as error:
            if error.status not in (404, 410):
                log.info(f"status not shown: {key} {pid}: {error}")
                continue
        with document.mutate({}) as record:
            record[key]["status_sending"].pop(pid, None)


def shown(finding: Mapping[str, Any]) -> bool:
    """Returns whether the code settles a finding, because it was shown by running something or
    by a failing test. A question, or a claim read off the code or a document, is the author's to
    settle."""
    if finding.get("category") == "question":
        return False
    return bool(finding.get("repro")) or (finding.get("evidence") or {}).get("kind") in SHOWN


def closable(
    ctx: Context, snapshot: Snapshot, items: Sequence[Point], state: Mapping[str, Any], author: str
) -> list[tuple[Point, dict[str, Any], bool]]:
    """Returns the bot's own threads implemented at the head on a finding the code settles, or
    settled with the 👀 of `author`, the pull request's, by a reply someone else wrote. With
    `resolve_settled`, also those the head fixed near the line, those on a file the pull request
    no longer changes, those someone answered, and those left for a follow-up, flagged as such.
    A thread resolved before is never closed again, so a thread someone reopened stays open, and
    a thread whose last word asks the bot something stays open until the bot answers."""
    follow = ctx.config.followup
    if follow.resolve is Running.OFF:
        return []
    wide = follow.resolve_settled is not Running.OFF
    posts, done = ctx.ledger.publications(), state.get("resolved") or {}
    result = []
    for item in items:
        verdict = state["verdicts"].get(item["id"], {})
        if (
            item["id"] in done
            or item.get("asked")
            or not item.get("comment_id")
            or item["author"] != ctx.identity.login
            or not (finding := opened(posts, snapshot.key, item))
            or unbacked(verdict)
        ):
            continue
        said = verdict.get("verdict")
        fixed = (verdict.get("recheck") or {}).get("verdict") == "fixed"
        # The code settles a finding it showed, once checked again when that check is on. Any other
        # finding needs the author's 👀 and the stage's verdict to agree.
        if (said == "implemented" and shown(finding) and (fixed or not wide)) or (
            item.get("eyes")
            and said in ("implemented", "answered")
            and not self_settled(item, verdict, author)
        ):
            result.append((item, verdict, False))
        # A fix stands on a change near its line, an answer on a reply from anyone who settles
        # points, the author included, whose call the bot's findings are, and a follow-up on the
        # agreement to it. A discussion stays open whatever settled it.
        elif (
            wide
            and not discussed(item, author)
            and (
                said == "moot"
                or (said == "implemented" and fixed)
                or (said == "answered" and verdict.get("by"))
                or later(item, verdict, author, ctx.identity.login)
            )
        ):
            result.append((item, verdict, True))
    return result


def unaddressed(ctx: Context, items: Sequence[Point], state: Mapping[str, Any]) -> list[Point]:
    """Returns the bot's own threads the author marked 👀 that the stage still reads as open.
    Each thread is answered once per 👀."""
    if ctx.config.followup.resolve is Running.OFF:
        return []
    answered = state.get("eyes_answered") or {}
    return [
        i
        for i in items
        if i.get("eyes")
        and i["author"] == ctx.identity.login
        and state["verdicts"].get(i["id"], {}).get("verdict") == "open"
        and (answered.get(i["id"]) or {}).get("eyes") != i.get("eyes")
    ]


def unresolved(
    ctx: Context, pending: Sequence[tuple[Point, dict[str, Any]]], state: Mapping[str, Any]
) -> list[tuple[Point, dict[str, Any]]]:
    """Returns the settled threads of other people that the author marked 👀. Each thread is
    answered once per 👀."""
    if ctx.config.followup.resolve is Running.OFF:
        return []
    nudged = state.get("nudged") or {}
    return [
        (item, verdict)
        for item, verdict in pending
        if item.get("eyes") and (nudged.get(item["id"]) or {}).get("eyes") != item.get("eyes")
    ]


def nudge(
    config: Config, snapshot: Snapshot, item: Point, verdict: Mapping[str, Any]
) -> dict[str, Any]:
    """Returns the outbox of the reply that tells the person who left a thread that the head
    settled it, so they can resolve it."""
    repo, n = snapshot.repo, snapshot.number
    tag = once.marker("nudge", f"{snapshot.key}:{item['id']}:{item.get('eyes')}")
    how = (
        f"fixed at `{snapshot.head[:7]}`: {code(str(verdict['evidence']))}"
        if verdict.get("verdict") == "implemented" and verdict.get("evidence")
        else f"settled at `{snapshot.head[:7]}` by the reply above"
        if verdict.get("verdict") == "answered"
        else f"fixed at `{snapshot.head[:7]}`"
    )
    body = (
        f"This reads as {how}. Resolve the thread if you agree.\n\n"
        + signature.footer(config=config)
        + f"\n{tag}"
    )
    return once.outbox(
        f"/repos/{repo}/pulls/{n}/comments/{item['comment_id']}/replies",
        {"body": body},
        f"/repos/{repo}/pulls/{n}/comments",
        tag,
    )


def warning(
    config: Config, snapshot: Snapshot, item: Point, said: Mapping[str, Any], author: str
) -> dict[str, Any]:
    """Returns the outbox of the reply that tells the person who left a thread the pull request's
    author resolved that the head still has what they raised, with the line and why. It mentions
    nobody: GitHub notifies the thread's people of a reply."""
    repo, n = snapshot.repo, snapshot.number
    tag = once.marker("watch", f"{snapshot.key}:{item['id']}")
    why = inline(text.flat(str(said.get("reason") or "")))
    body = (
        f"This thread was resolved by {author}, but at `{snapshot.head[:7]}` the code still seems"
        f" to have what it raised: {why} ({code(str(said.get('evidence')))})."
        " Reopen it if it is not settled.\n\n" + signature.footer(config=config) + f"\n{tag}"
    )
    return once.outbox(
        f"/repos/{repo}/pulls/{n}/comments/{item['comment_id']}/replies",
        {"body": body},
        f"/repos/{repo}/pulls/{n}/comments",
        tag,
    )


def still_open(
    config: Config, snapshot: Snapshot, item: Point, verdict: Mapping[str, Any]
) -> dict[str, Any]:
    """Returns the outbox of the answer to a 👀 on a point the head has not addressed, quoting the
    part still open."""
    repo, n = snapshot.repo, snapshot.number
    tag = once.marker("eyes", f"{snapshot.key}:{item['id']}:{item.get('eyes')}")
    quote = text.flat(str(verdict.get("quote") or ""))
    quote = quote if len(quote) <= 300 else quote[:297].rstrip() + "..."
    body = (
        f'Still open at `{snapshot.head[:7]}`: "{inline(quote)}"\n\n'
        + signature.footer(config=config)
        + f"\n{tag}"
    )
    return once.outbox(
        f"/repos/{repo}/pulls/{n}/comments/{item['comment_id']}/replies",
        {"body": body},
        f"/repos/{repo}/pulls/{n}/comments",
        tag,
    )


def answer_eyes(pipeline: Pipeline, snapshot: Snapshot) -> None:
    """Sends each answer to a 👀 left sending, at most once."""
    ctx, key = pipeline.ctx, snapshot.key
    document = ctx.store.document(DOCUMENT)
    sending = (document.read({}).get(key) or {}).get("eyes_sending") or {}
    if not sending:
        return
    identity.verify(ctx.identity, ctx.github)
    for pid, outbox in sending.items():

        def save(pid: str = pid, outbox: dict[str, Any] = outbox) -> None:
            with document.mutate({}) as record:
                record[key]["eyes_sending"][pid] = outbox

        once.deliver(ctx, outbox, save)
        with document.mutate({}) as record:
            record[key]["eyes_sending"].pop(pid, None)


def fixed(
    config: Config, snapshot: Snapshot, item: Point, verdict: Mapping[str, Any]
) -> dict[str, Any]:
    """Returns the outbox of the reply that says how the point was settled, sent once before the
    thread closes."""
    repo, n = snapshot.repo, snapshot.number
    tag = once.marker("resolved", f"{snapshot.key}:{item['id']}")
    said = verdict.get("verdict")
    how = (
        f"Left for a follow-up by {verdict['by']} above; resolving."
        if verdict.get("later") and verdict.get("by")
        else f"Fixed at `{snapshot.head[:7]}`: {code(str(verdict['evidence']))}."
        if said == "implemented"
        else f"`{snapshot.head[:7]}` no longer changes {code(str(item['path']))}; resolving."
        if said == "moot"
        else f"Answered above by {verdict['by']}; resolving."
        if verdict.get("by")
        else "Answered above; resolving."
    )
    body = f"{how}\n\n" + signature.footer(config=config) + f"\n{tag}"
    return once.outbox(
        f"/repos/{repo}/pulls/{n}/comments/{item['comment_id']}/replies",
        {"body": body},
        f"/repos/{repo}/pulls/{n}/comments",
        tag,
    )


def resolve(pipeline: Pipeline, snapshot: Snapshot) -> None:
    """Replies once on each thread being resolved, then resolves it. A thread already resolved or
    gone is left as it is, and so is a thread this login may not resolve. A resolve GitHub refuses
    is tried again at the next tick and never stops the check."""
    ctx, key = pipeline.ctx, snapshot.key
    document = ctx.store.document(DOCUMENT)
    resolved = (document.read({}).get(key) or {}).get("resolved") or {}
    pending = {pid: entry for pid, entry in resolved.items() if not entry.get("closed")}
    if not pending:
        return
    identity.verify(ctx.identity, ctx.github)
    threads = {
        t["comments"]["nodes"][0]["databaseId"]: t
        for t in ctx.github.threads(snapshot.repo, snapshot.number)
        if t["comments"]["nodes"]
    }
    for pid, entry in pending.items():

        def save(pid: str = pid, entry: dict[str, Any] = entry) -> None:
            with document.mutate({}) as record:
                record[key]["resolved"][pid] = entry

        if "sending" in entry:
            once.deliver(ctx, entry["sending"], save)
            del entry["sending"]
            save()
        thread = threads.get(entry["comment_id"])
        if thread and not thread["isResolved"]:
            # Only a collaborator or the author may resolve a thread; the reply then tells
            # people the point is settled.
            if not thread.get("viewerCanResolve", True):
                entry["unresolvable"] = True
            else:
                try:
                    ctx.github.resolve(thread["id"])
                except github.APIError as error:
                    # A thread left open holds nothing back; the next tick tries it again.
                    log.info(f"thread not resolved: {key} {pid}: {error}")
                    continue
        entry["closed"] = clock.now()
        save()
