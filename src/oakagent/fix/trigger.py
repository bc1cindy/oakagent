"""The choice of the changes a fix is for: the requests trusted people made of the bot, either
classified as a request by the conversations check or said outright as `@bot fix ...`. Each request
runs once. Only `fix.run: live` lets a fix act, and only on a request said outright or on a message
on the bot's own pull request that asks for a change."""

import contextlib
import datetime as dt
import urllib.parse
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import Any

from oakagent import signature
from oakagent.basis import clock, errors, identity, once
from oakagent.basis.store import Document, Store
from oakagent.checks import sweep
from oakagent.config import Config, Mode, Running
from oakagent.fix import ci, detect, live, run
from oakagent.ledger import FIXES as DOCUMENT
from oakagent.ledger import opened_for_fix
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.threads import answers, mentions

# New messages the detection stage reads per fix a tick may run.
DETECTIONS = 5
# The tries a live request gets before the bot gives it up and says so.
ATTEMPTS = 3
# How long a request may keep failing for reasons that are not its own, as in an outage.
PATIENCE = dt.timedelta(days=7)
# The reviews of its own pull request the bot fixes the findings of before a trusted person has to
# write there again.
ROUNDS = 3
STOPS = "fix-stops"


def asked(body: str | None, bot: str) -> bool:
    """Returns whether the message, without its quoted lines, says `@bot fix`."""
    return mentions.commands_fix(answers.spoken(body), bot)


def thread(store: Store, id: str) -> tuple[str, dict[str, Any]] | None:
    """Returns the reply `id` in the thread of one of the bot's findings, with the finding and the
    replies up to the reply, or None when no thread holds it."""
    for entry in store.document(answers.LABELS).read({}).values():
        replies = sorted(entry.get("replies", []), key=lambda r: r.get("created_at") or "")
        at = next((i for i, r in enumerate(replies) if str(r.get("id")) == id), None)
        if at is None:
            continue
        finding = entry.get("comment") or {}
        messages = [
            answers.said(r["id"], answers.login(r.get("user")), r.get("body"), r.get("created_at"))
            for r in replies[: at + 1]
        ]
        conversation = {
            "finding": {
                "body": finding.get("body"),
                "path": entry.get("path"),
                "line": entry.get("line"),
            },
            "messages": messages,
        }
        return messages[-1]["body"], conversation
    return None


def mention(
    store: Store, repo: str, number: int, id: str
) -> tuple[str, dict[str, Any], str] | None:
    """Returns the mention `id` the checks recorded on `repo#number`, with the kind of message it
    is, or None. The place is matched too: comments, reviews and descriptions are numbered apart,
    so an id alone may name someone else's message elsewhere."""
    for key, item in mentions.ledger(store)["items"].items():
        where, kind, found = key.rsplit(":", 2)
        if found == id and where == repo and item.get("number") == number:
            said = answers.said(id, item.get("author"), item.get("body"), item.get("at"))
            return said["body"], {"messages": [said]}, kind
    return None


def message(
    store: Store, key: str, author: str, source: str = "", root: Any = None
) -> run.Case | None:
    """Returns the case of the message `repo#number:id`, read from the checks' records of it."""
    place, id = key.rsplit(":", 1)
    repo, number = place.rsplit("#", 1)
    replied = thread(store, id) if source != "mention" else None
    found = (*replied, "thread") if replied else mention(store, repo, int(number), id)
    if found is None:
        return None
    body, conversation, kind = found
    at = conversation["messages"][-1].get("at") or ""
    return run.Case(repo, int(number), author, body, conversation, kind, id, at, str(root or ""))


def candidates(store: Store, bot: str, trusted: Collection[str]) -> list[tuple[run.Case, bool]]:
    """Returns every message by trusted people that the checks recorded, each with whether it asks
    for a fix outright: classified as a `request`, or saying `@bot fix`."""
    found: dict[str, tuple[run.Case, bool]] = {}
    for key, entry in answers.ledger(store).items():
        if entry.get("author") in trusted and (
            case := message(store, key, entry["author"], entry.get("source", ""), entry.get("root"))
        ):
            found[key] = (case, entry.get("kind") == "request" or asked(case.body, bot))
    for key, item in mentions.ledger(store)["items"].items():
        repo, kind, id = key.rsplit(":", 2)
        if item.get("number") and item.get("author") in trusted:
            said = answers.said(id, item["author"], item.get("body"), item.get("at"))
            case = run.Case(
                repo,
                item["number"],
                item["author"],
                said["body"],
                {"messages": [said]},
                kind,
                id,
                item.get("at") or "",
            )
            found.setdefault(f"{repo}#{item['number']}:{id}", (case, asked(said["body"], bot)))
    return list(found.values())


