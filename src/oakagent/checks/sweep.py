"""The loop a per-tick side check runs over the reviewed pull requests of the queue."""

import contextlib
import dataclasses
import datetime as dt
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from oakagent import ledger
from oakagent.basis import clock, errors, identity, log, once
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Document, Store
from oakagent.checks import claims
from oakagent.config import Mode, Running
from oakagent.review.context import Context, visibility
from oakagent.review.pipeline import Pipeline, departed
from oakagent.snapshot import Snapshot


class Section(Protocol):
    """The settings a side check reads to decide where it runs: its `Running` mode and the glob
    patterns of the repositories it covers."""

    @property
    def run(self) -> Running: ...

    @property
    def repos(self) -> tuple[str, ...]: ...


class Listing(Section, Protocol):
    """The settings of a check that posts one list per pull request."""

    @property
    def per_tick(self) -> int: ...


class Reader(Protocol):
    """Reads a reviewed head from the run that reviewed it, and returns the entry to record, with
    the list to post as `body`, None when it found nothing."""

    def __call__(
        self,
        pipeline: Pipeline,
        snapshot: Snapshot,
        source: Path,
        previous: Mapping[str, Any],
        *,
        holds: Visibility,
    ) -> dict[str, Any]: ...


def reviewed(
    pipeline: Pipeline, queue: Sequence[dict[str, Any]], section: Section, need: Sequence[str] = ()
) -> Iterator[tuple[dict[str, Any], Snapshot, Path]]:
    """Yields each pull request the section enables whose head has a finished review, with its
    snapshot and the run that reviewed it."""
    ctx = pipeline.ctx
    for pr in queue:
        snapshot = Snapshot.from_pr(pr)
        if section.run is Running.OFF or not claims.matches(snapshot.repo, section.repos):
            continue
        source = ledger.reviewed_run(ctx.ledger.entry(snapshot.key), snapshot.head, need)
        if source:
            yield pr, snapshot, source


FAILURES = "check-failures"

# A case that keeps failing is tried again after 1, 4 and 16 ticks, then left; one that may hold
# an ACK is tried no less than once a day instead.
ATTEMPTS = 4


@contextlib.contextmanager
def attempted(failed: str, key: str) -> Iterator[None]:
    """Logs an operational failure and swallows it, so a later tick tries again. The deadline and
    a configuration error propagate and end the tick."""
    try:
        yield
    except errors.OPERATIONAL as error:
        log.info(f"{failed}: {key}: {error}")


def pending(entry: Mapping[str, Any] | None) -> bool:
    """Returns whether the case is not done yet and has not failed as often as a case may."""
    return entry is None or (entry.get("verdict") == "failed" and entry["failures"] < ATTEMPTS)


def due(entry: Mapping[str, Any] | None) -> bool:
    """Returns whether the case may be tried on this tick: never tried, or past its `retry_at`."""
    return (
        entry is None
        or "retry_at" not in entry
        or clock.parse(entry["retry_at"]) <= clock.parse(clock.now())
    )


def failure(entry: Mapping[str, Any] | None, interval: int) -> dict[str, Any]:
    """Returns `entry` with one more failure and the time it is tried again. The wait grows
    fourfold with each failure, up to a day."""
    failures = (entry or {}).get("failures", 0) + 1
    now = clock.now()
    wait = clock.backoff(failures, interval)
    return {
        "checked_at": now,
        "verdict": "failed",
        "failures": failures,
        "retry_at": (clock.parse(now) + wait).isoformat(timespec="seconds"),
        "posted": False,
    }


class Failures:
    """The cases of one check that failed, each tried again later as `failure` says and never left
    for good. A case is its key and the value it was checked against, so a new head or text is a
    new case."""

    def __init__(self, store: Store, check: str, interval: int) -> None:
        self.document = store.document(FAILURES)
        self.check, self.interval = check, interval

    def _entry(self, key: str, case: Any) -> dict[str, Any] | None:
        entry = self.document.read({}).get(f"{self.check}:{key}")
        return entry if entry and entry.get("case") == case else None

    def waiting(self, key: str, case: Any) -> bool:
        """Returns whether the case failed before and is not due on this tick."""
        entry = self._entry(key, case)
        return entry is not None and not due(entry)

    def lasted(self, key: str, case: Any) -> dt.timedelta:
        """Returns how long the case kept failing, from its first failure to its latest."""
        entry = self._entry(key, case) or {}
        if "since" not in entry:
            return dt.timedelta()
        return clock.parse(entry["checked_at"]) - clock.parse(entry["since"])

    def last[T](self, items: Iterable[T], key: Callable[[T], str]) -> list[T]:
        """Returns `items` with those that failed before after the rest, so they cannot hold the
        rest up."""
        recorded = {
            k.split(":", 1)[1] for k in self.document.read({}) if k.startswith(f"{self.check}:")
        }
        return sorted(items, key=lambda item: key(item) in recorded)

    @contextlib.contextmanager
    def attempt(self, failed: str, key: str, case: Any) -> Iterator[None]:
        """Works as `attempted`, but records the failure and clears it on a success. A case the
        deadline cut is recorded too, so a case too slow for the tick cannot go first on every
        tick."""
        name = f"{self.check}:{key}"
        try:
            yield
        except (errors.Expired, *errors.OPERATIONAL) as error:
            log.info(f"{failed}: {key}: {error}")
            before = self._entry(key, case) or {}
            entry = failure(before, self.interval) | {"case": case}
            entry["since"] = before.get("since", entry["checked_at"])
            with self.document.mutate({}) as latest:
                latest[name] = entry
            if isinstance(error, errors.Expired):
                raise
        else:
            if name in self.document.read({}):
                with self.document.mutate({}) as latest:
                    latest.pop(name, None)


