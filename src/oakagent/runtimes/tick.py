"""One tick: the queue, the checks beside the review, the reviews, and the feedback on earlier
comments."""

import contextlib
import dataclasses
import datetime as dt
import enum
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent import futures
from pathlib import Path
from typing import Any

from oakagent import features, ledger, stages
from oakagent.basis import (
    clock,
    disk,
    errors,
    events,
    github,
    host,
    identity,
    log,
    store,
)
from oakagent.checks import (
    acks,
    backfilled,
    commit_messages,
    decisions,
    deferred,
    description,
    docs,
    entry_proofs,
    followup,
    retried,
    typos,
)
from oakagent.checks.service import Phase, Service
from oakagent.config import Mode, Running
from oakagent.feedback import acceptance, harvest, landed, outcomes, replies
from oakagent.review import coverage, guard, publish, questions
from oakagent.review.context import Context
from oakagent.review.pipeline import Outcome, Pipeline
from oakagent.runtimes import checked, turns, upkeep
from oakagent.snapshot import Snapshot
from oakagent.threads import answers, mentions

# A file in the home's state that a deploy writes: no further review starts, the reviews running
# finish, and a tick that would start the next at once ends instead.
STOP_AFTER_TICK = "stop-after-tick"
# The share of the window the work before reviews may take, so it cannot take it all.
BEFORE_REVIEWS = 1 / 3
# The share of that work the feedback may take, so the checks before reviews keep the rest.
FEEDBACK = 1 / 2
# The share of the grace after reviews kept for measuring outcomes, so the checks cannot take it.
MEASURING = 1 / 4
RECIPE = re.compile(r"[0-9a-f]{64}")
# A batch of reviews samples free memory this often while it runs, since its reviews peak inside
# it and not between batches.
MEMORY_SAMPLE_SECONDS = 5.0
# Narrowed reviews widen again only once free memory clears `limits.min_free_memory_pct` by this
# many points, so a level near the floor does not flip the width every batch.
MEMORY_MARGIN_PCT = 10


def record_queue(pipeline: Pipeline) -> list[dict[str, Any]]:
    """Returns the open pull requests the tick would review, oldest first. It also writes them to
    `queue.json` for inspection, with the recipe it would review them under, beside the ones it
    leaves out with why and the time it listed them."""
    at = clock.now()
    queue, left = pipeline.sweep()

    def item(pr: dict[str, Any]) -> dict[str, Any]:
        snapshot = Snapshot.from_pr(pr)
        return {
            "repo": snapshot.repo,
            "number": pr["number"],
            "head": snapshot.head,
            "author": identity.author(pr),
            "created_at": pr["created_at"],
            "draft": pr.get("draft", False),
        }

    disk.write(
        pipeline.ctx.store.root / "queue.json",
        {
            "at": at,
            "queue": [item(pr) | {"recipe": pipeline.recipe} for pr in queue],
            "skipped": [item(pr) | {"reason": reason} for pr, reason in left],
        },
    )
    return queue


# How long one listing made for readers may take.
LISTING_SECS = 120
# How long one pass over the conversations during the reviews may take: a reply may wait on its
# experiments, each up to `conversations.experiment_secs`.
CONVERSING_SECS = 1800


@contextlib.contextmanager
def repeating(name: str, every: float, work: Callable[[], None]) -> Iterator[None]:
    """Runs `work` in a thread every `every` seconds while the block runs, never when `every` is
    0. The block's end waits for a run under way."""
    stop = threading.Event()

    def keep() -> None:
        while not stop.wait(every):
            work()

    thread = threading.Thread(target=keep, name=name, daemon=True)
    if every:
        thread.start()
    try:
        yield
    finally:
        stop.set()
        if every:
            thread.join()


def listing(pipeline: Pipeline) -> contextlib.AbstractContextManager[None]:
    """Records the queue every `tick.queue_refresh_secs` while the block runs, so `queue.json`
    stays current for readers through a long tick, also once its window closed or its cap was
    reached and reviews stopped listing it. Each listing has a deadline of its own, and a listing
    that fails is left for the next."""

    def again() -> None:
        deadline = pipeline.ctx.deadline.until(time.monotonic() + LISTING_SECS)
        try:
            record_queue(pipeline.within(deadline))
        except (errors.Expired, *errors.OPERATIONAL) as error:
            log.info(f"queue not recorded again: {error}")

    return repeating("queue-listing", pipeline.ctx.config.tick.queue_refresh_secs, again)


