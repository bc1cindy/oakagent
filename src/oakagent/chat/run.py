"""The chat check: each tick, the questions put to the bot, oldest first and within the limits.

Each question is answered once and recorded in the `chat` document. An answer is posted only when
chat runs live in a live tick. Issues come from the mentions `mentions.collect` stored this tick,
so chat needs `mentions.run`. Discussions are polled from each repository's `since` cursor, kept
beside the items; one the bot opened is polled whatever its category, and every message in it is a
question. A case whose answer fails, or whose post the rate limit turned away, is tried again after
1, 4 and 16 tick intervals (a day at most), then left. A post that may have landed is never
repeated; after a day it is marked failed."""

import datetime as dt
from collections.abc import Callable, Collection, Mapping
from typing import Any

from oakagent.basis import clock, github
from oakagent.basis.store import Document
from oakagent.chat import answer, discussions, issues, opening
from oakagent.chat.answer import Case
from oakagent.checks import sweep
from oakagent.config import Mode, Running
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline

DOCUMENT = answer.DOCUMENT
SENDERS: Mapping[str, Callable[[Context, Case, str], dict[str, Any]]] = {
    "issue": issues.send,
    "discussion": discussions.send,
}
# A Discussion's answer is posted through GraphQL and carries no marker, so only an issue's is
# looked for again.
FINDERS: Mapping[str, Callable[[Context, str, Mapping[str, Any]], dict[str, Any] | None]] = {
    "issue": issues.found,
}
THREADS: Mapping[str, Callable[[Context, Case], list[dict[str, Any]]]] = {
    "issue": issues.thread,
    "discussion": discussions.thread,
}


def empty() -> dict[str, Any]:
    """Returns the `chat` document before any question: no items and no Discussion cursors."""
    return {"items": {}, "since": {}}


def pending(items: Mapping[str, Any], key: str) -> bool:
    """Returns whether the question at `key` still needs an answer: it was never tried or
    failed fewer times than `sweep.ATTEMPTS`."""
    return sweep.pending(items.get(key))


def asked(case: Case) -> dict[str, Any]:
    """Returns what every entry records of its case: where it was asked, by whom and when."""
    return {
        "repo": case["repo"],
        "number": case["number"],
        "where": case["where"],
        "author": case["author"],
        "at": case["at"],
        "mode": case["mode"],
    }


def failed(case: Case, entry: Mapping[str, Any] | None, interval: int) -> dict[str, Any]:
    """Returns the entry recording one more failure of `case`, with the time it is tried again."""
    return asked(case) | sweep.failure(entry, interval)


def gather(
    pipeline: Pipeline, record: Mapping[str, Any], trusted: Collection[str], oldest: dt.datetime
) -> tuple[list[Case], dict[str, str]]:
    """Returns the cases of this tick, and the time each repository's Discussions were polled
    from."""
    ctx = pipeline.ctx
    items = record["items"]
    taken = {k for k in items if not pending(items, k)}
    found = issues.cases(ctx, trusted, taken)
    polled: dict[str, str] = {}
    opened = opening.opened(ctx.store)
    if not ctx.config.chat.categories and not opened:
        return found, polled
    cursors = record.get("since", {})
    for repo in pipeline.repositories():
        start = clock.now()
        with sweep.attempted("chat skipped", repo):
            since = cursors.get(repo) or oldest.isoformat()
            recent = discussions.recent(ctx, repo, since, opened)
            found += discussions.cases(ctx, recent, trusted, taken, opened)
            polled[repo] = start
    return found, polled


def asked_today(items: Mapping[str, Any], case: Case) -> int:
    """Returns how many questions the case's author asked within a day, besides the case
    itself."""
    day = clock.parse(clock.now()) - dt.timedelta(days=1)
    return sum(
        1
        for k, e in items.items()
        if k != case["key"] and e["author"] == case["author"] and clock.parse(e["checked_at"]) > day
    )


def save(document: Document, items: dict[str, Any], key: str, entry: dict[str, Any]) -> None:
    """Stores `entry` at `key` in the document at once and in `items`, so the tick's view and the
    stored record agree after each step."""
    items[key] = entry
    with document.mutate(empty()) as saved:
        saved["items"][key] = entry


