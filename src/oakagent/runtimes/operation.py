"""How the agent's work ran over the last days, summed from the events feed, for
`oakagent operation`: each stage's attempts by outcome with their times and the tokens they billed,
each hour's stage time and waits for a slot, and each day's reviews by outcome.

It reads `state/events.jsonl` and the file it rotated into, so it covers no further back than the
oldest event they keep, which it reports. The tokens come from the context-usage log, which keeps
its own span."""

import collections
import datetime as dt
import math
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from oakagent import stages
from oakagent.basis import events, store
from oakagent.runtimes.traced import printable

# The shape `operation --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
HOUR = dt.timedelta(hours=1)

__all__ = ["SCHEMA_VERSION", "operation", "summary"]


def operation(home: Path, days: int, now: dt.datetime | None = None) -> dict[str, Any]:
    """Sums the events of the last `days` days. A stage's attempt runs for its `secs` up to when it
    ended, after its `queued_secs` waiting for a slot; `ok_secs` are the times of the attempts that
    ended `ok`, since a cut or failed one says how long it took to stop rather than to work."""
    now = now or dt.datetime.now(dt.UTC)
    since = now - dt.timedelta(days=days)
    dated = [
        (at, e) for e in events.kept(home / "state") if (at := moment(e.get("at"))) is not None
    ]
    recent = [(at, e) for at, e in dated if at >= since]
    return {
        "window_days": days,
        "since": since.isoformat(),
        "oldest": min(at for at, _ in dated).isoformat() if dated else None,
        "stages": staged(
            (e for _, e in recent if e.get("kind") == "stage-ended"), billed(home, since)
        ),
        "hours": hourly(recent),
        "days": daily(recent),
    }


def billed(home: Path, since: dt.datetime) -> dict[str, list[int]]:
    """Returns the tokens each stage's attempts billed since `since`, one entry per attempt, from
    both parts of the context-usage log. That log names `review-commit` as `commit`."""
    held = store.Disk(home / "state")
    found: dict[str, list[int]] = collections.defaultdict(list)
    for name in (stages.ROTATED, stages.USAGE):
        for record in held.log(name).records():
            at = moment(record.get("at"))
            if at is not None and at >= since:
                stage = str(record.get("stage"))
                found["review-commit" if stage == "commit" else stage].append(stages.tokens(record))
    return found


def staged(ended: Iterable[dict[str, Any]], tokens: dict[str, list[int]]) -> list[dict[str, Any]]:
    """Returns each stage's attempts, the most tried first, with the `tokens` its attempts
    billed."""
    by: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for e in ended:
        by[str(e.get("stage"))].append(e)
    found = []
    for stage, tried in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        outcomes = collections.Counter(str(e.get("outcome")) for e in tried)
        found.append(
            {
                "stage": stage,
                "attempts": len(tried),
                "outcomes": dict(outcomes.most_common()),
                "ok_secs": spread(e.get("secs") for e in tried if e.get("outcome") == "ok"),
                "queued_secs": spread(e.get("queued_secs") for e in tried),
                "models": dict(collections.Counter(str(e.get("model")) for e in tried)),
                "billed": sum(tokens.get(stage, [])),
                "tokens": spread(tokens.get(stage, [])),
            }
        )
    return found


def spread(values: Iterable[Any]) -> dict[str, int] | None:
    """Returns the median, the 90th percentile and the largest of `values` in whole seconds, each
    a value seen (nearest rank); `None` when there is none."""
    seen = sorted(v for v in values if isinstance(v, int | float) and math.isfinite(v))
    if not seen:
        return None

    def rank(share: float) -> int:
        return round(seen[max(0, math.ceil(share * len(seen)) - 1)])

    return {"p50": rank(0.5), "p90": rank(0.9), "max": round(seen[-1])}


def hourly(recent: list[tuple[dt.datetime, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Returns each hour that had stage time or a wait for a slot: the stage seconds inside it,
    the most stages that ran at once in it and the waits that began in it."""
    spans = []
    for at, e in recent:
        secs = e.get("secs")
        if e.get("kind") == "stage-ended" and isinstance(secs, int | float) and secs > 0:
            spans.append((at - dt.timedelta(seconds=secs), at))
    busy: collections.Counter[dt.datetime] = collections.Counter()
    for start, end in spans:
        hour = start.replace(minute=0, second=0, microsecond=0)
        while hour < end:
            busy[hour] += (min(end, hour + HOUR) - max(start, hour)).total_seconds()
            hour += HOUR
    waiting = collections.Counter(
        at.replace(minute=0, second=0, microsecond=0)
        for at, e in recent
        if e.get("kind") == "slot-waiting"
    )
    return [
        {
            "hour": hour.isoformat(),
            "busy_secs": round(busy[hour]),
            "most": most(spans, hour, hour + HOUR),
            "waiting": waiting[hour],
        }
        for hour in sorted(set(busy) | set(waiting))
    ]


def most(spans: list[tuple[dt.datetime, dt.datetime]], start: dt.datetime, end: dt.datetime) -> int:
    """Returns the most of `spans` that overlap at one moment between `start` and `end`."""
    edges = sorted(
        edge
        for begun, ended in spans
        if begun < end and ended > start
        for edge in ((max(begun, start), 1), (min(ended, end), -1))
    )
    running = top = 0
    for _, step in edges:
        running += step
        top = max(top, running)
    return top


def daily(recent: list[tuple[dt.datetime, dict[str, Any]]]) -> list[dict[str, Any]]:
    """Returns each day's reviews that ended, by outcome."""
    by: dict[dt.date, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for at, e in recent:
        if e.get("kind") == "review-ended":
            by[at.date()][str(e.get("outcome"))] += 1
    return [{"day": day.isoformat(), "outcomes": dict(by[day])} for day in sorted(by)]


def moment(text: Any) -> dt.datetime | None:
    if not isinstance(text, str):
        return None
    try:
        found = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=dt.UTC)


def summary(found: dict[str, Any]) -> str:
    """Writes `operation` for a person: the window, then a line per stage."""
    lines = [
        f"since {found['since']}" + (f", feed from {found['oldest']}" if found["oldest"] else "")
    ]
    for stage in found["stages"]:
        outcomes = ", ".join(f"{k} {v}" for k, v in stage["outcomes"].items())
        line = f"{stage['stage']}: {stage['attempts']} attempts ({outcomes})"
        if ok := stage["ok_secs"]:
            line += f", ok {ok['p50']}s median {ok['p90']}s p90"
        if queued := stage["queued_secs"]:
            line += f", queued {queued['p50']}s median"
        if stage["billed"]:
            line += f", {stage['billed']} tokens"
        lines.append(line)
    return printable(lines)
