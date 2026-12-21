"""The state of the reviews, read from the ledger, the ACK record, the queue the last tick listed
and the last acceptance report: for each pull request its last reviewed head, how that review
ended and the ACK on it, and how each repository's maintainers took the comments.

Only identifiers and outcomes leave here, never a finding or a comment's body.
"""

import dataclasses
import datetime as dt
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent import ledger, stages
from oakagent.basis import clock, disk, store
from oakagent.checks import acks
from oakagent.config import Config
from oakagent.feedback import acceptance
from oakagent.ledger import Entry
from oakagent.review import coverage, defer, run
from oakagent.runtimes import turns

# The shape `reviews --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
# The fields of a repository's line in the acceptance report that a reader sees.
ACCEPTANCE = (
    "repo",
    "category",
    "total",
    "decided",
    "positive",
    "acceptance",
    "acceptance_interval",
    "prs",
    "settled",
    "settled_accepted",
    "settled_acceptance",
    "settled_interval",
    "weeks",
)
# Why a queued pull request is or is not about to be reviewed; see `turn`.
REASONS = (
    "reviewed",
    "new",
    "new-head",
    "pending-post",
    "backoff",
    "exhausted",
    "cut",
    "coverage-owed",
    "budget",
    "recipe-cap",
    "settling",
    "unknown",
)
# The reasons of a queued pull request the tick reviews once it has room, and of one that waits for
# a time, a push, the budget or a recipe place.
ACTIONABLE = ("new", "new-head", "pending-post", "cut", "coverage-owed")
WAITING = ("backoff", "exhausted", "settling", "budget", "recipe-cap")
# Why the tick left an open pull request out of the queue; see `Pipeline.sweep`.
LEFT_OUT = ("skip-author", "untrusted", "excluded-repo", "private", "other")
SHOWN = ("repo", "number", "draft", "head", "author", "created_at")
DAY = dt.timedelta(hours=24)


@dataclasses.dataclass(frozen=True)
class Records:
    """The records the tick keeps beside the ledger to choose a pull request's turn: when it first
    saw each head, the pull requests held back to settle, the review requests, the reviews the
    deadline cut, the day's recipe places, the tokens billed in the last day, the heads held back
    after a lock was held and the tokens a review run billed on average in the last day."""

    seen: Mapping[str, str] = dataclasses.field(default_factory=dict)
    settling: Mapping[str, str] = dataclasses.field(default_factory=dict)
    requests: Mapping[str, str] = dataclasses.field(default_factory=dict)
    cut: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    places: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    billed: int = 0
    busy: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    review_cost: int = 0

    @classmethod
    def read(cls, state: Path) -> "Records":
        """Returns the records under `state`, changing none."""
        held = store.Disk(state)

        def read(name: str) -> Any:
            return held.document(name).read({})

        return cls(
            seen=read(acks.SEEN),
            settling=read("settling"),
            requests=read(acks.REQUESTS),
            cut=read("cut-reviews"),
            places=read("recipe-reviews"),
            billed=stages.billed(held),
            busy=read(turns.BUSY),
            review_cost=stages.review_cost(held),
        )


