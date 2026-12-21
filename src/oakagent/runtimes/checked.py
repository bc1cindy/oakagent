"""The daily check of the records the dashboard counts against GitHub's own list of the bot's
comments, so a count that drifted is said and not shown as true.

It covers what GitHub states: which comments exist, when each was replied to and which pull
requests merged. Whether a reply agrees is a reading, and which threads are resolved has no date to
compare at, so neither is covered."""

import collections
import datetime as dt
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import identity
from oakagent.config import Mode
from oakagent.feedback import landed
from oakagent.review.context import Context
from oakagent.runtimes import traced

RECORD = "eval/github-check"
EVERY = dt.timedelta(days=1)
# The comments compared are those of this many days, up to `SETTLED` ago: the harvest reads a
# closed pull request once a day, so what is newer may not have been read yet.
DAYS = 30
SETTLED = dt.timedelta(days=2)
# A check older than this no longer vouches for the counts.
STALE = dt.timedelta(days=3)

# What the check compares: comments only GitHub or only the records hold, comments replied to at
# other times, and pull requests only one of them shows as merged.
KINDS = ("missing", "extra", "replies", "merges")

# When each reply to a comment was made, by the comment's id.
Replies = dict[int, list[dt.datetime]]


def _before(comments: Iterable[Mapping[str, Any]], until: dt.datetime) -> list[dt.datetime]:
    made = (dt.datetime.fromisoformat(at) for c in comments if (at := c.get("created_at")))
    return sorted(moment for moment in made if moment < until)


def on_github(ctx: Context, repo: str, since: dt.datetime, until: dt.datetime) -> Replies:
    """Returns the replies to each comment the bot posted on a line of `repo` between `since` and
    `until`, from GitHub alone."""
    asked = since.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    listed = ctx.github.pages(f"/repos/{repo}/pulls/comments?since={asked}")
    answers = collections.defaultdict(list)
    for comment in listed:
        answers[comment.get("in_reply_to_id")].append(comment)
    return {
        c["id"]: _before(answers[c["id"]], until)
        for c in answers[None]
        if identity.is_self(c, ctx.identity)
        and since <= dt.datetime.fromisoformat(c["created_at"]) < until
    }


def recorded(home: Path, since: dt.datetime, until: dt.datetime) -> Replies:
    """Returns the same from the labels the dashboard counts."""
    return {
        id: _before(entry.get("replies") or [], until)
        for id, entry in traced.commented(home, since).items()
        if not entry.get("deleted") and _before([entry["comment"]], until)
    }


def merges(ctx: Context, repo: str, numbers: Iterable[int], until: dt.datetime) -> set[str]:
    """Returns which of the pull requests `numbers` of `repo` GitHub shows as merged before
    `until`."""
    opened = {pr["number"] for pr in ctx.github.pages(f"/repos/{repo}/pulls?state=open")}
    return {
        f"{repo}#{n}"
        for n in sorted(set(numbers) - opened)
        if (at := ctx.github.get(f"/repos/{repo}/pulls/{n}").get("merged_at"))
        and dt.datetime.fromisoformat(at) < until
    }


def recorded_merges(labels: Mapping[str, Mapping[str, Any]], until: dt.datetime) -> set[str]:
    """Returns the same from the labels of the comments."""
    return {
        key.rpartition(":c")[0]
        for key, entry in labels.items()
        if landed.merged(entry) and dt.datetime.fromisoformat(entry["settled"]["at"]) < until
    }


def check(ctx: Context, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Compares the records with GitHub and keeps the result, or returns None when the last check
    is under `EVERY` old or the home posts nothing. A failed listing raises and keeps the last
    result, which `latest` then calls stale."""
    now = now or dt.datetime.now(dt.UTC)
    document = ctx.store.document(RECORD)
    last = document.read({}).get("at")
    if ctx.mode is not Mode.LIVE or (last and now - dt.datetime.fromisoformat(last) < EVERY):
        return None
    since, until = now - dt.timedelta(days=DAYS), now - SETTLED
    keys = {*ctx.ledger.keys(), *traced.record(ctx.home / traced.LABELS)}
    labels = traced.keyed(ctx.home, since)
    commented = {key.rpartition(":c")[0] for key in labels}
    listed: Replies = {}
    landed_there: set[str] = set()
    for repo in sorted({key.partition("#")[0] for key in keys if "#" in key}):
        listed |= on_github(ctx, repo, since, until)
        if numbers := [int(p.partition("#")[2]) for p in commented if p.startswith(f"{repo}#")]:
            landed_there |= merges(ctx, repo, numbers, until)
    held = recorded(ctx.home, since, until)
    found = {
        "at": now.isoformat(timespec="seconds"),
        "days": DAYS,
        "comments": len(listed),
        "missing": sorted(listed.keys() - held.keys()),
        "extra": sorted(held.keys() - listed.keys()),
        "replies": sorted(id for id in listed.keys() & held.keys() if listed[id] != held[id]),
        "merges": sorted(landed_there ^ recorded_merges(labels, until)),
    }
    with document.mutate({}) as saved:
        saved.clear()
        saved.update(found)
    return found


def latest(home: Path, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Returns the last check for the dashboard: when it was made, how many comments GitHub listed,
    how many differ from the records, and whether it is too old to vouch for them. None before the
    first."""
    found = traced.record(home / "state" / f"{RECORD}.json")
    if not isinstance(at := found.get("at"), str):
        return None
    now = now or dt.datetime.now(dt.UTC)
    return {
        "at": at,
        "days": found.get("days", DAYS),
        "comments": found.get("comments", 0),
        "differ": sum(len(found.get(kind) or []) for kind in KINDS),
        "stale": now - dt.datetime.fromisoformat(at) > STALE,
    }


def said(found: Mapping[str, Any] | None) -> str:
    """Writes `latest` for a person."""
    if found is None:
        return "not checked against GitHub yet"
    verdict = f"{found['differ']} differ" if found["differ"] else "all match"
    old = ", too long ago to vouch for them" if found["stale"] else ""
    return f"checked against GitHub at {found['at']}{old}: {found['comments']} comments, {verdict}"