def reviewed(ctx: Context, bot: str, people: Collection[str]) -> list[run.Case]:
    """Returns the messages of trusted people on the bot's own open pull requests, and the findings
    the bot's own review left there, as `bounded` allows. A fix acts on each one detection finds
    asking for a change, within the scope of its words, without `@bot fix`. On anyone else's pull
    request a fix acts only on a change asked for with `@bot fix`.

    The search finds the account's pull requests anywhere on GitHub. Only those a fix opened
    count: the account may be a person's, who opens others by hand."""
    found = []
    query = urllib.parse.quote(f"is:pr is:open author:{bot}")
    for item in ctx.github.pages(f"/search/issues?q={query}", "items"):
        repo = item["repository_url"].split("/repos/", 1)[1]
        number = item["number"]
        if not ctx.config.github.covers(repo) or not opened_for_fix(ctx.store, repo, number):
            continue
        listed = (
            ("inline", f"/repos/{repo}/pulls/{number}/comments", "created_at"),
            ("review", f"/repos/{repo}/pulls/{number}/reviews", "submitted_at"),
            ("comment", f"/repos/{repo}/issues/{number}/comments", "created_at"),
        )
        here: list[tuple[run.Case, str]] = []
        for source, path, field in listed:
            for said in ctx.github.pages(path):
                author = str((said.get("user") or {}).get("login") or "")
                body = said.get("body") or ""
                # The bot's own review counts as a trusted person's: each finding it left inline
                # starts a thread of its own, while its replies and review summaries ask nothing.
                finding = author == bot and source == "inline" and not said.get("in_reply_to_id")
                if (author not in people and not finding) or not body.strip():
                    continue
                at = said.get(field) or ""
                message = answers.said(str(said["id"]), author, body, at)
                case = run.Case(
                    repo,
                    number,
                    author,
                    body,
                    {"messages": [message]},
                    source,
                    str(said["id"]),
                    at,
                )
                review = str(said.get("pull_request_review_id") or said["id"]) if finding else ""
                here.append((case, review))
        kept, beyond = bounded(here)
        found += kept
        if beyond:
            with sweep.attempted("fix stop not said", f"{repo}#{number}"):
                stop(ctx, beyond)
    return found


def bounded(said: Sequence[tuple[run.Case, str]]) -> tuple[list[run.Case], run.Case | None]:
    """Returns the messages a fix may act on, and the finding that last passed the bound, if one
    did. Each message comes with the bot's review that left it, empty for a person's. Each fix
    brings the bot's next review, so only the findings of the first `ROUNDS` since a trusted person
    last wrote are acted on. The later ones stay out for good: the person says what to do with
    them."""
    kept: list[run.Case] = []
    beyond: run.Case | None = None
    reviews: set[str] = set()
    stopped = False
    for case, review in sorted(said, key=lambda item: item[0].at):
        if not review:
            reviews, stopped = set(), False
        elif stopped or len(reviews | {review}) > ROUNDS:
            beyond = beyond if stopped else case
            stopped = True
            continue
        else:
            reviews.add(review)
        kept.append(case)
    return kept, beyond


def stop(ctx: Context, case: run.Case) -> None:
    """Says once on the bot's own pull request that it acts on no more of its findings, `case` the
    first of them."""
    document, name = ctx.store.document(STOPS), key(case)
    entry = document.read({}).get(name) or {}
    if "sent" in entry:
        return
    if "sending" not in entry:
        path, tag = f"/repos/{case.repo}/issues/{case.number}/comments", once.marker("stop", name)
        body = (
            f"Stopped: the bot has acted on {ROUNDS} of its own reviews here since a trusted person"
            " last wrote. It leaves its newer findings open until one asks for a change.\n\n"
            f"{signature.footer(config=ctx.config)}\n{tag}"
        )
        entry["sending"] = once.outbox(path, {"body": body}, path, tag)
    identity.verify(ctx.identity, ctx.github)
    comment = once.deliver(ctx, entry["sending"], lambda: sweep.record(document, name, entry))
    # A notice GitHub refused for good is not sent again.
    sent = {"at": clock.now(), "sent": comment and comment.get("html_url")}
    sweep.record(document, name, sent)


