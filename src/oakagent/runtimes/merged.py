"""The comments on merged pull requests and what became of each in the code that landed."""

import datetime as dt
import enum
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.feedback import landed
from oakagent.feedback.labels import Outcome
from oakagent.runtimes import traced


class Fate(enum.StrEnum):
    """What became of a comment in the merged code. Every comment has exactly one."""

    FIXED = "fixed"
    # Not fixed, and people said why not.
    DECLINED = "declined"
    PRESENT = "present"
    # The code could not settle it, or the two models disagreed.
    UNSURE = "unsure"
    UNREAD = "unread"


def fate(entry: Mapping[str, Any], reading: Mapping[str, Any] | None) -> Fate:
    """Returns the fate of a comment from its label and its reading in the merged code. The code
    decides before any word, so a comment refused and yet fixed is fixed."""
    verdict = (reading or {}).get("verdict", "failed")
    if verdict == "failed":
        return Fate.UNREAD
    if verdict == "fixed":
        return Fate.FIXED
    if entry.get("outcome") == Outcome.PUSHBACK:
        return Fate.DECLINED
    return Fate.PRESENT if verdict == "present" else Fate.UNSURE


def summed(home: Path, since: dt.datetime, repo: str | None) -> dict[str, Any]:
    """Counts the comments posted on lines since then by whether their pull request merged, and
    those of the merged ones by their fate, each with its link and the line of the merged code that
    shows it."""
    readings = traced.record(home / "state" / f"{landed.RECORD}.json")
    listed: dict[Fate, list[dict[str, Any]]] = {fate: [] for fate in Fate}
    pulls: set[str] = set()
    waiting = 0
    for key, entry in traced.keyed(home, since, repo).items():
        if entry.get("deleted"):
            continue
        if not landed.merged(entry):
            waiting += 1
            continue
        reading = readings.get(key) or {}
        pulls.add(key.rpartition(":c")[0])
        comment = entry["comment"]
        listed[fate(entry, reading)].append(
            {
                "title": traced.titled(comment.get("body")),
                "url": comment.get("url"),
                "evidence": reading.get("evidence"),
                "commit": reading.get("commit"),
            }
        )
    return {
        "pulls": len(pulls),
        "comments": sum(map(len, listed.values())),
        "elsewhere": waiting,
        "fates": [
            {"fate": fate.value, "count": len(found), "comments": found}
            for fate, found in listed.items()
            if found
        ],
    }
