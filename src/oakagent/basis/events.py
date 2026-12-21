"""An append-only feed of the agent's current work in `state/events.jsonl`, which `oakagent events`
pages through for a dashboard.

An event holds `seq`, `at`, `kind` and identifiers only (a stage, a model, a repository, a number,
an outcome). Like the audit log it holds no prompt, comment, code or error text, so nothing of a
private repository but its name reaches it.

`seq` grows by one per event, under a lock the tick and a fix run share, and is the cursor: a
reader asks for the events after the last `seq` it saw. Once the file passes `ROTATE_BYTES` it
becomes `events.jsonl.1`, replacing the one before, and a new file goes on from the next `seq`, so
the feed keeps between one and two files' worth of the latest events. A cursor that fell behind
the oldest event kept, or ahead of the newest after the files were removed, is reported `lost`.
"""

import json
import os
from pathlib import Path
from typing import Any, TypedDict

from oakagent.basis import clock, disk, errors, log

FILE = "events.jsonl"
ROTATE_BYTES = 4 * 2**20
SCHEMA_VERSION = 1
TAIL = 65536
# `KINDS` maps each kind to the fields its events may hold besides `seq`, `at` and `kind`. An event
# with any other field is not written, so text cannot slip in under a new name.
STAGE = ("stage", "model", "repo", "attempt", "run")
KINDS: dict[str, frozenset[str]] = {
    "stage-started": frozenset(STAGE),
    "stage-ended": frozenset((*STAGE, "outcome", "secs", "queued_secs", "phases")),
    "slot-waiting": frozenset(STAGE),
    "budget-hit": frozenset(("stage", "repo", "number")),
    "disk-floor": frozenset(("free_gb",)),
    "review-started": frozenset(("repo", "number", "head")),
    "review-ended": frozenset(("repo", "number", "outcome", "secs")),
    "lock-held": frozenset(("repo", "number")),
    "memory-shed": frozenset(("free_pct", "width")),
    "fix-round": frozenset(("repo", "number", "request", "run", "round", "lowest", "passed")),
    "tick-started": frozenset(),
    "tick-ended": frozenset(("outcome", "counts")),
    "github-write": frozenset(("method", "path", "outcome", "record")),
}


class Page(TypedDict):
    """The result of `page`. `lost` is true when events after the cursor were rotated away, or
    the cursor is ahead of the feed, as after the feed was reset."""

    events: list[dict[str, Any]]
    next: int
    lost: bool


def emit(state: Path, kind: str, **fields: Any) -> None:
    """Appends one event. An event `KINDS` does not allow, or a feed that cannot be written, is
    logged instead, and the work goes on."""
    if kind not in KINDS or not fields.keys() <= KINDS[kind]:
        log.info(f"event {kind} not recorded: not allowed with {sorted(fields)}")
        return
    try:
        append(state / FILE, kind, fields)
    except (OSError, ValueError, errors.Busy) as failed:
        log.info(f"event {kind} not recorded: {failed}")


def append(path: Path, kind: str, fields: dict[str, Any]) -> dict[str, Any]:
    """Appends one event under the feed's lock and returns it. The feed rotates into `older` past
    `ROTATE_BYTES`, keeping one older file, so `seq` continues across the rotation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with disk.lock(path.with_name(path.name + ".lock"), timeout=10):
        if path.is_file() and path.stat().st_size >= ROTATE_BYTES:
            os.replace(path, older(path))
        event = {"seq": latest(path) + 1, "at": clock.now(), "kind": kind} | fields
        end = _tail(path)
        # A line a crash cut short is ended first, so it does not swallow this one.
        line = ("\n" if end and not end.endswith(b"\n") else "") + json.dumps(event) + "\n"
        with path.open("ab") as handle:
            handle.write(line.encode())
    return event


def older(path: Path) -> Path:
    """Returns the name the feed rotates into; a second rotation overwrites it."""
    return path.with_name(path.name + ".1")


def latest(path: Path) -> int:
    """Returns the `seq` of the newest event, 0 when there is none."""
    for place in (path, older(path)):
        for line in reversed(_tail(place).splitlines()):
            if (event := _event(line)) is not None:
                return event["seq"]
    return 0


def page(state: Path, since: int | None, limit: int) -> Page:
    """Returns the events after `since`, oldest first, at most `limit` of them. With no `since`, it
    returns the newest `limit`. `next` is the cursor to ask with next time."""
    feed = kept(state)
    newest = feed[-1]["seq"] if feed else 0
    if since is None:
        return Page(events=feed[-limit:], next=newest, lost=False)
    lost = since > newest or bool(feed and feed[0]["seq"] > since + 1)
    after = 0 if since > newest else since
    found = [event for event in feed if event["seq"] > after][:limit]
    return Page(events=found, next=found[-1]["seq"] if found else after, lost=lost)


def kept(state: Path) -> list[dict[str, Any]]:
    """Returns every complete event the feed keeps, oldest first: the rotated file's, then the
    current one's."""
    path = state / FILE
    return [*_records(older(path)), *_records(path)]


def summary(found: Page) -> str:
    """Renders a `page` for a person: a line per event, then the cursor to go on from."""
    lines = []
    for event in found["events"]:
        named = " ".join(f"{k}={v}" for k, v in event.items() if k not in ("seq", "at", "kind"))
        lines.append(f"{event['seq']} {event['at']} {event['kind']} {named}".rstrip())
    if found["lost"]:
        lines.append("some events after the cursor were rotated away")
    return "\n".join([*lines, f"next: {found['next']}"])


def _tail(path: Path) -> bytes:
    if not path.is_file():
        return b""
    with path.open("rb") as handle:
        end = handle.seek(0, 2)
        handle.seek(max(0, end - TAIL))
        return handle.read()


def _event(line: bytes | str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) and isinstance(event.get("seq"), int) else None


def _records(path: Path) -> list[dict[str, Any]]:
    """Returns the complete events of `path`. A line cut short, by a crash or a write still going
    on, is left out."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return []
    return [event for line in lines if (event := _event(line)) is not None]