def earlier(previous: Mapping[str, Any], keys: Sequence[str]) -> list[dict[str, Any]]:
    """Returns the `keys` of `previous` as a one-item list to append to the entry's history, or an
    empty list when there was no earlier entry."""
    return [{k: previous[k] for k in keys if k in previous}] if previous else []


def speaks(section: Section, repo: str) -> bool:
    """Returns whether the section posts on this repository's pull requests."""
    return section.run is Running.LIVE and claims.matches(repo, section.repos)


def record(document: Document, key: str, result: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Saves `result` under `key` and returns the pair a check reports."""
    with document.mutate({}) as latest:
        latest[key] = result
    return key, result


def tally(store: Store, name: str, flagged: str) -> dict[str, int]:
    """Counts the entries the document holds and the entries among them that found an issue."""
    entries = store.document(name).read({})
    return {"checked": len(entries), flagged: sum(1 for e in entries.values() if e.get("issues"))}


def review_outbox(snapshot: Snapshot, body: str, tag: str) -> dict[str, Any]:
    """Returns the outbox for `body` as a comment review at the head, found again by `tag`."""
    reviews = f"/repos/{snapshot.repo}/pulls/{snapshot.number}/reviews"
    # The payload is a body-only review that neither approves nor asks for changes.
    payload = {"commit_id": snapshot.head, "event": "COMMENT", "body": body}
    return once.outbox(reviews, payload, reviews, tag)


def listed(
    pipeline: Pipeline,
    queue: Sequence[dict[str, Any]],
    section: Listing,
    name: str,
    noun: str,
    marker: str,
    read: Reader,
) -> list[tuple[str, dict[str, Any]]]:
    """Reads at most `per_tick` pull requests whose reviewed head the check `name` did not read
    yet. A list read while publishing was off is sent without a second read once publishing is
    on. A pull request gets one list, never edited, because a bot without write access cannot
    edit a review."""
    ctx = pipeline.ctx
    if section.run is Running.OFF:
        return []
    done: list[tuple[str, dict[str, Any]]] = []
    document = ctx.store.document(name)
    sendable = ctx.mode is Mode.LIVE and section.run is Running.LIVE
    failures = Failures(ctx.store, name, ctx.config.tick.interval_secs)

    # A failed attempt counts toward the limit too, so a provider that is down costs no more.
    failed = 0
    with ctx.store.lock(f"checks/{name}", timeout=10):
        for pr in failures.last(queue, lambda pr: Snapshot.from_pr(pr).key):
            if len(done) + failed >= section.per_tick:
                break
            snapshot = Snapshot.from_pr(pr)
            # Nothing is posted on a pull request of an author the operator named.
            if identity.author(pr) in ctx.config.github.no_post_authors:
                continue
            previous = document.read({}).get(snapshot.key) or {}
            entry = ctx.ledger.entry(snapshot.key)
            source = Path(folder) if (folder := entry.get("run_dir")) else None
            if previous.get("sending"):
                # The pull request's one list may be on it already, whatever its head is now.
                if not sendable:
                    continue
                result = dict(previous)
            elif (
                not claims.matches(snapshot.repo, section.repos)
                or entry.get("head_sha") != snapshot.head
                or not source
                or not (source / "diff.patch").is_file()
                or previous.get("review_id")
            ):
                continue
            elif previous.get("head") == snapshot.head:
                if not sendable or previous.get("body") is None or previous.get("unsent"):
                    continue
                result = dict(previous)
            elif failures.waiting(snapshot.key, snapshot.head):
                continue
            else:
                result = None
                with failures.attempt(f"{noun} check failed", snapshot.key, snapshot.head):
                    holds = visibility(pr)
                    result = read(pipeline, snapshot, source, previous, holds=holds)
                if result is None:
                    failed += 1
                    continue
            if sendable and result["body"] is not None and not result.get("sending"):
                result["sending"] = review_outbox(snapshot, result["body"], marker)
            done.append(record(document, snapshot.key, result))
            if result.get("sending"):
                send(ctx, document, snapshot, result, f"{noun} not sent")
    return done


def send(
    ctx: Context, document: Document, snapshot: Snapshot, result: dict[str, Any], failed: str
) -> None:
    """Posts the review in `result["sending"]` at most once and records where it landed, or
    that GitHub refused it for good as `unsent`. The outbox is saved as sending before the
    post. Once the pull request closed or left the head `result` is about, an earlier try is only
    looked for, and a list never posted is dropped, so the next head gets its own. `failed` names
    the check in the log when the post fails."""
    key = snapshot.key
    sending = result["sending"]
    identity.verify(ctx.identity, ctx.github)
    with attempted(failed, key):
        if departed(ctx, dataclasses.replace(snapshot, head=result["head"])):
            sent = once.landed(ctx, sending) if sending.get("tried") else None
            if sent is None:
                if not once.unsettled(sending):
                    del result["sending"]
                record(document, key, result)
                return
        else:
            sent = once.deliver(ctx, sending, lambda: record(document, key, result))
        del result["sending"]
        if sent is None:
            result["unsent"] = True
        else:
            result.update(
                review_id=sent["id"],
                url=sent.get("html_url"),
                published=result["body"],
                published_at=clock.now(),
            )
        record(document, key, result)