def conversing(
    pipeline: Pipeline, queue: list[dict[str, Any]], rows: Sequence[Service]
) -> contextlib.AbstractContextManager[None]:
    """Runs `rows`, the mentions and the conversations, every `tick.converse_secs` while the
    reviews run, so a person who asks during a long review is answered within that time rather
    than at the next tick. Each pass has a deadline of its own and keeps to the tick's stop."""

    def again() -> None:
        deadline = pipeline.ctx.deadline.until(time.monotonic() + CONVERSING_SECS)
        try:
            side(pipeline.within(deadline), queue, rows)
        except (github.Limited, errors.Fatal, *errors.OPERATIONAL) as error:
            log.info(f"conversations not answered again: {error}")

    return repeating("conversations", pipeline.ctx.config.tick.converse_secs, again)


def adopt(pipeline: Pipeline, previous: str, *, keeps_acks: bool = False) -> int:
    """Marks the reviews made under an earlier recipe as made under the current one, and returns
    how many. Reading those heads again waits for the next push. Each adopted review keeps every
    recipe it was made under, the first one first, and loses the count of comments it posted. It
    gets no ACK until a review under the current recipe, unless `keeps_acks` says the change since
    can only drop findings, here and at every earlier adoption. In dry mode the reviews are only
    counted. A review an unvouched change of identity rests on is never adopted."""
    if not RECIPE.fullmatch(previous):
        raise errors.Error("adopt-recipe takes the full earlier recipe")
    current, state = pipeline.recipe, pipeline.ctx.store.document("state")
    if current == previous:
        return 0

    def adoptable(entry: Mapping[str, Any]) -> bool:
        # A review whose commits changed identity unvouched is the one fresh review an ACK may
        # rest on, so it is reviewed again under the new recipe.
        if entry.get("recipe") != previous:
            return False
        root = entry.get("run_dir")
        return not (root and guard.load(Path(root)).unadoptable())

    if pipeline.ctx.mode is Mode.DRY:
        reviewed = state.read(ledger.empty()).get("reviewed", {}).values()
        return sum(map(adoptable, reviewed))
    kept = 0
    with state.mutate(ledger.empty()) as data:
        for entry in data.get("reviewed", {}).values():
            if adoptable(entry):
                entry.pop("posted", None)
                entry.update(
                    recipe=current,
                    adopted={
                        "from": [*ledger.adopted_from(entry), previous],
                        "at": clock.now(),
                        "keeps_acks": keeps_acks and not ledger.earlier_recipe(entry),
                    },
                )
                kept += 1
    return kept


class OutOfTime(errors.Expired):
    """The tick's time ran out during its reviews, with a pull request still to look at. `again`
    is true when a review made progress first, so the next tick may start at once, as after a tick
    that leaves reviews waiting."""

    def __init__(self, message: str, *, again: bool) -> None:
        super().__init__(message)
        self.again = again


class Next(enum.Enum):
    """When the next tick starts: on the schedule, or at once while reviews still wait."""

    SCHEDULE = "schedule"
    NOW = "now"


@dataclasses.dataclass(frozen=True)
class Reviewed:
    attempted: int
    next: Next
    crashed: int = 0
    counts: Mapping[str, int] = dataclasses.field(default_factory=dict)
    waiting: bool = False


@dataclasses.dataclass(frozen=True)
class TickReport:
    """The outcome of one tick. `counts` tallies the reviews: reviewed, failed, posted and cut by
    the deadline. `waiting` tells whether reviews were still owed when the tick ended. `skipped`
    names the checks an error or the deadline skipped. `harvested` tells whether the feedback
    harvest finished."""

    queued: int
    attempted: int
    next: Next
    crashed: int = 0
    counts: Mapping[str, int] = dataclasses.field(default_factory=dict)
    waiting: bool = False
    skipped: Sequence[str] = ()
    harvested: bool = True


def times_cut(cut: Mapping[str, Any], key: str, head: str) -> int:
    """Returns how many ticks in a row the deadline cut the review of this head."""
    entry = cut.get(key)
    return entry["times"] if entry and entry.get("head") == head else 0


def mark_cut(held: store.Store, key: str, head: str | None) -> None:
    """Records a review the deadline cut, by head, and how often. A `head` of `None` clears the
    record, as a finished review does."""
    with held.document("cut-reviews").mutate({}) as cut:
        if head:
            cut[key] = {"head": head, "times": times_cut(cut, key, head) + 1}
        else:
            cut.pop(key, None)


