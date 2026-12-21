"""How each tick ended, kept in `state/last-tick.json`, and the health `oakagent status` reads."""

import contextlib
import datetime as dt
import shutil
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, TypedDict

from oakagent import ledger, stages
from oakagent.basis import clock, errors, events, log, store
from oakagent.config import Config
from oakagent.runtimes import checked, tick

RECORD = "last-tick"
# The shape `status --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
RUNNING = "tick-running"
TALLIES = ("reviewed", "failed", "posted", "cut")
FAILING = 3
# Ticks in a row that ended with reviews owed and none started.
STARVED = 3
# Ticks in a row, of those that finished reviews, where most of them failed.
MOSTLY_FAILED = 3
# Ticks in a row where a check or a review crashed.
CRASHING = 3
# Ticks in a row whose feedback harvest did not finish, or where a check was skipped.
UNHARVESTED = 3
SKIPPING = 3
# The running tick marks itself alive this often; a mark this many beats old means its process is
# gone. A tick ends at most this many intervals before the next one starts.
BEAT_SECONDS = 60
STALE_BEATS = 5
STALE_INTERVALS = 2
GB = 1024**3


class LastTick(TypedDict):
    """The record of the last tick in `state/last-tick.json`. Each streak, such as `starved_ticks`,
    counts the ticks in a row that showed its problem, and `status` reports the problem once the
    streak reaches its threshold."""

    started_at: str
    ended_at: str
    outcome: str
    error: str | None
    counts: dict[str, int] | None
    consecutive_failures: int
    starved_ticks: int
    failing_ticks: int
    crashing_ticks: int
    skipped: list[str]
    unharvested_ticks: int
    skipping_ticks: int


class Health(TypedDict):
    """The health `oakagent status` reports. `status --json` prints it with `schema_version` set to
    `SCHEMA_VERSION`. `healthy` is true exactly when `problems` is empty."""

    healthy: bool
    problems: list[str]
    last_tick: LastTick | None
    tick_lock_held: bool
    running_since: str | None
    heartbeat_at: str | None
    free_gb: float
    min_free_gb: float
    stale_after_secs: int
    exhausted: list[str]
    spent: dict[str, dict[str, float]]
    spent_by_model: dict[str, dict[str, float]]
    spent_hours: int
    wishes: list[dict[str, Any]]


# The counts attempts are summed into, as the context-usage log records them: each provider's
# split, or `total_tokens` from Codex, which reports no split.
TOKENS = (*stages.BILLED, "total_tokens")
# The model name that a line written before models were recorded is counted under.
UNRECORDED = "unrecorded"
SPENT_HOURS = 24


WISHED_DAYS = 7


def wished(held: store.Store, days: int = WISHED_DAYS) -> list[dict[str, Any]]:
    """Returns the needs agents said their workspace lacked in the last `days`, the ten most asked
    first."""
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    counted: dict[tuple[str, str], int] = {}
    for record in held.log("eval/wishes").records():
        at = record.get("at")
        if isinstance(at, str) and clock.parse(at) >= since:
            key = (str(record.get("kind")), str(record.get("need")))
            counted[key] = counted.get(key, 0) + 1
    ranked = sorted(counted.items(), key=lambda item: -item[1])
    return [{"kind": kind, "need": need, "times": n} for (kind, need), n in ranked[:10]]


def spent(held: store.Store, hours: int = SPENT_HOURS) -> dict[str, dict[str, float]]:
    """Returns the amounts each stage's attempts billed in the last `hours`, from the context-usage
    log, most cache reads first."""
    totals = _summed(held, hours, lambda record: str(record.get("stage")), (*TOKENS, "cost_usd"))
    return dict(sorted(totals.items(), key=lambda item: -item[1]["cache_read_tokens"]))


def spent_by_model(held: store.Store, hours: int = SPENT_HOURS) -> dict[str, dict[str, float]]:
    """Returns the tokens each model's attempts spent in the last `hours`, by model name."""
    totals = _summed(held, hours, lambda record: record.get("model") or UNRECORDED, TOKENS)
    return dict(sorted(totals.items()))


def _summed(
    held: store.Store, hours: int, key: Callable[[dict[str, Any]], str], fields: Sequence[str]
) -> dict[str, dict[str, float]]:
    totals: dict[str, dict[str, float]] = {}
    for record in stages.usage(held, hours):
        group = totals.setdefault(key(record), dict.fromkeys(("attempts", *fields), 0))
        group["attempts"] += 1
        for field in fields:
            if isinstance(value := record.get(field), int | float):
                group[field] += value
    return totals


def tracked(home: Path, run: Callable[[], tick.TickReport]) -> tick.TickReport:
    """Runs one tick and records how it ended. A tick that found the lock held never started, so it
    leaves no record."""
    started = clock.now()
    try:
        report = run()
    except errors.Busy:
        raise
    except (KeyboardInterrupt, SystemExit):
        record(home, started, "cancelled")
        raise
    except Exception as error:
        record(home, started, "failed", error=str(error) or type(error).__name__)
        raise
    record(home, started, "ok", report)
    return report


