"""The record of the pull request snapshots that have been reviewed, published or failed."""

import datetime as dt
import enum
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from oakagent.basis import clock, errors
from oakagent.basis.store import Store
from oakagent.config import Mode
from oakagent.snapshot import Record, Snapshot

BASE_DELAY = 900
MAX_DELAY = 86400
# A failure that is the host's, not the pull request's, backs off to two hours at most.
HOST_MAX_DELAY = 7200
# Failures of one head after which it waits for a push, whatever the recipe: the backoff spans a day
# by then, longer than an outage of the model or of GitHub.
MAX_FAILURES = 8
# Host failures of one head after which it waits for a push: by then the waits
# alone add up to over five hours, so the head is too big for the host rather than unlucky.
HOST_MAX_FAILURES = 6
# The document that records each request a fix made, and the action a live fix took on it.
FIXES = "fixes"


class Status(enum.Enum):
    """The outcome recorded for a pull request's head. `CLEAN`, `PUBLISHED` and `COVERED` finish it,
    `PENDING` holds findings still to be posted, `FAILED` retries with backoff, and `OUTDATED` marks
    a result left unposted because the pull request moved on, or set aside to review the head
    again. `COVERED` means every
    finding was already said by an earlier comment."""

    CLEAN = "clean"
    PUBLISHED = "published"
    COVERED = "covered"
    PENDING = "pending"
    FAILED = "failed"
    OUTDATED = "outdated"


DONE = (Status.CLEAN.value, Status.PUBLISHED.value, Status.COVERED.value)
# The statuses of a review that finished, including one whose findings still wait to be posted.
REVIEWED = (*DONE, Status.PENDING.value)


class Entry(TypedDict, total=False):
    """The ledger's record of one pull request, keyed by `Snapshot.key`. It holds one head: a review
    or a failure of a new head replaces the record of the head before it."""

    snapshot: Record
    head_sha: str
    recipe: str
    run_dir: str
    status: str
    reviewed_at: str
    dry_run: bool
    failures: int
    retry_after: float
    error: str
    posted: int
    review_id: int
    coverage: dict[str, Any]
    adopted: dict[str, Any]
    # Who made the commits the reviews of this pull request read, as `authorship.seen` records it.
    identities: dict[str, Any]


class Post(TypedDict):
    """A review posted to GitHub. `marker` identifies it among the bot's posts, so one post is
    recorded once however often it is found."""

    marker: str
    review_id: int
    key: str
    snapshot: Record
    run_dir: str
    at: str
    comments: list[Mapping[str, Any]]


class State(TypedDict):
    """The ledger's document, `state.json`. `_check` refuses to replace one whose shape it does not
    recognize."""

    reviewed: dict[str, Entry]
    publications: NotRequired[list[Post]]


class Listing(TypedDict, total=False):
    """The record in `open-prs.json`: when each pull request was last listed open (`open`), and
    when each repository was last listed in full (`at`)."""

    at: dict[str, str]
    open: dict[str, str]


def reviewed_run(entry: Entry, head: str, need: Sequence[str] = ()) -> Path | None:
    """Returns the run folder of a finished review at `head` that holds every file named in
    `need`, or None."""
    folder = Path(run_dir) if (run_dir := entry.get("run_dir")) else None
    if not folder or entry.get("head_sha") != head or entry.get("status") not in REVIEWED:
        return None
    # The ledger can outlive the run folders it names.
    if not folder.is_dir():
        return None
    return folder if all((folder / name).exists() for name in need) else None


def adopted_from(entry: Entry) -> list[str]:
    """Returns the earlier recipes an adopted review was made under, the first one first. An
    adoption recorded before the list names its one recipe as a string."""
    found = (entry.get("adopted") or {}).get("from") or []
    return [found] if isinstance(found, str) else list(found)


def earlier_recipe(entry: Entry) -> bool:
    """Returns whether the review was adopted from an earlier recipe by a change that may add
    findings, so its silence says nothing under the current one."""
    adopted = entry.get("adopted")
    return bool(adopted) and not adopted.get("keeps_acks", False)


def empty() -> State:
    """Returns the state of a home that has reviewed nothing yet."""
    return {"reviewed": {}}