def quiet(held: store.Store, snapshot: Snapshot, minutes: int) -> bool:
    """Returns whether the head has stood `minutes` since this harness first saw it, so a burst of
    pushes is reviewed once, at its last head. A pull request held back for `turns.SETTLE_MOST`
    periods goes anyway, so one that never stops moving is still reviewed."""
    if not minutes:
        return True
    now = dt.datetime.fromisoformat(clock.now())
    first = acks.first_seen(held, snapshot)
    with held.document("settling").mutate({}) as waiting:
        since = dt.datetime.fromisoformat(waiting.setdefault(snapshot.key, clock.now()))
        if turns.settled(first, since, minutes, now):
            del waiting[snapshot.key]
            return True
    return False


def mark_busy(held: store.Store, snapshot: Snapshot) -> None:
    """Holds back a head whose review found a lock held for `turns.BUSY_SECONDS`, so a tick that
    starts at once does not try it again while the lock is still held."""
    now = time.time()
    with held.document(turns.BUSY).mutate({}) as busy:
        for key in [k for k, e in busy.items() if e.get("until", 0) <= now]:
            del busy[key]
        busy[snapshot.key] = {"head": snapshot.head, "until": now + turns.BUSY_SECONDS}


def recipe_review(held: store.Store, most: int, snapshot: Snapshot, *, take: bool = True) -> bool:
    """Returns whether this head, owed a review only for a recipe change, holds or may take one of
    the `most` places a day gives, which open one at a time over the day. With `take`, a free
    place is taken. A place taken stays with the head for a day, so asking again costs none."""
    now, head = time.time(), f"{snapshot.key}@{snapshot.head}"
    with held.document("recipe-reviews").mutate({}) as places:
        heads = turns.places(places, now)
        if take and turns.placed(head, heads, most, now):
            heads.setdefault(head, now)
        places.clear()
        places["taken"] = heads
        return turns.placed(head, heads, most, now)


def give_back(held: store.Store, snapshot: Snapshot) -> None:
    """Frees the recipe place of a head whose review did not start."""
    head = f"{snapshot.key}@{snapshot.head}"
    with held.document("recipe-reviews").mutate({}) as places:
        (places.get("taken") or {}).pop(head, None)