def _mark(held: store.Store, started: str | None) -> None:
    try:
        with held.document(RUNNING).mutate({}) as running:
            running.clear()
            if started:
                running.update(started_at=started, beat_at=clock.now())
    except (OSError, errors.Error) as failed:
        log.info(f"running tick not recorded: {failed}")


def _beat(held: store.Store, stop: threading.Event) -> None:
    while not stop.wait(BEAT_SECONDS):
        try:
            with held.document(RUNNING).mutate({}) as running:
                if running:
                    running["beat_at"] = clock.now()
        except (OSError, errors.Error) as failed:
            log.info(f"tick heartbeat not recorded: {failed}")


@contextlib.contextmanager
def begun(held: store.Store) -> Iterator[None]:
    """Marks the tick that just took the lock as running since now, and alive every
    `BEAT_SECONDS`, until it ends."""
    _mark(held, clock.now())
    events.emit(held.root, "tick-started")
    stop = threading.Event()
    beating = threading.Thread(target=_beat, args=(held, stop), daemon=True)
    beating.start()
    try:
        yield
    finally:
        stop.set()
        beating.join()
        _mark(held, None)


def record(
    home: Path,
    started: str,
    outcome: str,
    report: tick.TickReport | None = None,
    *,
    error: str | None = None,
) -> None:
    """Records how a tick ended, with the streaks `status` checks. A cancelled tick neither ends
    nor extends a run of failures. A tick that finished no review neither ends nor extends a run of
    mostly failed reviews."""
    counts, starved, failing, crashing = None, False, None, False
    skipped, unharvested = [], False
    if report is not None:
        tallied = {name: report.counts.get(name, 0) for name in TALLIES}
        counts = {"queued": report.queued, "attempted": report.attempted, **tallied}
        counts["waiting"] = int(report.waiting)
        counts["crashed"] = report.crashed
        starved = report.waiting and not report.attempted and not any(tallied.values())
        if tallied["failed"] or tallied["reviewed"]:
            failing = tallied["failed"] > tallied["reviewed"]
        crashing = report.crashed > 0
        skipped, unharvested = list(report.skipped), not report.harvested
    try:
        with store.Disk(home / "state").document(RECORD).mutate({}) as last:
            failures = last.get("consecutive_failures", 0)
            failures = 0 if outcome == "ok" else failures + (outcome == "failed")
            hungry = last.get("starved_ticks", 0)
            hungry = (hungry + 1 if starved else 0) if outcome == "ok" else hungry
            losing = last.get("failing_ticks", 0)
            losing = losing if failing is None else (losing + 1 if failing else 0)
            crashes = last.get("crashing_ticks", 0)
            crashes = (crashes + 1 if crashing else 0) if outcome == "ok" else crashes
            behind = last.get("unharvested_ticks", 0)
            behind = (behind + 1 if unharvested else 0) if outcome == "ok" else behind
            skips = last.get("skipping_ticks", 0)
            skips = (skips + 1 if skipped else 0) if outcome == "ok" else skips
            last.clear()
            last.update(
                LastTick(
                    started_at=started,
                    ended_at=clock.now(),
                    outcome=outcome,
                    error=error and error[:300],
                    counts=counts,
                    consecutive_failures=failures,
                    starved_ticks=hungry,
                    failing_ticks=losing,
                    crashing_ticks=crashes,
                    skipped=skipped,
                    unharvested_ticks=behind,
                    skipping_ticks=skips,
                )
            )
    except (OSError, errors.Error) as failed:
        # A full disk is one of the things the record would report; it must not end the tick.
        log.info(f"tick not recorded: {failed}")
    events.emit(home / "state", "tick-ended", outcome=outcome, counts=counts)


def running(held: store.Store) -> dict[str, str] | None:
    """Returns the mark of the tick running now, read without taking its lock, so asking never
    keeps a tick from starting. A mark whose heartbeat stopped `STALE_BEATS` beats ago is a tick
    killed outright, not one running."""
    mark = held.document(RUNNING).read({})
    beat = mark.get("beat_at") or mark.get("started_at")
    if not beat or _age(beat) > STALE_BEATS * BEAT_SECONDS:
        return None
    return mark


def _age(moment: str) -> float:
    return (dt.datetime.now(dt.UTC) - clock.parse(moment)).total_seconds()