def turn(
    item: Mapping[str, Any],
    entry: Entry,
    records: Records,
    settings: Config,
    now: dt.datetime,
    *,
    owed: bool = False,
) -> tuple[str, str | None]:
    """Returns why the queued pull request `item` is or is not about to be reviewed, as the tick
    picks one, and when a failed head may be tried again. `owed` says whether its reviewed head
    still owes parts of a cut review. Facts only GitHub holds are not read: a review asked for
    again, or one made elsewhere under the same login."""
    head, recipe = item.get("head"), item.get("recipe") or ""
    if not head:
        return "unknown", None
    key = f"{item['repo']}#{item['number']}"
    mode = settings.mode
    if ledger.held_back(entry, head, now.timestamp()):
        if ledger.failing(entry, head) and ledger.given_up(entry):
            return "exhausted", None
        retry = dt.datetime.fromtimestamp(entry.get("retry_after", 0), dt.UTC)
        return "backoff", retry.isoformat(timespec="seconds")
    if (until := turns.busy_until(records.busy, key, head)) > now.timestamp():
        return "backoff", dt.datetime.fromtimestamp(until, dt.UTC).isoformat(timespec="seconds")
    reviewed = ledger.done(entry, head, recipe, mode)
    if reviewed and not owed:
        return "reviewed", None
    first, held = records.seen.get(f"{key}@{head}"), records.settling.get(key)
    minutes = settings.tick.settle_minutes
    asked = records.requests.get(key) == head
    if not (asked or turns.settled(_time(first), _time(held), minutes, now)):
        return "settling", None
    if ledger.waiting(entry, head):
        return "pending-post", None
    if not stages.within(records.billed, records.review_cost, settings):
        return "budget", None
    # A head reviewed under another recipe waits for one of the day's places.
    moment = now.timestamp()
    heads = turns.places(records.places, moment)
    most = settings.tick.max_recipe_reviews_per_day
    if ledger.recipe_only(entry, head, recipe, mode) and not turns.placed(
        f"{key}@{head}", heads, most, moment
    ):
        return "recipe-cap", None
    if (records.cut.get(key) or {}).get("head") == head:
        return "cut", None
    if reviewed:
        return "coverage-owed", None
    return ("new-head" if entry else "new"), None


def _time(at: str | None) -> dt.datetime | None:
    return clock.parse(at) if at else None


def listing(state: Path, limit: int, settings: Config) -> dict[str, Any]:
    """Returns the `limit` most recently reviewed pull requests, newest first, and the queue the
    last tick listed, in the order the tick takes it up (`queue_order` says so). Each queued pull
    request carries why it is or is not about to be reviewed.
    The result also holds the ledger's total, the open pull requests the tick left out with why,
    their counts under `open`, the ACK waits of the queued ones and the last day's counts."""
    ledgered = disk.read(state / "state.json", {})
    entries: dict[str, Entry] = ledgered.get("reviewed", {})
    acked: dict[str, Any] = disk.read(state / f"{acks.DOCUMENT}.json", {})
    waits: dict[str, Any] = disk.read(state / f"{acks.WAITS}.json", {})
    found = sorted(
        (review(entry, acked.get(key), waits.get(key)) for key, entry in entries.items()),
        key=lambda item: item["reviewed_at"] or "",
        reverse=True,
    )
    recorded = disk.read(state / "queue.json", {})
    # A tick from before the left-out pull requests were kept recorded only the queue, as a list.
    if isinstance(recorded, list):
        recorded = {"queue": recorded}
    records, now = Records.read(state), dt.datetime.now(dt.UTC)
    listed = sorted(recorded.get("queue", []), key=lambda pr: rank(pr, entries, records, settings))
    queue = [queued(pr, entries, records, settings, now) for pr in listed]
    skipped = [
        {key: pr.get(key) for key in (*SHOWN, "reason")} for pr in recorded.get("skipped", [])
    ]
    report = disk.read(state / f"{acceptance.REPORT}.json", {})
    by_reason = dict.fromkeys(REASONS, 0) | Counter(item["reason"] for item in queue)
    return {
        "reviews": found[:limit],
        "total": len(found),
        "queue": queue,
        "queue_order": "execution",
        "open": {
            "at": recorded.get("at"),
            "total": len(queue) + len(skipped),
            "reviewed": by_reason["reviewed"],
            "needs_review": len(queue) - by_reason["reviewed"],
            "actionable": sum(by_reason[reason] for reason in ACTIONABLE),
            "waiting": sum(by_reason[reason] for reason in WAITING),
            "skipped": len(skipped),
            "by_reason": by_reason,
            "skipped_by": dict.fromkeys(LEFT_OUT, 0) | Counter(item["reason"] for item in skipped),
        },
        "skipped": skipped,
        "ack_waits": waited(waits, recorded.get("queue", [])),
        "day": day(state, ledgered.get("publications", []), acked, now),
        "acceptance": {
            "generated": report.get("generated"),
            "level": report.get("level"),
            # A report made before weeks were counted has none, which reads as no week.
            "groups": [
                {key: group.get(key) for key in ACCEPTANCE} | {"weeks": group.get("weeks") or {}}
                for group in report.get("groups", [])
            ],
        },
    }


