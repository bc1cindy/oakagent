"""Every comment the bot posted, newest first, with the finding it carried and its fate. The
finding is read from the ledger's publications, and the fate from the labels the harvest keeps."""

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import disk
from oakagent.feedback.labels import LABELS, DecidedBy

# The shape `comments --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
EXCERPT = 300


def listing(state: Path, limit: int, key: str | None = None) -> dict[str, Any]:
    """Returns the `limit` newest comments and the total count. With `key`, only the comments on
    that pull request count. Deleted comments are left out."""
    labels: dict[str, Any] = disk.read(state / f"{LABELS}.json", {})
    posts = disk.read(state / "state.json", {}).get("publications", [])
    findings: dict[Any, list[Mapping[str, Any]]] = {}
    for post in posts:
        findings.setdefault(post.get("review_id"), []).extend(post.get("comments", []))
    entries = {
        label: entry
        for label, entry in labels.items()
        if (m := re.fullmatch(r"(.+#\d+):[cr]\d+", label))
        and key in (None, m.group(1))
        and not entry.get("deleted")
    }
    states = {
        label.rsplit(":", 1)[0]: pr_state(entry["settled"])
        for label, entry in entries.items()
        if (entry.get("settled") or {}).get("final")
    }
    found = sorted(
        (comment(label, entry, findings, states) for label, entry in entries.items()),
        key=lambda c: c["posted_at"] or "",
        reverse=True,
    )
    return {"total": len(found), "comments": found[:limit]}


def comment(
    label: str,
    entry: Mapping[str, Any],
    findings: Mapping[Any, list[Mapping[str, Any]]],
    states: Mapping[str, str],
) -> dict[str, Any]:
    """Returns one comment's finding and fate. A review body has no settled state of its own, so
    it takes its pull request's state from the settled inline comments on it."""
    pr = label.rsplit(":", 1)[0]
    repo, number = pr.rsplit("#", 1)
    posted = entry.get("comment") or {}
    finding = matched(entry, findings.get(entry.get("review_id"), [])) or {}
    settled = entry.get("settled") or {}
    replies = sorted(entry.get("replies") or [], key=lambda r: r.get("created_at") or "")
    last = replies[-1] if replies else None
    human = entry.get("outcome_src") == DecidedBy.HUMAN or entry.get("annotation")
    title = re.match(r"\*\*(.+?)\*\*\n", posted.get("body") or "")
    return {
        "key": label,
        "repo": repo,
        "number": int(number),
        "review_id": entry.get("review_id"),
        "finding": finding.get("id"),
        "path": entry.get("path"),
        "line": entry.get("line"),
        "title": finding.get("title") or (title and title.group(1)),
        "category": entry.get("category") or finding.get("category"),
        "posted_at": posted.get("created_at"),
        "url": posted.get("url"),
        "outcome": entry.get("outcome") or entry.get("observed_outcome"),
        "decided_by": DecidedBy.HUMAN.value if human else settled.get("outcome_source"),
        "resolved": bool(entry.get("thread_resolved")),
        "reactions": {"up": entry.get("up", 0), "down": entry.get("down", 0)},
        "replies": len(replies),
        "last_reply": last
        and {
            "user": last.get("user"),
            "at": last.get("created_at"),
            "body": (last.get("body") or "")[:EXCERPT],
        },
        "commits_after": len(entry.get("commits_after") or []),
        "pr_state": pr_state(settled) if settled else states.get(pr, "open"),
        "how": settled.get("how"),
    }


def matched(
    entry: Mapping[str, Any], findings: list[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """Returns the finding that a comment posted. The finding at the comment's path and line wins.
    Otherwise it is the finding whose title or body the comment shows, because a later push moves
    lines and a review body holds several findings."""
    body = (entry.get("comment") or {}).get("body") or ""
    line = entry.get("line")
    there = [f for f in findings if f.get("path") == entry.get("path")]
    at = [f for f in there if line is not None and f.get("line") == line]
    shown = [f for f in there if any(s and s in body for s in (f.get("title"), f.get("body")))]
    return next(iter(at + shown), None)


def pr_state(settled: Mapping[str, Any]) -> str:
    """Returns `merged`, `closed` or `open` for where a settled comment's pull request stands."""
    return "merged" if settled.get("merged") else "closed" if settled.get("final") else "open"


def summary(found: dict[str, Any]) -> str:
    """Returns the `comments` listing as text: one line per comment, then the count shown out of
    the total."""
    lines = [
        f"{c['repo']}#{c['number']} {c['path'] or '(review)'}:{c['line'] or ''} "
        f"{c['outcome']} {c['title'] or ''}".rstrip()
        for c in found["comments"]
    ]
    return "\n".join([*lines, f"{len(found['comments'])} of {found['total']} comments"])