def clear_failure(entry: Entry) -> None:
    """Forgets the failure count and backoff of `entry`, as a finished review or a post does."""
    for key in ("failures", "host_failures", "retry_after", "error"):
        entry.pop(key, None)
    for key in ("chunk_failures", "chunk_retry_after", "chunk_error"):
        entry.pop(key, None)


class Ledger:
    """The record of every pull request's latest head: whether it was reviewed and under which
    recipe, its failures and backoff, and the reviews posted. Each change is one `mutate` of the
    `state` document, so concurrent writers cannot lose an update."""

    def __init__(self, store: Store):
        self.document = store.document("state")
        self.listings = store.document("open-prs")

    def _read(self) -> State:
        data = self.document.read(empty())
        _check(data)
        return data

    def entry(self, key: str) -> Entry:
        """Returns the record of pull request `key`, empty when it has none. Changing the returned
        record does not change the ledger."""
        return self._read().get("reviewed", {}).get(key, {})

    def keys(self) -> list[str]:
        """Returns the key of every pull request this ledger has an entry for."""
        return list(self._read().get("reviewed", {}))

    def reviewed(self, snapshot: Snapshot, recipe: str, *, mode: Mode = Mode.LIVE) -> bool:
        """Returns whether this head was reviewed under `recipe`, whatever the base. A parent
        branch pushed under a stacked pull request is not a push to it. A dry run's pending result
        counts for later dry runs, never for a live one, which must still review and post it."""
        return done(self.entry(snapshot.key), snapshot.head, recipe, mode)

    def finish(
        self,
        snapshot: Snapshot,
        recipe: str,
        run_dir: Path,
        status: Status,
        *,
        mode: Mode,
        coverage: Mapping[str, Any] | None = None,
    ) -> None:
        """Records a finished review of `snapshot` and clears its failures. A dry run never replaces
        a live result still waiting to be posted. `coverage`, when given, is merged into the
        coverage record of the same head."""
        with self.document.mutate(empty()) as data:
            _check(data)
            e = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            if (
                mode is Mode.DRY
                and e.get("status") == Status.PENDING.value
                and not e.get("dry_run")
            ):
                # A dry run never replaces a live result still waiting to be posted.
                return
            clear_failure(e)
            # The comments a review posted are counted until a later review of the pull request.
            e.pop("posted", None)
            e.pop("adopted", None)
            e.update(
                snapshot=snapshot.as_dict(),
                head_sha=snapshot.head,
                recipe=recipe,
                run_dir=str(run_dir),
                status=status.value,
                reviewed_at=clock.now(),
                dry_run=mode is Mode.DRY,
            )
            if coverage is not None:
                _cover(e, snapshot.head, coverage)

    def cover(self, snapshot: Snapshot, fields: Mapping[str, Any]) -> None:
        """Merges `fields` into the coverage record of this head. A record of another head is
        replaced, and its files carry over as the earlier progress."""
        with self.document.mutate(empty()) as data:
            _check(data)
            _cover(
                data.setdefault("reviewed", {}).setdefault(snapshot.key, {}), snapshot.head, fields
            )

    def saw(self, snapshot: Snapshot, identities: Mapping[str, Any]) -> None:
        """Records who made the commits the reviews of this pull request read."""
        with self.document.mutate(empty()) as data:
            _check(data)
            entry = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            entry["identities"] = dict(identities)

    def again(self, snapshot: Snapshot, identities: Mapping[str, Any]) -> bool:
        """Records `identities` as who made the commits the reviews read, and sets the review of
        this head aside so the next tick reviews it again. Returns False, changing nothing, unless
        the ledger holds a finished review of this head."""
        with self.document.mutate(empty()) as data:
            _check(data)
            entry = data.get("reviewed", {}).get(snapshot.key, {})
            if _head(entry) != snapshot.head or entry.get("status") not in REVIEWED:
                return False
            entry.update(identities=dict(identities), status=Status.OUTDATED.value)
            return True

    def failed(
        self,
        snapshot: Snapshot,
        error: str,
        *,
        recipe: str = "",
        run_dir: Path | None = None,
        host: bool = False,
        final: bool = False,
    ) -> float:
        """Records a failure of `snapshot` and returns the Unix time it may be retried at.

        The delay doubles from 15 minutes with each failure of the same head, up to a day, so a
        failing snapshot cannot monopolize the oldest-first queue. A `host` failure (memory, time)
        doubles its own delay up to two hours and leaves the count toward `MAX_FAILURES` as it is,
        so the head is reviewed once the host has room again; after `HOST_MAX_FAILURES` of them
        the head waits for a push as well. A `final` failure, one every try would meet, makes it
        wait at once."""
        with self.document.mutate(empty()) as data:
            _check(data)
            e = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            same = failing(e, snapshot.head)
            failures = e.get("failures", 0) if same else 0
            waits = e.get("host_failures", 0) if same else 0
            if host:
                waits += 1
                delay = min(BASE_DELAY * 2 ** (waits - 1), HOST_MAX_DELAY)
            else:
                failures = MAX_FAILURES if final else failures + 1
                delay = min(BASE_DELAY * 2 ** (failures - 1), MAX_DELAY)
            retry = time.time() + delay
            e.pop("posted", None)
            e.pop("adopted", None)
            e.update(
                snapshot=snapshot.as_dict(),
                head_sha=snapshot.head,
                recipe=recipe,
                status=Status.FAILED.value,
                failures=failures,
                host_failures=waits,
                error=str(error)[:500],
                reviewed_at=clock.now(),
                retry_after=retry,
            )
            if run_dir is not None:
                e["run_dir"] = str(run_dir)
            return retry

    def chunk_failed(self, snapshot: Snapshot, error: str) -> float:
        """Records that a run for more of a reviewed head's changes failed, and returns the Unix
        time the next may start at. The review of the head stands as it was: its result, its run
        and what it posted are kept. The delay doubles from 15 minutes up to a day."""
        with self.document.mutate(empty()) as data:
            _check(data)
            e = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            failures = e.get("chunk_failures", 0) + 1
            retry = time.time() + min(BASE_DELAY * 2 ** (failures - 1), MAX_DELAY)
            e.update(chunk_failures=failures, chunk_retry_after=retry, chunk_error=str(error)[:500])
            return retry

    def unknown(self, snapshot: Snapshot) -> float:
        """Holds back the pending result of this head after a post GitHub may or may not have
        taken (a timeout or a server error), and returns the Unix time it may be tried again at.

        The delay doubles from 15 minutes up to two hours, as for a host failure, and never counts
        toward `MAX_FAILURES`. The result stays pending, and its next try first looks for the post.
        """
        with self.document.mutate(empty()) as data:
            _check(data)
            e = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            if not waiting(e, snapshot.head):
                return time.time()
            waits = e.get("host_failures", 0) + 1
            retry = time.time() + min(BASE_DELAY * 2 ** (waits - 1), HOST_MAX_DELAY)
            e.update(host_failures=waits, retry_after=retry)
            return retry

    def deferred(self, snapshot: Snapshot) -> bool:
        """Returns whether this head must wait: a failure until its retry time, or for a push once
        it failed `MAX_FAILURES` times or the host `HOST_MAX_FAILURES` times, and a pending result
        held back by an unknown delivery until its retry time."""
        return held_back(self.entry(snapshot.key), snapshot.head, time.time())

    def exhausted(self) -> list[str]:
        """Returns the pull requests whose head failed too often, as `given_up` says, and waits
        for a push."""
        return [k for k, e in self._read().get("reviewed", {}).items() if given_up(e)]

    def priority(self, snapshot: Snapshot) -> int:
        """Returns the queue rank of `snapshot`, lowest first: 0 when a live result waits to be
        posted, whatever recipe made it, 1 for a head not yet reviewed live, 2 when only the base
        or recipe changed."""
        e = self.entry(snapshot.key)
        if waiting(e, snapshot.head) and e.get("snapshot") == snapshot.as_dict():
            return 0
        seen = (e.get("snapshot") or {}).get("head") or e.get("head_sha")
        # A dry run does not count as reviewed content for the live queue.
        return 1 if seen != snapshot.head or e.get("dry_run") else 2

    def rereview(self, snapshot: Snapshot, recipe: str, *, mode: Mode = Mode.LIVE) -> bool:
        """Returns whether reviewing this head again would only be for a new recipe. A dry review
        does not count for a live run, and a pending result never does: it is posted under the
        recipe that made it, not reviewed again."""
        return recipe_only(self.entry(snapshot.key), snapshot.head, recipe, mode)

    def publications(self) -> list[Post]:
        """Returns every recorded post, including those of earlier heads."""
        return self._read().get("publications", [])

    def listed(self, repos: Iterable[str], keys: Iterable[str]) -> None:
        """Records that a full listing of `repos` found `keys` open, stamped with the time now."""
        now = clock.now()
        with self.listings.mutate({}) as listing:
            listing.setdefault("at", {}).update(dict.fromkeys(repos, now))
            listing.setdefault("open", {}).update(dict.fromkeys(keys, now))

    def prune(self, days: int) -> set[str] | None:
        """Forgets the entries and publications of pull requests no listing found open for `days`.
        A pull request never listed counts from its last review or post. Age is measured to the last
        full listing of its repository, so a repository no longer listed, or never, forgets nothing.
        Returns the pull requests still known, or None when nothing may be forgotten."""
        listing: Listing = self.listings.read({})
        if not days or not (times := listing.get("at")):
            return None
        span = dt.timedelta(days=days)
        limits = {
            repo: (dt.datetime.fromisoformat(at) - span).isoformat(timespec="seconds")
            for repo, at in times.items()
        }
        opened = listing.get("open", {})

        def stale(key: str, at: str) -> bool:
            return "" < at < limits.get(key.rsplit("#", 1)[0], "")

        def gone(data: State) -> set[str]:
            return {key for key, at in _last_open(data, opened).items() if stale(key, at)}

        data = self._read()
        if gone(data):
            with self.document.mutate(empty()) as data:
                _check(data)
                forgotten = gone(data)
                reviewed = data.get("reviewed", {})
                data["reviewed"] = {k: e for k, e in reviewed.items() if k not in forgotten}
                posts = data.get("publications", [])
                data["publications"] = [p for p in posts if p["key"] not in forgotten]
        recent = {key for key, at in opened.items() if not stale(key, at)}
        if len(recent) < len(opened):
            with self.listings.mutate({}) as listing:
                listing["open"] = {
                    k: at for k, at in listing.get("open", {}).items() if not stale(k, at)
                }
        return {
            *data.get("reviewed", {}),
            *(p["key"] for p in data.get("publications", [])),
        } | recent

    def published(
        self,
        snapshot: Snapshot,
        review_id: int,
        marker: str,
        comments: Sequence[Mapping[str, Any]],
        *,
        status: Status = Status.PUBLISHED,
        note: Mapping[str, Any] | None = None,
    ) -> None:
        """Records a posted review and sets the entry's `status`. `Status.PENDING` keeps the
        entry open while some findings still wait to be posted. Raises `errors.Error` when the
        entry has no finished review at this snapshot."""
        if status not in (Status.PUBLISHED, Status.PENDING):
            raise ValueError(f"a publication leaves a snapshot published or pending, not {status}")
        with self.document.mutate(empty()) as data:
            _check(data)
            e = data.setdefault("reviewed", {}).setdefault(snapshot.key, {})
            run_dir = e.get("run_dir")
            if e.get("snapshot") != snapshot.as_dict() or not run_dir:
                raise errors.Error(f"{snapshot.key} has no finished review at this head")
            posts = _said(data, snapshot, review_id, marker, comments, run_dir)
            clear_failure(e)
            e.update(
                snapshot=snapshot.as_dict(),
                head_sha=snapshot.head,
                status=status.value,
                reviewed_at=clock.now(),
                posted=sum(len(p["comments"]) for p in posts if p["run_dir"] == run_dir),
                review_id=review_id,
                dry_run=False,
            )
            if note is not None:
                _cover(e, snapshot.head, {"note": dict(note)})

    def landed(
        self,
        snapshot: Snapshot,
        review_id: int,
        marker: str,
        comments: Sequence[Mapping[str, Any]],
        run_dir: Path,
        *,
        at: str | None = None,
    ) -> None:
        """Records a post found after its pull request moved on. The post counts as said when it
        was sent, while the entry stays with the pull request's current head."""
        with self.document.mutate(empty()) as data:
            _check(data)
            _said(data, snapshot, review_id, marker, comments, str(run_dir), at)