def rank(
    pr: Mapping[str, Any], entries: Mapping[str, Entry], records: Records, settings: Config
) -> tuple[bool, int, int]:
    """Returns where the tick takes up a queued pull request, as `tick._order_queue` sorts the
    oldest-first queue: a review asked for first, then one cut once, then by the ledger's
    priority, a chunk run last; one cut twice goes after the rest."""
    key, head = f"{pr.get('repo')}#{pr.get('number')}", pr.get("head")
    if not head:
        return True, 2, 1
    entry = entries.get(key, {})
    cut = records.cut.get(key) or {}
    times = cut.get("times", 0) if cut.get("head") == head else 0
    asked = records.requests.get(key) == head
    reviewed = ledger.done(entry, head, pr.get("recipe") or "", settings.mode)
    if reviewed and coverage.owing(settings.review, entry, head, settings.mode):
        priority = 2
    elif ledger.waiting(entry, head):
        priority = 0
    else:
        seen = (entry.get("snapshot") or {}).get("head") or entry.get("head_sha")
        priority = 1 if seen != head or entry.get("dry_run") else 2
    return not asked, {0: 1, 1: 0}.get(times, 2), priority


def queued(
    pr: Mapping[str, Any],
    entries: Mapping[str, Entry],
    records: Records,
    settings: Config,
    now: dt.datetime,
) -> dict[str, Any]:
    """Returns one queued pull request as the last tick listed it, with its `turn`."""
    entry = entries.get(f"{pr.get('repo')}#{pr.get('number')}", {})
    owed = bool(pr.get("head")) and coverage.owing(
        settings.review, entry, pr["head"], settings.mode
    )
    reason, retry = turn(pr, entry, records, settings, now, owed=owed)
    return {key: pr.get(key) for key in SHOWN} | {"reason": reason, "retry_after": retry}


