"""The hooks oakagent adds to each stage attempt: the cargo build variables, the name its
model is recorded under, and a line in the context-usage log."""

import contextlib
import datetime as dt
import hashlib
import json
import time
from collections.abc import Iterator, Mapping

from oakagent import signature
from oakagent.basis import clock, errors, events, store, text
from oakagent.basis.stage import AttemptRecord, Hooks
from oakagent.config import Config
from oakagent.runners.cargo import Cargo

# The token counts a provider bills for, under the names each attempt's line in the context-usage
# log records them.
BILLED = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)


# The context-usage log, and the part upkeep rotates it into past `upkeep.LOG_BYTES`.
USAGE = "eval/context-usage"
ROTATED = "eval/context-usage.1"


class OverBudget(errors.Error):
    """A stage not started because `limits.max_tokens_per_day` leaves no room for it."""


# The last day's records of the context-usage log, with how far into each part they were read, so
# a reader goes on from there instead of reading the whole log again.
RECENT = "eval/context-usage-recent"
RECENT_HOURS = 24


def usage(held: store.Store, hours: int = RECENT_HOURS) -> list[dict]:
    """Returns the context-usage records of the last `hours`, the rotated part's first, so a
    rotation does not reset the day. Up to a day is read through `RECENT`, which reads only
    what was appended since its last read."""
    if hours > RECENT_HOURS:
        return [
            r for name in (ROTATED, USAGE) for r in held.log(name).records() if _within(r, hours)
        ]
    recent = held.document(RECENT)
    cached = recent.read({})
    # A part is known by its first record, which it keeps when a rotation renames it. Its inode
    # would not do: the file system gives the one a rotation frees to the next log.
    if any("first" not in part for part in cached.get("parts", [])):
        cached = {}
    read = {part["first"]: part["offset"] for part in cached.get("parts", [])}
    records = [r for r in cached.get("records", []) if _within(r, RECENT_HOURS)]
    parts = []
    for name in (ROTATED, USAGE):
        path = held.root / f"{name}.jsonl"
        try:
            with path.open("rb") as handle:
                first = hashlib.sha256(handle.readline()).hexdigest()
                handle.seek(read.get(first, 0))
                data = handle.read()
                offset = handle.tell()
        except FileNotFoundError:
            continue
        # A line still being written waits for the next read.
        whole = data[: data.rfind(b"\n") + 1]
        records += [r for r in _parsed(whole) if _within(r, RECENT_HOURS)]
        parts.append({"first": first, "offset": offset - len(data) + len(whole)})
    with contextlib.suppress(OSError, errors.Busy), recent.mutate({}) as kept:
        kept.clear()
        kept.update(parts=parts, records=records)
    return [r for r in records if _within(r, hours)]


def _parsed(data: bytes) -> Iterator[dict]:
    for line in text.git_lines(data):
        with contextlib.suppress(ValueError):
            if isinstance(record := json.loads(line), dict):
                yield record


def _within(record: Mapping[str, object], hours: int) -> bool:
    at = record.get("at")
    try:
        return isinstance(at, str) and dt.datetime.fromisoformat(at).timestamp() >= (
            time.time() - hours * 3600
        )
    except ValueError:
        return False


def tokens(record: Mapping[str, object]) -> int:
    """Returns the tokens one attempt's record says were billed: the sum of the split in `BILLED`,
    or `total_tokens` for a provider that reports only that, as Codex does."""
    split = sum(v for k in BILLED if isinstance(v := record.get(k), int))
    return split or (total if isinstance(total := record.get("total_tokens"), int) else 0)


def billed(held: store.Store, hours: int = 24) -> int:
    """Returns the tokens billed across all stage attempts in the last `hours`."""
    return sum(tokens(record) for record in usage(held, hours))


def review_cost(held: store.Store, hours: int = 24) -> int:
    """Returns the tokens a review run billed on average in the last `hours`, 0 with none."""
    runs: dict[str, int] = {}
    for record in usage(held, hours):
        if record.get("source") == "review" and isinstance(run := record.get("run"), str):
            runs[run] = runs.get(run, 0) + tokens(record)
    return sum(runs.values()) // len(runs) if runs else 0


def within(spent: int, cost: int, settings: Config) -> bool:
    """Returns whether new model work may start under `limits.max_tokens_per_day` after `spent`
    tokens in the last day, keeping as headroom what the reviews that may run at once take at
    `cost` each, so those already started can finish within it. No budget affords everything."""
    budget = settings.limits.max_tokens_per_day
    return not budget or spent + max(1, settings.tick.review_concurrency) * cost < budget


def affordable(held: store.Store, settings: Config) -> bool:
    """Returns whether new model work may start now, as `within` decides from the usage
    records."""
    return within(billed(held), review_cost(held), settings)


def reviewing(place: tuple[str, ...] | None) -> bool:
    """Returns whether an attempt at `place` belongs to a review run, which the tick admitted
    under the budget when it picked the review."""
    parts = place or ()
    return parts[:1] == ("runs",) and parts[1:2] != ("fix",)


def source(place: tuple[str, ...] | None) -> str:
    """Returns where an attempt ran, read from its path under the home: `review` for a run, the
    state subfolder that staged it, or `outside`."""
    parts = place or ()
    if parts[:1] == ("runs",):
        return "review"
    return parts[1] if parts[:1] == ("state",) and len(parts) > 1 else "outside"


def hooks(settings: Config, held: store.Store) -> Hooks:
    """Returns the hooks for every stage attempt under `settings`. Each attempt appends a line to
    the `eval/context-usage` log of `held`, and each of its wishes a line to `eval/wishes`. A
    stage, or a checker's turn, outside a review run does not start once the budget is not
    `affordable`."""

    def start(stage: str, place: tuple[str, ...] | None) -> None:
        if not reviewing(place) and not affordable(held, settings):
            events.emit(held.root, "budget-hit", stage=stage)
            raise OverBudget(f"limits.max_tokens_per_day reached; {stage} not started")

    def attempt(record: AttemptRecord) -> None:
        place = record.place or ()
        held.log(USAGE).append(
            {
                "at": clock.now(),
                "stage": "commit" if record.stage == "review-commit" else record.stage,
                "model": signature.names(settings).get(record.model) or record.model,
                "source": source(record.place),
                "run": place[2] if reviewing(place) and len(place) > 2 else None,
                "repo": record.repo,
                "attempt": record.attempt,
                "outcome": record.outcome,
                "error": record.error,
                "last_step_reason": record.last_step_reason,
                "seconds": round(time.time() - record.started),
                **record.usage,
            }
        )
        for wish in record.wishes:
            held.log("eval/wishes").append(
                {"at": clock.now(), "stage": record.stage, "repo": record.repo, **wish}
            )

    return Hooks(
        environment=Cargo(settings.runners.cargo_jobs).env,
        name=signature.names(settings).get,
        attempt=attempt,
        start=start,
    )
