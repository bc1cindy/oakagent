"""Observations, human interpretations and technical truth kept as separate records."""

import re
from collections import Counter
from collections.abc import Collection, Mapping
from typing import Any

from oakagent import findings
from oakagent.basis import clock, disk, errors, stats, text
from oakagent.basis.store import Store
from oakagent.feedback.labels import LABELS, Discussion, Label, Outcome, SettledBy, Standing

OUTCOMES = frozenset(Outcome)
COMMENT_KEY = re.compile(r"^([^#]+)#\d+:[cr]\d+$")
ANNOTATIONS = "eval/annotations"
REPORT = "eval/acceptance-report"
DECIDING = (Outcome.ACK, Outcome.RESOLVED, Outcome.PUSHBACK)
ACCEPTED = (Outcome.ACK, Outcome.RESOLVED)
MEANING = (
    "Acceptance is not technical correctness. Missing feedback is not rejection. Human, GitHub "
    "and reader outcomes are counted apart; Decided adds them, a current human reading standing "
    "in place of the others for the same comment. A reader outcome is a model's reading of a "
    "line changed by the merge, standing on a quote from the final head or from a reply. Settled "
    "counts what became of a comment once its pull request merged: agreed with, against objected "
    "to, merged unchanged or read; changed lines not read yet wait for a reading."
)
INSTRUCTIONS = (
    "Read each source. Set outcome (ack, pushback, resolved, ignored, no-signal, "
    "stale-unanswered), category, actor, rationale and human_reviewed:true; untouched entries "
    "are skipped."
)
COLUMNS = (
    "| Repository | Category | Comments | Human decided | Human acceptance | GitHub decided "
    "| GitHub acceptance | Reader decided | Reader acceptance | Decided | Acceptance "
    "| Needs review | Settled at merge | Settled acceptance | To read |"
)


def empty() -> dict[str, Any]:
    """Returns an empty labels or annotations document at the current schema version."""
    return {"version": 1, "entries": {}}


def revision(entry: Discussion) -> str:
    """Returns the digest a human reading is bound to. It covers the comment, replies, later
    commits, resolution and deletion; a change in reaction counts alone leaves it unchanged, and
    so does whether a reply's author is heard, which the configuration decides, not the thread."""
    said = [{k: v for k, v in reply.items() if k != "heard"} for reply in entry.get("replies", [])]
    return text.digest(
        {
            "comment": entry.get("comment"),
            "replies": said,
            "commits_after": entry.get("commits_after", []),
            "thread_resolved": entry.get("thread_resolved", False),
            "deleted": entry.get("deleted", False),
        }
    )


def annotations(store: Store) -> dict[str, dict[str, Any]]:
    """Returns the human labels by comment key."""
    return store.document(ANNOTATIONS).read(empty())["entries"]


