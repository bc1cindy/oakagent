"""The rules by which the tick passes over a queued pull request, read from records alone, so the
`reviews` listing can say why one waits."""

import datetime as dt
from collections.abc import Mapping
from typing import Any

DAY = 86400
# A pull request pushed to again and again is reviewed after this many settle periods anyway.
SETTLE_MOST = 4
# The record of the heads whose review found a lock held, and how long each waits after it.
BUSY = "busy-heads"
BUSY_SECONDS = 300


def settled(
    first: dt.datetime | None, held: dt.datetime | None, minutes: int, now: dt.datetime
) -> bool:
    """Returns whether a head first seen at `first` has stood `minutes`, or its pull request, held
    back since `held`, has waited `SETTLE_MOST` periods."""
    return not minutes or any(
        since is not None and (now - since).total_seconds() >= span * minutes * 60
        for since, span in ((first, 1), (held, SETTLE_MOST))
    )


def places(record: Mapping[str, Any], now: float) -> dict[str, float]:
    """Returns the heads, as `key@head`, holding a recipe place at the Unix time `now`, each with
    when it took it: a place lasts a day from then."""
    taken = record.get("taken") or {}
    return {head: at for head, at in taken.items() if now - at < DAY}


def placed(head: str, heads: Mapping[str, float], most: int, now: float) -> bool:
    """Returns whether `head` holds, or may take, one of the `most` recipe places a day. Places
    open one at a time, a day over `most` after the last one taken, so the reviews a recipe change
    owes spread over the day."""
    if head in heads:
        return True
    return len(heads) < most and (not heads or now - max(heads.values()) >= DAY / most)


def busy_until(record: Mapping[str, Any], key: str, head: str | None) -> float:
    """Returns the Unix time until which the head `head` of `key` waits after its review found a
    lock held, 0 when it does not."""
    entry = record.get(key) or {}
    return entry.get("until", 0) if head and entry.get("head") == head else 0
