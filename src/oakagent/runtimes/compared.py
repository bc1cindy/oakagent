"""What the records of the ticks say against what GitHub shows, for every open pull request.

The ticks decide from their own records: the queue, the ledger, the ACKs and the ACK waits. This
compares them with GitHub, read now, and names each place where they disagree or where a wait has
nobody to end it. It writes nothing and posts nothing."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import ledger
from oakagent.basis import disk
from oakagent.checks import acks
from oakagent.review.context import Context

SCHEMA_VERSION = 1
UNLISTED = "open on GitHub, in neither the queue nor the skipped"
CLOSED = "queued, not open on GitHub"
SILENT = "reviewed at its head, with no ACK and no recorded wait"
UNSENT = "an ACK is recorded as posted at the head, and GitHub has none"
UNRECORDED = "GitHub has an ACK at the head, and no record of one"
OWNERLESS = "waits on the agent for a reason no tick ends"


def acked(comments: Sequence[Mapping[str, Any]], head: str, bot: str) -> bool:
    """Returns whether `bot` left an ACK of `head` among `comments`, by the full hash or the
    seven characters earlier ACKs gave."""
    opening = re.compile(rf"{acks.KIND} {head[:7]}[0-9a-f]*\b")
    return any(
        ((c.get("user") or {}).get("login") == bot and opening.match(c.get("body") or ""))
        for c in comments
    )


def findings(
    queue: Mapping[str, Any],
    reviewed: Mapping[str, Any],
    posted: Mapping[str, Any],
    waits: Mapping[str, Any],
    remote: Mapping[str, Mapping[str, Any]],
    bot: str,
) -> list[dict[str, str]]:
    """Returns each disagreement as its pull request, its `kind` and a `detail`. `queue` is the
    recorded queue, `reviewed` the ledger's entries, `posted` the ACK records, `waits` the ACK
    waits, and `remote` each open pull request on GitHub by key, with its `head` and, for a
    queued one, its `comments`. A queued head that moved since the queue was read is left to the
    next tick and compared with nothing."""
    listed = {f"{i['repo']}#{i['number']}": i for i in queue.get("queue", [])}
    skipped = {f"{i['repo']}#{i['number']}" for i in queue.get("skipped", [])}
    found: list[dict[str, str]] = []

    def say(key: str, kind: str, detail: str = "") -> None:
        found.append({"pull": key, "kind": kind, "detail": detail})

    for key in remote:
        if key not in listed and key not in skipped:
            say(key, UNLISTED)
    for key, item in listed.items():
        seen = remote.get(key)
        if seen is None:
            say(key, CLOSED)
            continue
        head = item["head"]
        if seen["head"] != head:
            continue
        record, wait = posted.get(key) or {}, waits.get(key) or {}
        recorded = bool(record.get("posted")) and record.get("head") == head
        on_github = acked(seen.get("comments", ()), head, bot)
        if recorded and not on_github:
            say(key, UNSENT, head[:7])
        if on_github and not recorded:
            say(key, UNRECORDED, head[:7])
        waiting = wait.get("head") == head and bool(wait.get("reasons"))
        done = ledger.done(reviewed.get(key) or {}, head, item.get("recipe") or "")
        if done and not recorded and not waiting:
            say(key, SILENT, head[:7])
        if done and waiting:
            named = wait.get("party") or acks.parties(wait["reasons"])
            for reason in wait["reasons"]:
                # A reason on the agent has a step of a tick that ends it, or one second review.
                ends = reason in acks.STEPPED or reason in acks.RETRY
                if named.get(reason) == acks.Party.AGENT.value and not ends:
                    say(key, OWNERLESS, reason)
    return found


def compare(ctx: Context) -> dict[str, Any]:
    """Returns the open pull requests GitHub shows in the repositories of the recorded queue, how
    many were compared, and the `findings`."""
    queue = disk.read(ctx.store.root / "queue.json", {})
    # An earlier version wrote the queue alone, as a list.
    queue = {"queue": queue} if isinstance(queue, list) else queue
    items = [*queue.get("queue", []), *queue.get("skipped", [])]
    queued = {f"{i['repo']}#{i['number']}" for i in queue.get("queue", [])}
    remote: dict[str, dict[str, Any]] = {}
    for repo in sorted({item["repo"] for item in items}):
        for pr in ctx.github.pages(f"/repos/{repo}/pulls?state=open"):
            key = f"{repo}#{pr['number']}"
            remote[key] = {"head": pr["head"]["sha"]}
            if key in queued:
                comments = ctx.github.pages(f"/repos/{repo}/issues/{pr['number']}/comments")
                remote[key]["comments"] = comments
    found = findings(
        queue,
        ctx.store.document("state").read(ledger.empty()).get("reviewed", {}),
        ctx.store.document(acks.DOCUMENT).read({}),
        ctx.store.document(acks.WAITS).read({}),
        remote,
        ctx.identity.login,
    )
    return {"open": len(remote), "queued": len(queued), "findings": found}


def text(found: Mapping[str, Any]) -> str:
    """Returns the comparison as lines for a person: the counts, then each finding."""
    lines = [f"{found['open']} open on GitHub, {found['queued']} queued"]
    lines += [
        f"{f['pull']}: {f['kind']}" + (f" ({f['detail']})" if f["detail"] else "")
        for f in found["findings"]
    ]
    return "\n".join(lines if found["findings"] else [*lines, "the records agree with GitHub"])