def waited(waits: Mapping[str, Any], queue: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Returns the ACK wait of every queued pull request that has one, newest first, each with
    who acts next on each reason and whether it is on the head the queue holds."""
    listed = {f"{pr.get('repo')}#{pr.get('number')}": pr for pr in queue}
    found = [
        {
            "repo": pr.get("repo"),
            "number": pr.get("number"),
            "head": wait.get("head"),
            "at": wait.get("at"),
            "reasons": wait.get("reasons", []),
            "party": named(wait),
            "draft": bool(pr.get("draft")),
            "current": wait.get("head") == pr.get("head"),
        }
        for key, wait in waits.items()
        if (pr := listed.get(key))
    ]
    return sorted(found, key=lambda item: item["at"] or "", reverse=True)


def day(
    state: Path, posts: list[Mapping[str, Any]], acked: Mapping[str, Any], now: dt.datetime
) -> dict[str, int]:
    """Counts the last `DAY`'s work: the review runs that ended, those of them that failed, those
    deferred through no fault of their pull request (cut, a lock held, a rate limit or a model
    outage), the publications, the comments they carried and the ACKs posted. The ledger keeps
    only each pull request's last review, so the runs are read from their folders. A run counts as
    ended when its final or failure record was written within the day; a deferred run is not
    counted among the reviews."""
    since = (now - DAY).timestamp()
    ended = Counter(
        "deferred" if run.deferred(root) else "failed" if (root / "failure.json").is_file() else ""
        for root in (state.parent / "runs").glob("*/*")
        if any(
            end.is_file() and end.stat().st_mtime >= since
            for end in (root / "final.json", root / "failure.json")
        )
    )
    published = [post for post in posts if moment(post.get("at")) >= since]
    posted = [
        ack
        for latest in acked.values()
        for ack in [latest, *latest.get("history", [])]
        if ack.get("posted") and moment(ack.get("at")) >= since
    ]
    return {
        "reviews": ended.total() - ended["deferred"],
        "published": len(published),
        "comments": sum(len(post.get("comments") or []) for post in published),
        "acks": len(posted),
        "failed": ended["failed"],
        "deferred": ended["deferred"],
    }


def moment(at: Any) -> float:
    """Returns the ISO time `at` as seconds, 0 for none."""
    if not isinstance(at, str):
        return 0
    return clock.parse(at).timestamp()


def review(
    entry: Entry, ack: dict[str, Any] | None, wait: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Returns one pull request's last review, its ACK, which may be on an earlier head, and why
    the head the last tick looked at has no ACK yet."""
    snapshot = entry.get("snapshot") or {}
    # An entry with no run names no folder, not the one the command runs in.
    folder = entry.get("run_dir")
    root = Path(folder) if folder and Path(folder).is_dir() else None
    attempts, took = effort(root) if root else (None, None)
    # The deferral posts what the review set aside, after the review ended.
    later = len(defer.posted(root)) if root else 0
    posted = entry.get("posted")
    return {
        "repo": snapshot.get("repo"),
        "number": snapshot.get("number"),
        "head": entry.get("head_sha") or snapshot.get("head"),
        "status": entry.get("status"),
        "reviewed_at": entry.get("reviewed_at"),
        "dry_run": entry.get("dry_run", False),
        "posted": (posted or 0) + later if later else posted,
        "failures": entry.get("failures", 0),
        "attempts": attempts,
        "took_secs": took,
        "ack": None if not ack else brief(ack),
        "ack_wait": None if not wait else waits_on(wait),
    }


def waits_on(wait: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the head, time and reasons of an ACK wait, with who acts next on each reason."""
    said = {"head": wait.get("head"), "at": wait.get("at"), "reasons": wait.get("reasons", [])}
    return said | {"party": named(wait)}


def named(wait: Mapping[str, Any]) -> dict[str, str]:
    """Returns who acts next on each reason of an ACK wait as the tick recorded it, or read from
    the reasons for a record from before parties were kept."""
    return wait.get("party") or acks.parties(wait.get("reasons", []))


def effort(root: Path) -> tuple[int, int | None]:
    """Returns how many stage attempts a run made, and the seconds from its start to its final
    record. The seconds are `None` for a run that has not finished or did not record its start."""
    attempts = sum(p.is_dir() for p in root.glob("stages/*/attempt-*"))
    begun = disk.read(root / "manifest.json", {}).get("created_at")
    final = root / "final.json"
    if not (isinstance(begun, str) and final.is_file()):
        return attempts, None
    start = clock.parse(begun).timestamp()
    return attempts, max(0, round(final.stat().st_mtime - start))


def brief(ack: dict[str, Any]) -> dict[str, Any]:
    """Returns an ACK's kind, head and time, and whether it was posted."""
    flags = {"posted": bool(ack.get("posted"))}
    return {"kind": ack.get("kind"), "head": ack.get("head"), "at": ack.get("at")} | flags


def summary(found: dict[str, Any]) -> str:
    """Returns the `reviews` listing as text: a line per pull request, then the counts of reviews
    and queued pull requests."""
    lines = []
    for item in found["reviews"]:
        head = (item["head"] or "?")[:7]
        ack = item["ack"]
        acked = f", {ack['kind']} {(ack['head'] or '?')[:7]}" if ack and ack["posted"] else ""
        lines.append(
            f"{item['repo']}#{item['number']} {head}: {item['status']} at {item['reviewed_at']}"
            f"{acked}"
        )
    lines.append(
        f"{len(found['reviews'])} of {found['total']} reviews; {len(found['queue'])} queued"
    )
    return "\n".join(lines)
