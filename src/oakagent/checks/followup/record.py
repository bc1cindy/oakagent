"""The record of the review points: what each was read as at which head, the notes and what the
bot did about them."""

from typing import Any

from oakagent.basis.store import Store

DOCUMENT = "followups"

VERDICTS = ("implemented", "answered", "acknowledged", "open", "moot")


def ledger(store: Store) -> dict[str, Any]:
    """Returns the recorded verdicts and notes by pull request key. Empty before the first
    analysis."""
    return store.document(DOCUMENT).read({})


def tally(store: Store, key: str) -> str:
    """Returns the sentence an ACK gives on how the review threads it read were settled: how many
    were fixed, how many of those the code was checked against, answered, left for a follow-up
    with a link to each, and moot. Empty when it read none."""
    state = ledger(store).get(key) or {}
    read = set((state.get("checked") or {}).get("read") or [])
    verdicts = {k: v for k, v in (state.get("verdicts") or {}).items() if k in read}
    if not verdicts:
        return ""
    later = [k for k, v in verdicts.items() if v.get("later")]
    fixed = [v for k, v in verdicts.items() if v["verdict"] == "implemented" and k not in later]
    checked = sum(1 for v in fixed if (v.get("recheck") or {}).get("verdict") == "fixed")
    answered = sum(1 for k, v in verdicts.items() if v["verdict"] == "answered" and k not in later)
    moot = sum(1 for v in verdicts.values() if v["verdict"] == "moot")
    links = [
        f"[{n}]({url})"
        for n, k in enumerate(later, 1)
        if (url := ((state.get("followups") or {}).get(k) or {}).get("url"))
    ]
    parts = [
        f"{len(fixed)} fixed" + (f" ({checked} checked in the code)" if checked else "")
        if fixed
        else "",
        f"{answered} answered" if answered else "",
        f"{len(later)} left for a follow-up" + (f" ({', '.join(links)})" if links else "")
        if later
        else "",
        f"{moot} on code that left" if moot else "",
    ]
    return "Review threads: " + ", ".join(filter(None, parts)) + "; none open."


def settle_note(store: Store, key: str) -> None:
    """Retires the note once the ACK followed it, so a later open point starts a new note."""
    with store.document(DOCUMENT).mutate({}) as record:
        if (record.get(key) or {}).get("note"):
            record[key]["settled_note"] = record[key].pop("note")


def summary(store: Store) -> dict[str, int]:
    """Returns the review point counts for the tick's totals: points analysed, a count per
    verdict, and notes posted."""
    record = ledger(store)
    verdicts = [v["verdict"] for pr in record.values() for v in pr["verdicts"].values()]
    return {
        "points_analysed": len(verdicts),
        **{v: verdicts.count(v) for v in VERDICTS},
        "notes_posted": sum(1 for pr in record.values() if (pr.get("note") or {}).get("posted")),
    }