def _last_open(data: State, opened: Mapping[str, str]) -> dict[str, str]:
    """Returns the time each recorded pull request was last known open, or an empty string when
    it never was."""
    last: dict[str, str] = {}
    for key, e in data.get("reviewed", {}).items():
        last[key] = max(opened.get(key, ""), e.get("reviewed_at", ""))
    for p in data.get("publications", []):
        key = p["key"]
        last[key] = max(last.get(key, opened.get(key, "")), p.get("at", ""))
    return last


def failing(entry: Entry, head: str) -> bool:
    """Returns whether `entry` records a failure of `head`, whatever the base or recipe. A moved
    base says nothing about a head that does not fit or does not work, and a recipe change alone
    reviews no head again."""
    return entry.get("status") == Status.FAILED.value and _head(entry) == head


def waiting(entry: Entry, head: str) -> bool:
    """Returns whether `entry` holds a live result of `head` that waits to be posted."""
    return (
        entry.get("status") == Status.PENDING.value
        and not entry.get("dry_run")
        and _head(entry) == head
    )


def given_up(entry: Entry) -> bool:
    """Returns whether `entry` records a head that failed `MAX_FAILURES` times, or failed the host
    `HOST_MAX_FAILURES` times."""
    return entry.get("status") == Status.FAILED.value and (
        entry.get("failures", 0) >= MAX_FAILURES
        or entry.get("host_failures", 0) >= HOST_MAX_FAILURES
    )