def _order_queue(pipeline: Pipeline, queue: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    ctx = pipeline.ctx
    held = ctx.store
    cut = held.document("cut-reviews").read({})

    def turn(pr: dict[str, Any]) -> int:
        # A review cut once goes first, with the whole budget; one cut twice, once its backoff ends,
        # goes last.
        snapshot = Snapshot.from_pr(pr)
        return {0: 1, 1: 0}.get(times_cut(cut, snapshot.key, snapshot.head), 2)

    def order(pr: dict[str, Any]) -> tuple[bool, int, int]:
        snapshot = Snapshot.from_pr(pr)
        # A review someone asked for through GitHub goes before all of that.
        asked = acks.requested(held, snapshot, pr, ctx.identity)
        # A chunk run waits for new heads, in dry mode too, where a dry result counts as unseen.
        recipe = pipeline.recipe
        reviewed = ctx.ledger.reviewed(snapshot, recipe, mode=ctx.mode)
        chunk = reviewed and coverage.owed(ctx, snapshot)
        return (not asked, turn(pr), 2 if chunk else ctx.ledger.priority(snapshot))

    return sorted(queue, key=order)


ACK = re.compile(r"\s*ACK\s+([0-9a-f]+)\b", re.I)


def acked(comment: Mapping[str, Any], head: str) -> bool:
    """Returns whether the comment opens with `ACK` and an abbreviation of this head. The
    abbreviation has at least 7 characters, unless the head itself is shorter."""
    found = ACK.match(comment.get("body") or "")
    sha = found.group(1).lower() if found else ""
    return bool(sha) and head.lower().startswith(sha) and len(sha) >= min(7, len(head))


def reviewed_elsewhere(pipeline: Pipeline, snapshot: Snapshot) -> bool:
    """Returns whether another reviewer posting under the bot's login already reviewed this head:
    a review on it, or an `ACK` of it in the conversation, by the login that this home did not
    post. A failed read returns false, so the head is reviewed here."""
    ctx = pipeline.ctx
    key = snapshot.key
    posted = {p["review_id"] for p in ctx.ledger.publications() if p["key"] == key}
    ack = acks.ledger(ctx.store).get(key) or {}
    said = {a["comment_id"] for a in [ack, *ack.get("history", [])] if a.get("comment_id")}
    try:
        reviews = ctx.github.pages(f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews")
        if any(
            identity.is_self(r, ctx.identity)
            and r.get("commit_id") == snapshot.head
            and r.get("id") not in posted
            for r in reviews
        ):
            return True
        comments = ctx.github.pages(f"/repos/{snapshot.repo}/issues/{snapshot.number}/comments")
    except errors.OPERATIONAL as error:
        log.info(f"reviews elsewhere not read; {key} is reviewed here: {error}")
        return False
    return any(
        identity.is_self(c, ctx.identity) and acked(c, snapshot.head) and c.get("id") not in said
        for c in comments
    )


def _head(pr: dict[str, Any]) -> str:
    snapshot = Snapshot.from_pr(pr)
    return f"{snapshot.key}@{snapshot.head}"


@dataclasses.dataclass
class _Reviewing:
    """One tick's queue and tallies, shared across parallel `review_one` calls, which only append
    to the lists."""

    pipeline: Pipeline
    remaining: list[dict[str, Any]]
    progressed: list[str] = dataclasses.field(default_factory=list)
    crashed: list[str] = dataclasses.field(default_factory=list)
    outage: list[str] = dataclasses.field(default_factory=list)
    tallied: list[str] = dataclasses.field(default_factory=list)
    # The pull requests whose reviewed head was asked for again, so they are reviewed afresh.
    fresh: set[str] = dataclasses.field(default_factory=set)
    # `refresh` lists the open pull requests again for `tick.queue_refresh_secs`, and `fetched` is
    # when the last list was made.
    refresh: Callable[[], list[dict[str, Any]]] | None = None
    fetched: float = dataclasses.field(default_factory=time.monotonic)
    # `taken` holds the heads, as `key@head`, this tick took, and `found` those the login reviewed
    # elsewhere.
    taken: set[str] = dataclasses.field(default_factory=set)
    found: set[str] = dataclasses.field(default_factory=set)
    # Whether this tick already told that the budget held a review back.
    budgeted: bool = False
    # Whether free disk space is under the floor, so only pending posts go out.
    short: bool = False

    def renew(self) -> None:
        """Lists the open pull requests again once the queue is `tick.queue_refresh_secs` old and
        the window is still open, so a pull request opened or pushed to meanwhile is reviewed in
        this tick. A head this tick took is not taken again. A listing that fails or runs out of
        time keeps the queue in hand."""
        ctx = self.pipeline.ctx
        every, now = ctx.config.tick.queue_refresh_secs, time.monotonic()
        if not every or self.refresh is None or not self.fetched + every <= now < ctx.deadline.end:
            return
        try:
            ordered = _order_queue(self.pipeline, self.refresh())
        except (errors.Expired, *errors.OPERATIONAL) as error:
            if ctx.deadline.stopped:
                raise
            log.info(f"queue not listed again; the tick goes on with the one it has: {error}")
        else:
            self.remaining = [pr for pr in ordered if _head(pr) not in self.taken]
        self.fetched = time.monotonic()

    def elsewhere(self, snapshot: Snapshot) -> bool:
        """Returns `reviewed_elsewhere`, remembering each head found reviewed elsewhere. GitHub is
        not asked about that head again when a queue listed again passes over it."""
        head = f"{snapshot.key}@{snapshot.head}"
        if head not in self.found and reviewed_elsewhere(self.pipeline, snapshot):
            self.found.add(head)
        return head in self.found

    def pick(self, take: bool = True) -> tuple[dict[str, Any], int] | None:
        """Returns the next pull request to review and its slot. Only a pick that takes one lists
        the queue again, because the check for reviews left waiting reads the queue in hand."""
        if take:
            self.renew()
        picked = self._next(take)
        if picked and take:
            self.taken.add(_head(picked[0]))
        return picked

    def _next(self, take: bool) -> tuple[dict[str, Any], int] | None:
        ctx = self.pipeline.ctx
        held, tick = ctx.store, ctx.config.tick
        budget = ctx.config.limits.max_tokens_per_day
        while self.remaining:
            pr = self.remaining.pop(0)
            snapshot = Snapshot.from_pr(pr)
            recipe = self.pipeline.recipe
            if ctx.ledger.deferred(snapshot):
                continue
            busy = held.document(turns.BUSY).read({})
            if turns.busy_until(busy, snapshot.key, snapshot.head) > time.time():
                continue
            if ctx.ledger.reviewed(snapshot, recipe, mode=ctx.mode) and not coverage.owed(
                ctx, snapshot
            ):
                if not acks.asked_again(ctx, snapshot, pr):
                    continue
                self.fresh.add(snapshot.key)
            # A review someone asked for does not wait.
            elif not acks.requested(held, snapshot, pr, ctx.identity) and not quiet(
                held, snapshot, tick.settle_minutes
            ):
                continue
            # Posting a validated pending result calls no model, so it does not use a review slot.
            posting = ctx.ledger.priority(snapshot) == 0
            # This home never leaves to another reviewer the work it owes on a head it reviewed
            # itself: the rest of a chunked review, or a review under a new recipe.
            if (
                tick.skip_heads_reviewed_elsewhere
                and not posting
                and snapshot.key not in self.fresh
                and not coverage.owed(ctx, snapshot)
                and not ctx.ledger.rereview(snapshot, recipe, mode=ctx.mode)
                and self.elsewhere(snapshot)
            ):
                log.info(
                    f"reviewed under the same login elsewhere: {snapshot.key}@{snapshot.head[:7]}"
                )
                continue
            if not posting and self.short:
                log.info(f"free disk space under limits.min_free_gb; no review: {snapshot.key}")
                continue
            if not posting and budget and not stages.affordable(held, ctx.config):
                log.info(f"limits.max_tokens_per_day reached; no model review: {snapshot.key}")
                if not self.budgeted:
                    self.budgeted = True
                    events.emit(held.root, "budget-hit", repo=snapshot.repo, number=snapshot.number)
                continue
            # A recipe change makes every open pull request due, so a day reviews only a few again.
            if ctx.ledger.rereview(snapshot, recipe, mode=ctx.mode) and not recipe_review(
                held, tick.max_recipe_reviews_per_day, snapshot, take=take
            ):
                continue
            return pr, 0 if posting else 1
        return None

    def review_one(self, bounded: Pipeline, pr: dict[str, Any], slot: int) -> int:
        """Reviews one pull request, between a `review-started` and a `review-ended` event, and
        returns the slot it used."""
        held, snapshot = self.pipeline.ctx.store, Snapshot.from_pr(pr)
        named = {"repo": snapshot.repo, "number": snapshot.number}
        events.emit(held.root, "review-started", **named, head=snapshot.head)
        began, outcome = time.monotonic(), "stopped"
        try:
            used, outcome = self._review(bounded, snapshot, slot)
        except github.Limited:
            outcome = "rate-limit"
            raise
        finally:
            secs = round(time.monotonic() - began, 1)
            events.emit(held.root, "review-ended", **named, outcome=outcome, secs=secs)
        return used

    def _review(self, bounded: Pipeline, snapshot: Snapshot, slot: int) -> tuple[int, str]:
        ctx = self.pipeline.ctx
        held = ctx.store
        # Every model-backed attempt uses its slot, so an outage cannot fan out across the queue.
        try:
            outcome = bounded.review(
                snapshot.repo, snapshot.number, fresh=snapshot.key in self.fresh
            )
            done = outcome is not Outcome.SKIPPED
            if done:
                self.tallied.append("failed" if outcome is Outcome.FAILED else "reviewed")
                if outcome is Outcome.PUBLISHED:
                    self.tallied.append("posted")
                self.progressed.append(snapshot.repo)
            else:
                give_back(held, snapshot)
            mark_cut(held, snapshot.key, None)
            return (slot if done else 0), outcome.value
        except errors.Unslotted as error:
            # The review never started, so its head is not too big for the tick: it is neither
            # counted as cut nor charged to the host.
            give_back(held, snapshot)
            log.info(f"review not started, no VM slot came free; the next tick tries it: {error}")
            return 0, "unslotted"
        except errors.Expired as error:
            mark_cut(held, snapshot.key, snapshot.head)
            self.progressed.append(snapshot.repo)
            self.tallied.append("cut")
            again = times_cut(held.document("cut-reviews").read({}), snapshot.key, snapshot.head)
            then = "the next tick starts with it"
            if again > 1:
                # A head cut twice will not fit the next tick either: it backs off, and is tried
                # again until it fits.
                cut_off = f"cut off by the tick deadline {again} times"
                ctx.ledger.failed(snapshot, cut_off, recipe=bounded.recipe, host=True)
                then = "it backs off and then waits behind the queue"
            log.info(f"review cut off by the tick deadline; {then}: {snapshot.key}: {error}")
            return slot, "cut"
        except errors.Busy:
            log.info(f"busy; it waits a few minutes: {snapshot.key}")
            give_back(held, snapshot)
            mark_busy(held, snapshot)
            events.emit(held.root, "lock-held", repo=snapshot.repo, number=snapshot.number)
            return 0, "busy"
        except github.Limited:
            raise
        except errors.Unavailable as error:
            # The endpoint failed, not the pull request, so no further review starts in this tick.
            log.info(f"model endpoint unavailable; no further reviews this tick: {error}")
            give_back(held, snapshot)
            self.outage.append(snapshot.key)
            self.tallied.append("failed")
            return slot, "outage"
        except (errors.ConfigError, *errors.OPERATIONAL) as error:
            log.info(f"review failed; retry backs off: {snapshot.key}: {error}")
            self.tallied.append("failed")
            return slot, "failed"
        except Exception as error:
            # One PR's unexpected failure must not end the tick for the rest of the queue.
            self.crashed.append(snapshot.key)
            self.tallied.append("failed")
            log.crashed(f"review crashed: {snapshot.key}", error)
            return slot, "crashed"


def _width(width: int, concurrency: int, lowest: int | None, floor: int) -> int:
    """Returns how many reviews run at once after a stretch whose free memory fell to `lowest`
    percent: one below `floor`, all of `concurrency` from `MEMORY_MARGIN_PCT` above it, and
    `width` unchanged between the two or with no reading."""
    if lowest is None:
        return width
    if lowest < floor:
        return 1
    return concurrency if lowest >= floor + MEMORY_MARGIN_PCT else width


def _lower(lowest: int | None, level: int | None) -> int | None:
    return level if lowest is None else lowest if level is None else min(lowest, level)


def _review_batches(reviewing: _Reviewing) -> tuple[int, bool]:
    """Returns the slots the reviews used and whether the window closed on picked reviews."""
    pipeline = reviewing.pipeline
    ctx = pipeline.ctx
    held, tick = ctx.store, ctx.config.tick
    attempted, waiting = 0, False
    concurrency = max(1, tick.review_concurrency)
    width, lowest = concurrency, None
    # The window bounds review starts; a started review finishes under its own cap.
    window = ctx.deadline.end
    while attempted < tick.max_prs and not reviewing.outage:
        # Choosing a review may read GitHub, which the tick's deadline bounds: past the window no
        # review starts, so choose none and leave the rest to the next tick.
        if time.monotonic() >= window:
            waiting = waiting or bool(reviewing.remaining)
            break
        if (held.root / STOP_AFTER_TICK).exists():
            log.info(f"state/{STOP_AFTER_TICK}: no further review starts")
            waiting = waiting or bool(reviewing.remaining)
            break
        # Reviews run in parallel only while the machine has memory to spare, else one at a time.
        lowest = _lower(lowest, host.memory_level())
        chosen = _width(width, concurrency, lowest, ctx.config.limits.min_free_memory_pct)
        if chosen != width:
            events.emit(held.root, "memory-shed", free_pct=lowest, width=chosen)
        width, lowest = chosen, None
        # A batch never takes the tick past its review limit.
        batch: list[tuple[dict[str, Any], int]] = []
        try:
            for _ in range(min(width, tick.max_prs - attempted)):
                item = reviewing.pick()
                if item:
                    batch.append(item)
        except errors.Expired:
            if ctx.deadline.stopped:
                raise
            # The window closed while a pick read GitHub. The chosen reviews wait, and the tick goes
            # on to the work after its reviews.
            log.info("tick window closed while choosing reviews; no further review starts")
            for pr, _ in batch:
                give_back(held, Snapshot.from_pr(pr))
            waiting = True
            break
        if not batch:
            break
        if time.monotonic() >= window:
            log.info("tick window closed; no further review starts")
            for pr, _ in batch:
                give_back(held, Snapshot.from_pr(pr))
            waiting = True
            break
        bounded = pipeline.within(
            ctx.deadline.until(max(window, time.monotonic() + tick.review_cap_secs))
        )
        if concurrency == 1:
            attempted += reviewing.review_one(bounded, *batch[0])
            continue
        with futures.ThreadPoolExecutor(max_workers=len(batch)) as pool:
            started = [pool.submit(reviewing.review_one, bounded, pr, slot) for pr, slot in batch]
            while futures.wait(started, timeout=MEMORY_SAMPLE_SECONDS).not_done:
                lowest = _lower(lowest, host.memory_level())
        attempted += sum(f.result() for f in started)
    return attempted, waiting


def reviews(
    pipeline: Pipeline,
    queue: Sequence[dict[str, Any]],
    *,
    refresh: Callable[[], list[dict[str, Any]]] | None = None,
    fetched: float | None = None,
) -> Reviewed:
    """Reviews the queue, listed at `fetched`, within the tick's caps and window. `refresh` lists
    the queue again for `tick.queue_refresh_secs`."""
    reviewing = _Reviewing(
        pipeline,
        _order_queue(pipeline, queue),
        refresh=refresh,
        fetched=time.monotonic() if fetched is None else fetched,
        short=upkeep.short_of_disk(pipeline.ctx.home, pipeline.ctx.config),
    )
    attempted, waiting = _review_batches(reviewing)
    if not waiting:
        try:
            waiting = reviewing.pick(take=False) is not None
        except errors.Expired:
            if pipeline.ctx.deadline.stopped:
                raise
            # Past the window a pick cannot read GitHub, so every pull request left waits for the
            # next tick.
            waiting = bool(reviewing.remaining)
    # The next tick starts at once only after a review made progress. When all fail, the schedule
    # paces the retries.
    then = Next.NOW if waiting and reviewing.progressed else Next.SCHEDULE
    return Reviewed(attempted, then, len(reviewing.crashed), Counter(reviewing.tallied), waiting)


def feedback(
    pipeline: Pipeline,
    queue: Sequence[dict[str, Any]],
    *,
    scoped: bool = False,
    measured: bool = True,
) -> bool:
    """Harvests the feedback since the last tick: labels, replies and, when `measured`, the
    outcomes of comments whose line changed. Returns whether the harvest finished.

    A scoped pass only harvests its pull requests: reading replies spans every repository, so many
    parallel jobs would each repeat it."""
    ctx = pipeline.ctx
    keys = [Snapshot.from_pr(pr).key for pr in queue]
    updated = {Snapshot.from_pr(pr).key: pr["updated_at"] for pr in queue if pr.get("updated_at")}
    try:
        stats = harvest.harvest(ctx, keys, updated=updated)
    except (errors.Expired, *errors.OPERATIONAL) as error:
        # A backfill of outcomes ran the feedback out of time, or GitHub failed. Either way the
        # rest of the tick goes on.
        if ctx.deadline.stopped:
            raise
        log.info(f"feedback skipped: {error}")
        return False
    log.info(f"feedback: {stats['updated']} refreshed; {len(stats['failures'])} failed PRs")
    if scoped:
        return True
    try:
        for key, outcome in replies.read_replies(ctx).items():
            log.info(f"replies read: {key} {outcome}")
    except (errors.Expired, errors.Error) as error:
        if ctx.deadline.stopped:
            raise
        log.info(f"replies not read: {error}")
    try:
        if found := checked.check(ctx):
            log.info(checked.said(checked.latest(ctx.home)))
            for kind in checked.KINDS:
                if found[kind]:
                    log.info(f"differs from GitHub, {kind}: {', '.join(map(str, found[kind]))}")
    except (errors.Expired, *errors.OPERATIONAL) as error:
        if ctx.deadline.stopped:
            raise
        log.info(f"records not checked against GitHub: {error}")
    except Exception as error:
        # A bug in the check must not stop the reviews.
        log.crashed("records not checked against GitHub", error)
    if measured:
        measure(pipeline)
    return True


def measure(pipeline: Pipeline) -> None:
    """Reads the outcomes of comments whose line changed and what merged code did about each
    comment, when `outcomes.run` is on, then writes the acceptance report."""
    ctx = pipeline.ctx
    settings = ctx.config.outcomes
    if settings.run is not Running.OFF:
        try:
            for key, outcome in outcomes.read_outcomes(ctx, settings.per_tick).items():
                log.info(f"outcome read: {key} {outcome}")
        except (errors.Expired, errors.Error) as error:
            if ctx.deadline.stopped:
                raise
            log.info(f"outcomes not read: {error}")
        try:
            for key, verdict in landed.read_landed(ctx, settings.per_tick).items():
                log.info(f"merged code read: {key} {verdict}")
        except (errors.Expired, errors.Error) as error:
            if ctx.deadline.stopped:
                raise
            log.info(f"merged code not read: {error}")
    acceptance.acceptance_report(ctx.store, exclude=ctx.config.metrics.exclude_prs)


def totals(ctx: Context) -> dict[str, Any]:
    """Returns the tallies the checks beside the review have recorded so far."""
    store = ctx.store
    return {
        "acks": acks.summary(store),
        "review_points": followup.summary(store),
        "descriptions": description.summary(store),
        "decisions": decisions.summary(store),
        "commit_messages": commit_messages.summary(store),
        "questions": questions.summary(ctx.ledger),
    }


def side(
    pipeline: Pipeline, queue: list[dict[str, Any]], rows: Sequence[Service]
) -> tuple[int, list[str]]:
    """Runs each row's check and logs its entries, one line each. Returns how many rows crashed
    and the labels of the rows skipped. An operational failure is logged as one line and a bug
    with its traceback. Either way the tick goes on, unless it was stopped."""
    crashed, skipped = 0, []
    for service in rows:
        label = service.label
        try:
            for key, entry in service.run(pipeline, queue):
                log.info(service.line(key, entry))
        except github.Limited:
            raise
        except (errors.Fatal, *errors.OPERATIONAL) as error:
            if pipeline.ctx.deadline.stopped:
                raise
            log.info(f"{label} skipped: {error}")
            skipped.append(label)
        except Exception as error:
            log.crashed(f"{label} crashed", error)
            crashed += 1
    return crashed, skipped


def mentioned(key: str, m: Mapping[str, Any]) -> str:
    return f"mention recorded: {m['author']} at {m['url']}"


def tick(ctx: Context, queue: list[dict[str, Any]] | None = None) -> TickReport:
    """Runs one scheduled pass: feedback, mentions, the checks owed for reviews already done, new
    reviews within the caps, then the checks of their heads.

    Given a queue, the pass is about those pull requests alone.
    """
    pipeline = Pipeline(ctx)
    scoped = pipeline.scoped = queue is not None
    chat = None if scoped or ctx.config.chat.run is Running.OFF else features.load("chat")
    # A publication whose answer was lost is reconciled here, before feedback reads the posts and
    # before upkeep may remove its run.
    try:
        publish.orphans(ctx)
    except errors.OPERATIONAL as error:
        log.info(f"publications not reconciled: {error}")
    queue = record_queue(pipeline) if queue is None else queue
    now, before_reviews = time.monotonic(), ctx.deadline.left() * BEFORE_REVIEWS
    early = pipeline.within(ctx.deadline.until(now + before_reviews))
    harvesting = pipeline.within(ctx.deadline.until(now + before_reviews * FEEDBACK))
    # The outcome reader is a model: measuring goes after the reviews, taking none of their time.
    harvested = feedback(harvesting, queue, scoped=scoped, measured=False)
    # The description and decisions go before the ACKs, which wait until both are checked; ACKs
    # for finished reviews go out before new reviews, so one long review cannot hold them back.
    # People wait on a reply and a review can take hours, so conversations go before the reviews
    # and again while they run.
    services = [
        description.SERVICE,
        decisions.SERVICE,
        entry_proofs.SERVICE,
        # A review gets the checks it lacks before the findings they decide are posted.
        backfilled.SERVICE,
        # A deferred finding is posted before the ACK that counts it.
        deferred.SERVICE,
        acks.SERVICE,
        # After the ACKs, on the waits they just recorded; the review itself is this tick's or
        # the next one's.
        retried.SERVICE,
        answers.SERVICE,
        acks.ANSWERING,
        typos.SERVICE,
        docs.SERVICE,
        commit_messages.SERVICE,
    ]
    if chat:
        services.append(Service("chat", Phase.AFTER, lambda p, _: chat.run(p), chat.chatted))
    if ctx.config.mentions.run is not Running.OFF and not scoped:
        collected = lambda p, _: mentions.collect(p).items()  # noqa: E731
        services.insert(0, Service("mentions", Phase.TALK, collected, mentioned))
    before, talk, after = (
        [service for service in services if service.phase is phase] for phase in Phase
    )
    with contextlib.nullcontext() if scoped else listing(pipeline):
        crashed, skipped = side(early, queue, [*before, *talk])
        # A scoped pass is about its pull requests alone; it never lists the queue again.
        refresh = None if scoped else lambda: record_queue(pipeline)
        with contextlib.nullcontext() if scoped else conversing(pipeline, queue, talk):
            reviewed = reviews(pipeline, queue, refresh=refresh, fetched=now)
        # Later work keeps to the window, with grace so an overrunning review cannot starve it.
        grace = max(ctx.deadline.end, time.monotonic() + ctx.config.tick.after_reviews_secs)
        kept = 0 if scoped else ctx.config.tick.after_reviews_secs * MEASURING
        crashing, skipping = side(pipeline.within(ctx.deadline.until(grace - kept)), queue, after)
    if not scoped:
        measure(pipeline.within(ctx.deadline.until(grace)))
        log.info(f"totals: {totals(ctx)}")
    return TickReport(
        len(queue),
        reviewed.attempted,
        reviewed.next,
        reviewed.crashed + crashed + crashing,
        reviewed.counts,
        reviewed.waiting,
        skipped + skipping,
        harvested,
    )
