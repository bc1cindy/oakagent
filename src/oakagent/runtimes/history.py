"""The comments the bot posted on lines, week by week, with the outcome read of each, and the
dates the review recipe changed, for `oakagent history`.

It reads the feedback check's labels and the runs' manifests and publications, and holds no words
of a comment."""

import collections
import contextlib
import datetime as dt
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from oakagent.feedback.harvest import STALE_DAYS
from oakagent.runtimes import checked
from oakagent.runtimes.traced import (
    LABELS,
    RECIPE_SHOWN,
    UNREAD,
    outcome,
    outcomes,
    paired,
    printable,
    record,
    records,
)

# The shape `history --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
# A label's key names a comment on a line as `owner/name#number:c<id>`.
COMMENT = re.compile(r"^(?P<repo>[^#]+)#\d+:c\d+$")
# The area of a file at the top of its repository.
ROOT = "(root)"
# An area is the file's folder cut to this many levels, so a crate or a module stays one area.
LEVELS = 2

__all__ = [
    "ROOT",
    "SCHEMA_VERSION",
    "STALE_DAYS",
    "UNREAD",
    "area",
    "comments",
    "history",
    "summary",
]


def area(path: Any) -> str:
    """Returns the area of the file at `path`: its folder cut to `LEVELS` levels, or `ROOT`."""
    folders = str(path).split("/")[:-1][:LEVELS] if isinstance(path, str) else []
    return "/".join(folders) or ROOT


def week(moment: dt.datetime) -> dt.date:
    """Returns the Monday, in UTC, of the week `moment` falls in."""
    day = moment.astimezone(dt.UTC).date()
    return day - dt.timedelta(days=day.weekday())


def history(home: Path, repo: str | None, now: dt.datetime | None = None) -> dict[str, Any]:
    """Counts, for each week from the first comment to the last, the comments the bot posted on
    lines of `repo` or of every repository and the outcome read of each, `unread` for a comment
    not yet read or not yet labeled; marks a week young when it ended less than `STALE_DAYS`
    before `now`, too recent for a comment left unanswered to have become `stale-unanswered`;
    counts the same outcomes by the area of the file each comment is on, the area with the most
    comments first; names the repositories commented on; and dates each recipe by the first run
    under it."""
    now = now or dt.datetime.now(dt.UTC)
    posted: dict[dt.date, collections.Counter[str]] = {}
    areas: dict[tuple[str, str], collections.Counter[str]] = {}
    repos: set[str] = set()
    for where, moment, read, path in comments(home):
        repos.add(where)
        if repo is not None and where != repo:
            continue
        posted.setdefault(week(moment), collections.Counter())[read] += 1
        areas.setdefault((where, area(path)), collections.Counter())[read] += 1
    weeks: list[dict[str, Any]] = []
    if posted:
        at, last = min(posted), max(posted)
        while at <= last:
            counted = posted.get(at, collections.Counter())
            weeks.append(
                {
                    "week": at.isoformat(),
                    "posted": sum(counted.values()),
                    "outcomes": dict(sorted(counted.items())),
                    "young": at + dt.timedelta(weeks=1, days=STALE_DAYS) > now.date(),
                }
            )
            at += dt.timedelta(weeks=1)
    ranked = sorted(areas.items(), key=lambda item: (-item[1].total(), item[0]))
    return {
        "repo": repo,
        "repos": sorted(repos),
        "weeks": weeks,
        "areas": [
            {"repo": where, "area": name, "outcomes": dict(sorted(counted.items()))}
            for (where, name), counted in ranked
        ],
        "recipes": recipes(home),
        "stale_days": STALE_DAYS,
        "checked": checked.latest(home, now),
    }


def comments(home: Path) -> Iterator[tuple[str, dt.datetime, str, Any]]:
    """Yields the repository, the time, the outcome read and the path of each comment the bot
    posted on a line: each the labels hold, then each a publication holds that no label does yet,
    as `unread` at the publication's time. A publication's comment and its label are paired as
    `traced.paired` does, since a push moves the line a label holds."""
    for key, entry in record(home / LABELS).items():
        if not (matched := COMMENT.match(key)) or not isinstance(entry, dict):
            continue
        comment = entry.get("comment")
        created = comment.get("created_at") if isinstance(comment, dict) else None
        if (moment := moment_of(created)) is None:
            continue
        yield matched["repo"], moment, outcome(entry) or UNREAD, entry.get("path")
    labeled = outcomes(home)
    for path in sorted((home / "runs").glob("*/*/publications/*.json")):
        published = record(path)
        snapshot = published.get("snapshot")
        where = snapshot.get("repo") if isinstance(snapshot, dict) else None
        if not isinstance(where, str) or (moment := moment_of(published.get("at"))) is None:
            continue
        review = str(published.get("review_id"))
        posted = [c for c in records(published, "comments") or [] if isinstance(c.get("line"), int)]
        for file in sorted({str(c.get("path")) for c in posted}):
            lines = sorted({c["line"] for c in posted if str(c.get("path")) == file})
            on = paired(labeled.get((review, file), {}), lines)
            for line in lines:
                if line not in on:
                    yield where, moment, UNREAD, file


def moment_of(text: Any) -> dt.datetime | None:
    """Returns the time `text` spells in ISO 8601, or None."""
    if not isinstance(text, str):
        return None
    try:
        return dt.datetime.fromisoformat(text)
    except ValueError:
        return None


def recipes(home: Path) -> list[dict[str, str]]:
    """Returns each recipe with the start of the first run under it, the earliest first."""
    first: dict[str, tuple[dt.datetime, str]] = {}
    for manifest in (home / "runs").glob("*/*/manifest.json"):
        found = record(manifest)
        recipe, created = found.get("recipe"), found.get("created_at")
        if not isinstance(recipe, str) or not recipe or not isinstance(created, str):
            continue
        with contextlib.suppress(ValueError):
            moment = dt.datetime.fromisoformat(created)
            if recipe not in first or moment < first[recipe][0]:
                first[recipe] = (moment, created)
    dated = sorted(first.items(), key=lambda item: item[1][0])
    return [{"recipe": recipe[:RECIPE_SHOWN], "since": since} for recipe, (_, since) in dated]


def summary(found: dict[str, Any]) -> str:
    """Writes `history` for a person: one line a week."""
    lines = []
    for counted in found["weeks"]:
        outcomes = ", ".join(f"{o} {n}" for o, n in counted["outcomes"].items())
        lines.append(
            f"{counted['week']}: {counted['posted']} posted"
            + (f" ({outcomes})" if outcomes else "")
        )
    return printable([*lines, checked.said(found["checked"])])