def held_back(entry: Entry, head: str, now: float) -> bool:
    """Returns `Ledger.deferred` for an entry, at the Unix time `now`."""
    # A reviewed head whose run for more of its changes failed waits before the next such run.
    if _head(entry) == head and entry.get("status") in DONE:
        return entry.get("chunk_retry_after", 0) > now
    later = entry.get("retry_after", 0) > now
    if waiting(entry, head):
        return later
    return failing(entry, head) and (given_up(entry) or later)


def done(entry: Entry, head: str, recipe: str, mode: Mode = Mode.LIVE) -> bool:
    """Returns `Ledger.reviewed` for an entry."""
    finished = entry.get("status") in DONE or (
        mode is Mode.DRY and entry.get("status") == Status.PENDING.value and entry.get("dry_run")
    )
    return bool(_head(entry) == head and entry.get("recipe") == recipe and finished)


def recipe_only(entry: Entry, head: str, recipe: str, mode: Mode = Mode.LIVE) -> bool:
    """Returns `Ledger.rereview` for an entry."""
    return (
        _head(entry) == head
        and entry.get("status") in DONE
        and (mode is Mode.DRY or not entry.get("dry_run"))
        and entry.get("recipe") != recipe
    )


def _head(entry: Entry) -> str | None:
    return (entry.get("snapshot") or {}).get("head")