def interpretation(
    entry: Discussion, annotation: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Returns the human reading of `entry` with its `Standing`, or `None` when nobody read it. A
    reading is `stale` once the discussion changed after it, and `unverified` when it was never
    bound to a revision."""
    if not annotation:
        return None
    if entry.get("deleted"):
        status = Standing.DELETED
    elif annotation.get("source_revision") is None:
        status = Standing.UNVERIFIED
    elif annotation["source_revision"] != revision(entry):
        status = Standing.STALE
    else:
        status = Standing.CURRENT
    kept = {k: v for k, v in annotation.items() if k != "history"}
    return kept | {"status": status}


def final(entry: Label, annotation: Mapping[str, Any] | None) -> Outcome | None:
    """Returns the final outcome of a comment: a current human reading, else its settled outcome
    once its pull request closed. Returns None while it waits."""
    current = interpretation(entry, annotation) or {}
    if current.get("status") == Standing.CURRENT and current.get("human_reviewed") is True:
        return current["outcome"]
    settled = entry.get("settled") or {}
    return settled["outcome"] if settled.get("final") and not settled.get("needs_reading") else None


def annotate(store: Store, submitted: Any) -> int:
    """Records human labels and returns how many it applied.

    Each label is bound to the source revision its reader saw, and one whose revision no longer
    matches the harvest is refused. An unchanged label keeps its history as it was."""
    if not isinstance(submitted, dict) or not isinstance(submitted.get("entries"), dict):
        raise errors.Error("annotations require an entries object")
    applied = 0
    with (
        store.lock(LABELS, timeout=10),
        store.document(ANNOTATIONS).mutate(empty()) as stored,
    ):
        ledger = store.document(LABELS).read({})
        for key, value in submitted["entries"].items():
            if (
                isinstance(value, dict)
                and value.get("human_reviewed") is not True
                and value.get("outcome") is None
            ):
                continue
            applied += 1
            if key not in ledger or not COMMENT_KEY.fullmatch(key) or ledger[key].get("deleted"):
                raise errors.Error("annotation targets an absent or deleted comment")
            if (
                not isinstance(value, dict)
                or value.get("human_reviewed") is not True
                or not value.get("actor")
                or not value.get("rationale")
                or value.get("outcome") not in OUTCOMES
                or value.get("category") not in findings.CATEGORIES
            ):
                raise errors.Error(
                    "annotation requires human reviewer, rationale, category and outcome"
                )
            if not ledger[key].get("comment") or value.get("source_revision") != revision(
                ledger[key]
            ):
                raise errors.Error("annotation does not match the current harvested source")
            previous = stored["entries"].get(key, {})
            record = {
                k: value[k]
                for k in (
                    "outcome",
                    "category",
                    "actor",
                    "rationale",
                    "human_reviewed",
                    "source_revision",
                )
            }
            if all(previous.get(k) == v for k, v in record.items()):
                continue
            earlier = [{k: v for k, v in previous.items() if k != "history"}] if previous else []
            stored["entries"][key] = record | {
                "origin": "human",
                "reviewed_at": clock.now(),
                "history": previous.get("history", []) + earlier,
            }
    return applied


def annotation_template(store: Store) -> dict[str, Any]:
    """Returns the comments awaiting a current human reading, each with the revision its reader
    will see, which `annotate` then requires."""
    ledger = store.document(LABELS).read({})
    labels = annotations(store)
    entries = {}
    for key, entry in sorted(ledger.items()):
        if not COMMENT_KEY.fullmatch(key) or entry.get("deleted"):
            continue
        current = interpretation(entry, labels.get(key)) or {}
        if current.get("status") == Standing.CURRENT and current.get("human_reviewed") is True:
            continue
        comment = entry.get("comment") or {}
        entries[key] = {
            "url": comment.get("url"),
            "path": entry.get("path"),
            "body": comment.get("body"),
            "replies": [r.get("body") for r in entry.get("replies", [])],
            "observed_outcome": entry.get("observed_outcome"),
            "source_revision": revision(entry),
            "category": entry.get("category"),
            "outcome": None,
            "actor": "",
            "rationale": "",
            "human_reviewed": False,
        }
    return {"instructions": INSTRUCTIONS, "entries": entries}


def _group(repo: str, category: str) -> dict[str, Any]:
    return {
        "repo": repo,
        "category": category,
        "total": 0,
        "deleted": 0,
        "human_outcomes": Counter(),
        "observed_outcomes": Counter(),
        "settled_outcomes": Counter(),
        "github_outcomes": Counter(),
        "reader_outcomes": Counter(),
        "needs_reading": 0,
        "needs_review": 0,
        "provisional": 0,
        "source_keys": [],
        "by_pr": {},
        "settled_by_pr": {},
        "by_week": {},
    }


def _totals(group: dict[str, Any]) -> dict[str, Any]:
    # Each source keeps its own count; they are added only here, for the figure the weights use.
    for source in ("human", "github", "reader"):
        counted = group[f"{source}_outcomes"]
        agreed = counted[Outcome.ACK] + counted[Outcome.RESOLVED]
        total = agreed + counted[Outcome.PUSHBACK]
        group.update(
            {
                f"{source}_positive": agreed,
                f"{source}_decided": total,
                f"{source}_acceptance": agreed / total if total else None,
            }
        )
    positive = group["human_positive"] + group["github_positive"] + group["reader_positive"]
    decided = group["human_decided"] + group["github_decided"] + group["reader_decided"]
    merged = group["settled_outcomes"]
    accepted = merged[Outcome.RESOLVED] + merged[Outcome.ACK]
    settled = accepted + merged[Outcome.PUSHBACK] + merged[Outcome.IGNORED]
    by_pr = [tuple(v) for v in group["by_pr"].values()]
    # Comments on one pull request are not independent: intervals shrink the sample by how much
    # the pull requests disagree.
    group.update(
        settled=settled,
        settled_accepted=accepted,
        settled_acceptance=accepted / settled if settled else None,
        settled_interval=stats.clustered([tuple(v) for v in group["settled_by_pr"].values()]),
        positive=positive,
        decided=decided,
        acceptance=positive / decided if decided else None,
        acceptance_interval=stats.clustered(by_pr),
        prs=len(by_pr),
        weeks={week: _week(tallied) for week, tallied in sorted(group.pop("by_week").items())},
        settled_prs=len(group["settled_by_pr"]),
        largest_pr_share=max(n for _, n in by_pr) / decided if decided else None,
    )
    return group


def _week(by_pr: dict[str, list[int]]) -> dict[str, Any]:
    """Returns one week's decided comments, the share agreed with and its interval. The comments on
    one pull request count as one cluster, since they are not independent."""
    units = [(k, n) for k, n in by_pr.values()]
    positive, decided = sum(k for k, _ in units), sum(n for _, n in units)
    return {
        "positive": positive,
        "decided": decided,
        "acceptance": positive / decided if decided else None,
        "interval": stats.clustered(units),
        "prs": len(units),
    }


def week(moment: Any) -> str | None:
    """Returns the ISO week of an ISO 8601 moment, as `2026-W47`, or None for anything else."""
    try:
        year, number, _ = clock.parse(str(moment)).isocalendar()
    except ValueError:
        return None
    return f"{year}-W{number:02d}"


def _table(groups: list[dict[str, Any]]) -> str:
    lines = [
        "# Acceptance by repository and category",
        "",
        MEANING,
        "",
        COLUMNS,
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for g in groups:
        cells = [
            g["repo"],
            g["category"],
            g["total"],
            g["human_decided"],
            stats.percent(g["human_acceptance"]),
            g["github_decided"],
            stats.percent(g["github_acceptance"]),
            g["reader_decided"],
            stats.percent(g["reader_acceptance"]),
            g["decided"],
            stats.percent(g["acceptance"]),
            g["needs_review"],
            g["settled"],
            stats.percent(g["settled_acceptance"]),
            g["needs_reading"],
        ]
        lines.append("| " + " | ".join(map(str, cells)) + " |")
    return "\n".join(lines) + "\n"


def acceptance_report(
    store: Store, *, persist: bool = True, exclude: Collection[str] = ()
) -> dict[str, Any]:
    """Returns the acceptance by repository and category, each source of outcomes counted apart.

    Pull requests in `exclude` tuned the contracts, so they are a development set, not evidence."""
    ledger = store.document(LABELS).read({})
    labels = annotations(store)
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    rows = []
    excluded = 0
    for key, entry in sorted(ledger.items()):
        match = COMMENT_KEY.fullmatch(key)
        if not match:
            continue
        pr = key.rsplit(":", 1)[0]
        if pr in exclude:
            excluded += 1
            continue
        repo = match.group(1)
        label = interpretation(entry, labels.get(key))
        category = (label or {}).get("category") or entry.get("category") or "uncategorized"
        origin = (label or {}).get("origin", "observed")
        state = (label or {}).get("status", "observed")
        trusted = bool(label and state == Standing.CURRENT and label.get("human_reviewed") is True)
        observed = entry.get("observed_outcome", entry.get("outcome", Outcome.NO_SIGNAL))
        outcome = label["outcome"] if label else observed
        settled = entry.get("settled") or {}
        posted = week((entry.get("comment") or {}).get("created_at"))
        rows.append(
            {
                "key": key,
                "repo": repo,
                "category": category,
                "outcome": outcome,
                "origin": origin,
                "status": state,
                "human_verified": trusted,
                "source_revision": revision(entry),
                "deleted": bool(entry.get("deleted")),
                "outcome_source": settled.get("outcome_source"),
                "week": posted,
            }
        )
        group = groups.setdefault((repo, category), _group(repo, category))
        group["total"] += 1
        if entry.get("deleted"):
            group["deleted"] += 1
            continue
        if settled.get("merged"):
            # The outcome by the merge counts, whoever else also labelled the comment.
            group["settled_outcomes"][settled["outcome"]] += 1
            group["needs_reading"] += bool(settled.get("needs_reading"))
            if settled["outcome"] in (*DECIDING, Outcome.IGNORED):
                stats.tally(group["settled_by_pr"], pr, settled["outcome"] in ACCEPTED)
        if trusted:
            group["human_outcomes"][outcome] += 1
            if outcome in DECIDING:
                group["source_keys"].append(key)
                stats.tally(group["by_pr"], pr, outcome in ACCEPTED)
                if posted:
                    stats.tally(group["by_week"].setdefault(posted, {}), pr, outcome in ACCEPTED)
        elif settled.get("outcome") in DECIDING and settled.get("final"):
            # Without a current human reading, the outcome GitHub shows or the reader read decides,
            # once the pull request is closed and the outcome can no longer change.
            # Either reader is a model: only an outcome GitHub's own signals gave counts as
            # GitHub's.
            read = settled.get("outcome_source") in (SettledBy.READER, SettledBy.REPLIES)
            source = "reader" if read else "github"
            group[f"{source}_outcomes"][settled["outcome"]] += 1
            group["source_keys"].append(key)
            stats.tally(group["by_pr"], pr, settled["outcome"] in ACCEPTED)
            if posted:
                stats.tally(
                    group["by_week"].setdefault(posted, {}), pr, settled["outcome"] in ACCEPTED
                )
        elif settled.get("outcome") in DECIDING:
            group["provisional"] += 1
        else:
            group["observed_outcomes"][observed] += 1
        group["needs_review"] += state in (Standing.STALE, Standing.UNVERIFIED)
    result = [_totals(group) for group in groups.values()]
    report = {
        "generated": clock.now(),
        "level": stats.LEVEL,
        "groups": result,
        "comments": rows,
        "excluded": excluded,
        "meaning": MEANING,
    }
    if persist:
        disk.write(store.root / f"{REPORT}.json", report)
        (store.root / f"{REPORT}.md").write_text(_table(result))
    return report