def kinds(store: Store) -> dict[str, str | None]:
    """Returns the kind the conversations check gave each message it read."""
    return {key: entry.get("kind") for key, entry in answers.ledger(store).items()}


def wanted(ctx: Context, found: Sequence[tuple[run.Case, bool]], budget: int) -> list[run.Case]:
    """Returns the messages that ask for a change, outright or by the detection stage's decision.
    Each message is decided once and the decision kept, with at most `budget` new decisions."""
    document = ctx.store.document(detect.DOCUMENT)
    decided = document.read({})
    chosen = []
    for case, outright in found:
        name = key(case)
        if not outright and name not in decided and budget > 0:
            budget -= 1
            with sweep.attempted("fix detection skipped", name):
                decided[name] = dict(detect.detect(ctx, case))
                sweep.record(document, name, decided[name])
        if outright or decided.get(name, {}).get("asks_change"):
            chosen.append(case)
    return chosen


def key(case: run.Case) -> str:
    """Returns the record key of one request: the pull request or issue and the id of the message
    that asked."""
    return f"{case.repo}#{case.number}:{case.id}"


def trusted(settings: Config) -> Collection[str]:
    """Returns the logins whose messages may start a fix. The bot is left out even when listed,
    so it never fixes on its own word."""
    return settings.github.trusted_authors.without(settings.identity.login)


def due(entry: Mapping[str, Any] | None) -> bool:
    """Returns whether a live request that reached the ceiling has waited out its time for another
    try."""
    after = (entry or {}).get("retry_after")
    return bool(after) and clock.parse(after) <= clock.parse(clock.now())


def released(entry: Mapping[str, Any] | None, settings: Config) -> bool:
    """Returns whether a request held only because no VM ran its code may run now that one
    does."""
    return bool((entry or {}).get("uncontained")) and run.contained(settings)