def chatted(key: str, entry: Mapping[str, Any]) -> str:
    """Returns the log line for one answered question."""
    return f"chat {entry['verdict']}: {key}"


def attempt(
    ctx: Context, document: Document, items: dict[str, Any], case: Case, live: bool
) -> dict[str, Any] | None:
    """Answers one case, records it and, when `live`, posts the answer. Returns the entry, or
    None for a case that failed and is tried again."""
    key = case["key"]
    previous = items.get(key)
    interval = ctx.config.tick.interval_secs
    answered = None
    with sweep.attempted("chat skipped", key):
        case["messages"] = THREADS[case["where"]](ctx, case)
        answered = answer.answer(ctx, case)
    if answered is None:
        save(document, items, key, failed(case, previous, interval))
        return None
    entry = asked(case) | {
        "checked_at": clock.now(),
        "models": answered["models"],
        "verdict": answered["verdict"],
        "reason": answered["reason"],
        "by": answered["by"],
        "kind": answered["kind"],
        "answered": answered["answered"],
        "facts": answered["facts"],
        "cut": answered["cut"],
        "reasoning": answered["reasoning"],
        "body": answered["body"],
        "posted": False,
        "comment_id": None,
        "url": None,
    }
    body = entry["body"]
    if (
        not live
        or entry["verdict"] != "recorded"
        or case["author"] in ctx.config.github.no_post_authors
    ):
        body = None
    if body is not None:
        # The entry is saved before the post, so a post that fails after GitHub took it is
        # never repeated.
        entry["verdict"] = "sending"
    save(document, items, key, entry)
    if body is not None:
        with sweep.attempted("chat not sent", key):
            try:
                sent = SENDERS[case["where"]](ctx, case, body)
            except github.Limited:
                # The rate limit turned the post away, so it never landed and is tried
                # again later.
                save(document, items, key, failed(case, previous, interval))
                raise
            entry.update(verdict="posted", posted=True, **sent)
            save(document, items, key, entry)
    return entry


def run(pipeline: Pipeline) -> list[tuple[str, dict[str, Any]]]:
    """Answers at most `per_tick` questions, oldest first, and at most `per_person_day` from each
    person."""
    ctx = pipeline.ctx
    value = ctx.config.chat
    if value.run is Running.OFF:
        return []
    bot = ctx.config.identity.login
    trusted = ctx.config.github.trusted_authors.without(bot)
    oldest = dt.datetime.now(dt.UTC) - dt.timedelta(days=value.max_age_days)
    done: list[tuple[str, dict[str, Any]]] = []
    document = ctx.store.document(DOCUMENT)
    with ctx.store.lock("checks/chat", timeout=10):
        record = document.read(empty())
        items = record["items"]
        day = clock.parse(clock.now()) - dt.timedelta(days=1)
        for key, entry in list(items.items()):
            if entry.get("verdict") != "sending":
                continue
            # The post may have landed, so it is never tried again: an issue's comments are
            # read for its marker, and a post not found within a day is marked failed.
            finder = FINDERS.get(entry.get("where", ""))
            if finder is not None and (sent := finder(ctx, key, entry)):
                save(document, items, key, entry | {"verdict": "posted", "posted": True, **sent})
            elif clock.parse(entry["checked_at"]) < day:
                lost = entry | {"verdict": "failed", "failures": sweep.ATTEMPTS}
                save(document, items, key, lost)
        cases, polled = gather(pipeline, record, trusted, oldest)
        found = [c for c in cases if pending(items, c["key"]) and clock.parse(c["at"]) > oldest]
        attempts = 0
        for case in sorted(found, key=lambda c: c["at"]):
            if attempts >= value.per_tick:
                break
            key = case["key"]
            previous = items.get(key)
            if not sweep.due(previous) or asked_today(items, case) >= value.per_person_day:
                continue
            attempts += 1
            live = value.run is Running.LIVE and ctx.mode is Mode.LIVE
            if entry := attempt(ctx, document, items, case, live):
                done.append((key, entry))
        # A case left for a later tick keeps its Discussion inside the next poll.
        for case in found:
            if case["where"] == "discussion" and pending(items, case["key"]):
                polled[case["repo"]] = min(polled[case["repo"]], case["at"], key=clock.parse)
        if polled:
            with document.mutate(empty()) as saved:
                saved.setdefault("since", {}).update(polled)
    return done