def status(home: Path, settings: Config) -> Health:
    """Returns whether the home is healthy, the problems found, and the figures behind them.

    The home is unhealthy when no tick has run, when no tick runs and the last one ended longer ago
    than `stale_after_secs`, two intervals, by which the next one should have started, when the
    running tick's heartbeat stopped, a sign its process is gone, or when the running tick began
    longer ago than the longest healthy tick: its window, a review started at its end, and the grace
    after reviews. It is also unhealthy when the last three ticks in a row failed, left reviews owed
    and started none, failed most of the reviews they finished, crashed, left the feedback harvest
    unfinished or skipped a check on an error, when the records differ from GitHub, and when free
    disk space is under `limits.min_free_gb`. It reads the running tick's mark, never its lock."""
    held = store.Disk(home / "state")
    last: LastTick | None = held.document(RECORD).read(None)
    timing = settings.tick
    longest = timing.run_timeout_secs + timing.review_cap_secs + timing.after_reviews_secs
    stale = STALE_INTERVALS * timing.interval_secs
    free, floor = shutil.disk_usage(home).free / GB, settings.limits.min_free_gb
    mark = held.document(RUNNING).read({})
    alive = running(held)
    since = mark.get("started_at")
    # A mark no newer than the last tick's end is a leftover of a tick killed after it recorded.
    if since and last and clock.parse(since) <= clock.parse(last["ended_at"]):
        since = None
    problems = []
    if since and not alive:
        beat = mark.get("beat_at") or since
        problems.append(f"the running tick's heartbeat stopped {_age(beat) / 60:.0f} minutes ago")
    elif since and _age(since) > longest:
        problems.append(f"the running tick began {_age(since) / 60:.0f} minutes ago")
    elif not since and not last:
        problems.append("no tick has run")
    elif not since and last and _age(last["ended_at"]) > stale:
        problems.append(f"the last tick ended {_age(last['ended_at']) / 60:.0f} minutes ago")
    if last and last["consecutive_failures"] >= FAILING:
        problems.append(f"the last {last['consecutive_failures']} ticks failed")
    if last and (starved := last.get("starved_ticks", 0)) >= STARVED:
        problems.append(f"the last {starved} ticks left reviews owed and started none")
    if last and (failing := last.get("failing_ticks", 0)) >= MOSTLY_FAILED:
        problems.append(f"the last {failing} ticks with reviews failed most of them")
    if last and (crashing := last.get("crashing_ticks", 0)) >= CRASHING:
        problems.append(f"the last {crashing} ticks crashed; the log has the tracebacks")
    if last and (behind := last.get("unharvested_ticks", 0)) >= UNHARVESTED:
        problems.append(f"the last {behind} ticks did not finish the feedback harvest")
    if last and (skips := last.get("skipping_ticks", 0)) >= SKIPPING:
        skipped = ", ".join(last.get("skipped", []))
        problems.append(f"the last {skips} ticks skipped checks on errors (last: {skipped})")
    if (check := checked.latest(home)) and check["differ"]:
        problems.append(f"the records of {check['differ']} comments differ from GitHub")
    if free < floor:
        problems.append(f"{free:.1f} GB free, under limits.min_free_gb")
    return {
        "healthy": not problems,
        "problems": problems,
        "last_tick": last,
        "tick_lock_held": bool(since and alive),
        "running_since": since if alive else None,
        "heartbeat_at": mark.get("beat_at") if since and alive else None,
        "free_gb": round(free, 1),
        "min_free_gb": floor,
        "stale_after_secs": stale,
        "exhausted": ledger.Ledger(held).exhausted(),
        "spent": spent(held),
        "spent_by_model": spent_by_model(held),
        "spent_hours": SPENT_HOURS,
        "wishes": wished(held),
    }


def summary(found: Health) -> str:
    """Formats `found` for a person: the verdict first, then the last tick, the lock, the disk, and
    the tokens and needs of the recent past."""
    verdict = "healthy" if found["healthy"] else "unhealthy: " + "; ".join(found["problems"])
    lines = [verdict]
    if last := found["last_tick"]:
        failure = f" ({last['error']})" if last.get("error") else ""
        lines.append(f"last tick: {last['outcome']}{failure}, ended {last['ended_at']}")
        if counts := last.get("counts"):
            lines.append("reviews: " + ", ".join(f"{counts[k]} {k}" for k in (*TALLIES, "queued")))
        lines.append(f"failed ticks in a row: {last['consecutive_failures']}")
    held = "no"
    if found["tick_lock_held"]:
        held = f"yes, a tick running since {since}" if (since := found["running_since"]) else "yes"
    lines.append(f"tick lock held: {held}")
    lines.append(f"disk: {found['free_gb']} GB free (limit {found['min_free_gb']})")
    if found["exhausted"]:
        lines.append("failed until a push: " + ", ".join(found["exhausted"]))
    if found["spent_by_model"]:
        lines.append(f"tokens by model in the last {SPENT_HOURS} h, as the providers report them:")
        for model, used in found["spent_by_model"].items():
            counts = ", ".join(
                f"{used[k]:.0f} {k.removesuffix('_tokens')}" for k in TOKENS if used[k]
            )
            lines.append(f"  {model}: {used['attempts']:.0f} attempts, {counts or 'no count'}")
    if found["wishes"]:
        lines.append(f"what agents lacked in the last {WISHED_DAYS} days:")
        lines += [
            f"  {w['times']}x {w['kind']}: " + "".join(c for c in w["need"] if c.isprintable())
            for w in found["wishes"]
        ]
    return "\n".join(lines)