def pending(pipeline: Pipeline) -> list[tuple[str, dict]]:
    """Runs at most `fix.per_tick` requests, each once, putting requests said as `@bot fix` before
    those the detection inferred. With `fix.run: live`, the steps a `@bot fix` request left
    unfinished go first, then the checks of each commit a fix pushed, and a new request acts once
    its run ends. A request that reached the ceiling says nothing and goes on from its best round
    `fix.retry_hours` later, after the new `@bot fix` requests, until `ATTEMPTS` tries are spent
    and one reply gives it up. A run cut by its time limit spends a try too. A run that ends in any
    other error spends none, and is made again after a wait that grows up to a day, until it has
    failed for `PATIENCE` and is given up the same way. A request held only because no VM ran its
    code is made again once one does; held again, or closed since, it says nothing more."""
    ctx = pipeline.ctx
    settings = ctx.config.fix
    if settings.run is Running.OFF:
        return []
    document = ctx.store.document(DOCUMENT)
    bot = ctx.config.identity.login
    acting = settings.run is Running.LIVE and ctx.mode is Mode.LIVE
    done: list[tuple[str, dict]] = []
    with ctx.store.lock("checks/fixes", timeout=10):
        record = document.read({})
        for name, entry in record.items():
            if acting and live.unfinished(entry) and not live.waiting(entry):
                with sweep.attempted("fix not sent", name):
                    live.act(ctx, document, name)
            if acting and ci.watched(entry):
                with sweep.attempted("fix checks unread", name):
                    ci.watch(ctx, document, name)
        found = candidates(ctx.store, bot, trusted(ctx.config))
        ordered = []
        if acting:
            with sweep.attempted("fix reviews unread", bot):
                ordered = reviewed(ctx, bot, trusted(ctx.config))
        named = {key(c) for c in ordered}
        # A comment on the bot's own pull request still goes through detection, so one that asks
        # for nothing, as an approval does, gets no reply.
        found = [(c, asked(c.body, bot)) for c in ordered] + [
            (c, o) for c, o in found if key(c) not in named
        ]
        fresh = [(c, outright) for c, outright in found if key(c) not in record]
        waiting = wanted(ctx, fresh, settings.per_tick * DETECTIONS)
        said = [c for c in waiting if asked(c.body, bot) or key(c) in named]
        again = [
            c
            for c, _ in found
            if (acting and due(record.get(key(c)))) or released(record.get(key(c)), ctx.config)
        ]
        # A dry fix makes a request that was only inferred, to measure the fix. A live fix makes
        # only the requests it acts on, so it spends no run on an inferred one.
        inferred = [
            c for c in waiting if not acting and not asked(c.body, bot) and key(c) not in named
        ]
        # A request that failed waits longer each time and goes after the others, so it cannot take
        # every run's place. One whose last reply fails too, as on an issue since deleted, is left
        # after as long again.
        failures = sweep.Failures(ctx.store, DOCUMENT, ctx.config.tick.interval_secs)
        ready = [
            c
            for c in failures.last([*said, *again, *inferred], key)
            if not failures.waiting(key(c), c.body)
            and failures.lasted(key(c), c.body) < 2 * PATIENCE
        ]
        for case in ready[: settings.per_tick]:
            run.stopping(ctx.home)
            name = key(case)
            before = record.get(name) or {}
            spent = (
                before.get("attempts", 0) >= ATTEMPTS
                or failures.lasted(name, case.body) >= PATIENCE
            )
            with failures.attempt("fix skipped", name, case.body):
                live_case = acting and (asked(case.body, bot) or name in named)
                if live_case:
                    case = live.locate(ctx, case)
                if spent:
                    outcome = run.give_up(ctx, case)
                else:
                    with charged(ctx, document, case, before if live_case else None):
                        outcome = run.fix(ctx, case, live=live_case)
                entry = {
                    "at": clock.now(),
                    "decision": outcome.get("decision"),
                    "run": outcome["run"],
                }
                if outcome.get("uncontained"):
                    entry["uncontained"] = True
                if live_case and entry["decision"] == run.NOT_READY and not spent:
                    entry |= retry(before, settings.retry_hours)
                if live_case and entry["decision"] in (run.HELD, run.CLOSED) and "live" in before:
                    # Its reply was said when it was first held.
                    entry["live"] = before["live"]
                elif live_case and entry["decision"] != run.SILENT and "retry_after" not in entry:
                    entry["live"] = live.plan(ctx, case, outcome)
                done.append(sweep.record(document, name, entry))
                if "live" in entry:
                    live.act(ctx, document, name)
    return done


@contextlib.contextmanager
def charged(
    ctx: Context, document: Document, case: run.Case, before: Mapping[str, Any] | None
) -> Iterator[None]:
    """Records a run cut by a time limit as one more try of the live request recorded as `before`;
    None for a dry one, whose tries are not counted. A run that never got a VM spends none. Raises
    `run.Stopped` for a run cut because the service was stopped, which is no failure."""
    try:
        yield
    except (errors.Expired, *errors.OPERATIONAL) as error:
        if ctx.deadline.stopped:
            raise run.Stopped("the fix was stopped; it resumes from its last round") from error
        timed_out = isinstance(error, errors.Expired | errors.TimedOut)
        if before is not None and timed_out and not isinstance(error, errors.Unslotted):
            now = clock.now()
            cut = {
                "at": now,
                "decision": "error",
                "run": str(max(run.runs(ctx, case).iterdir())),
                "attempts": before.get("attempts", 0) + 1,
                "retry_after": now,
            }
            sweep.record(document, key(case), {**before, **cut})
        raise


def retry(entry: Mapping[str, Any], hours: float) -> dict[str, Any]:
    """Returns how often a live request that reached the ceiling was tried and, while tries are
    left, when it is made again."""
    attempts = entry.get("attempts", 0) + 1
    if attempts >= ATTEMPTS:
        return {"attempts": attempts}
    later = dt.datetime.fromisoformat(clock.now()) + dt.timedelta(hours=hours)
    return {"retry_after": later.isoformat(timespec="seconds"), "attempts": attempts}