def _said(
    data: State,
    snapshot: Snapshot,
    review_id: int,
    marker: str,
    comments: Sequence[Mapping[str, Any]],
    run_dir: str,
    at: str | None = None,
) -> list[Post]:
    posts = data.setdefault("publications", [])
    if not any(p["marker"] == marker for p in posts):
        posts.append(
            {
                "marker": marker,
                "review_id": review_id,
                "key": snapshot.key,
                "snapshot": snapshot.as_dict(),
                "run_dir": run_dir,
                "at": at or clock.now(),
                "comments": list(comments),
            }
        )
    return posts


def _cover(entry: Entry, head: str, fields: Mapping[str, Any]) -> None:
    """Merges `fields` into the coverage record of the same head. A record of another head is
    replaced, keeping its files and their version as the earlier progress a push carries over."""
    record = entry.get("coverage")
    if not isinstance(record, dict):
        record = {"head": head}
    elif record.get("head") != head:
        earlier = record.get("files", record.get("earlier"))
        kept = {"earlier": earlier, "version": record.get("version")}
        record = {"head": head} | {k: v for k, v in kept.items() if v is not None}
    entry["coverage"] = {**record, **fields}


def _check(data: Any) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("reviewed", {}), dict):
        raise errors.Error("invalid review state; refusing to replace it")


def opened_for_fix(store: Store, repo: str, number: int) -> bool:
    """Returns whether a live fix opened pull request `number` of `repo`, as the fixes record
    holds it."""
    done = (entry.get("live") or {} for entry in store.document(FIXES).read({}).values())
    return any(d.get("repo") == repo and (d.get("pr") or {}).get("number") == number for d in done)
