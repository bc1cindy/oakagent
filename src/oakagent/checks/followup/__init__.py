"""Review points an ACK waits on: each must be implemented at the head or answered."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, identity
from oakagent.basis.store import Store
from oakagent.checks.claims import Point
from oakagent.checks.followup.notes import awaited, noting, publish, stated
from oakagent.checks.followup.record import DOCUMENT, ledger, settle_note, summary, tally
from oakagent.checks.followup.resolving import answer_eyes, closing, resolve, restate
from oakagent.checks.followup.threads import (
    gathered,
    later,
    points,
    requests,
    self_settled,
    waiting,
)
from oakagent.checks.followup.verdicts import (
    EVERY,
    Budget,
    answered,
    judged,
    rechecking,
    unbacked,
)
from oakagent.config import Config, Mode
from oakagent.review import context
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

__all__ = [
    "EVERY",
    "Budget",
    "check",
    "ledger",
    "repeated",
    "requests",
    "settle_note",
    "summary",
    "tally",
    "unread",
    "unsettled",
]


def check(
    pipeline: Pipeline,
    run: Run,
    snapshot: Snapshot,
    pr: dict[str, Any],
    *,
    budget: Budget,
    note: bool = True,
) -> list[str]:
    """Returns the ids of the review points still open at this head. Points someone worked on
    since are listed in one note on the pull request, edited at each new head instead of posted
    again, unless `note` is False, as when the threads are read outside the ACK."""
    ctx = pipeline.ctx
    items, author = gathered(pipeline, run, snapshot, pr)
    read = [i["id"] for i in items]
    if not items:
        # Threads resolved since leave nothing for the ACK to name.
        with ctx.store.document(DOCUMENT).mutate({}) as record:
            state = record.setdefault(snapshot.key, {"verdicts": {}})
            state.pop("awaiting", None)
            state.pop("described", None)
            state["checked"] = {"head": snapshot.head, "open": [], "read": read, "at": clock.now()}
        return []
    live = ctx.mode is Mode.LIVE
    # A note an earlier tick left sending is settled before any other is written.
    if live and ((ledger(ctx.store).get(snapshot.key) or {}).get("note") or {}).get("sending"):
        publish(pipeline, snapshot)
    git = context.clone(ctx, snapshot.repo)
    left = budget.analyses
    with ctx.store.document(DOCUMENT).mutate({}) as record:
        state = record.setdefault(snapshot.key, {"verdicts": {}})
        answered(ctx, snapshot, state, items)
        items, judging = judged(pipeline, run, snapshot, pr, items, state, budget, git)
        if not judging:
            return [i["id"] for i in items]
    # The verdicts are saved before the recheck, so one that fails does not pay for them again.
    with ctx.store.document(DOCUMENT).mutate({}) as record:
        state = record[snapshot.key]
        rechecking(pipeline, run, snapshot, pr, items, state, budget, git, budget.analyses < left)
        still, pending = held(ctx.config, items, state, author, ctx.identity.login)
        followed(state, items, author, ctx.identity.login)
        state["awaiting"] = {
            "head": snapshot.head,
            "lines": [awaited(i, v, author) for i, v in pending],
        }
        state["described"] = {
            "head": snapshot.head,
            "lines": [
                stated(i, state["verdicts"][i["id"]])
                for i in items
                if i.get("kind") == "description"
                and state["verdicts"][i["id"]]["verdict"] in ("open", "acknowledged")
            ],
        }
        sending = note and noting(ctx, snapshot, pr, run, state, still, pending)
        closing(ctx, snapshot, items, state, pending, author)
        state["checked"] = {
            "head": snapshot.head,
            "open": [i["id"] for i in still],
            "read": read,
            "at": clock.now(),
        }
    # The verdicts are kept whatever GitHub does with the note.
    if sending and live:
        publish(pipeline, snapshot)
    if live:
        restate(pipeline, snapshot)
        resolve(pipeline, snapshot)
        answer_eyes(pipeline, snapshot)
    return [i["id"] for i in still]


def held(
    config: Config, items: list[Point], state: dict[str, Any], author: str, bot: str
) -> tuple[list[Point], list[tuple[Point, dict[str, Any]]]]:
    """Returns the open and acknowledged points, and those only the author answered or a fix the
    code does not show settled, which hold the ACK back, and the settled threads that wait for the
    people who left them, which the ACK names instead of waiting. A point agreed to be followed up
    holds nothing back. With `reviewers_resolve`, the reviewer who left a thread judges an answer
    only the author gave or a fix the code does not show, so the ACK names it instead. It names
    every thread that only the author answered too, the bot's own and one already resolved: the
    answer is for the person who left it or a maintainer to take or refuse, which the ACK does
    not wait for. A reply of the author read as a fix the code does not show is such an answer."""

    def named(point: Point) -> bool:
        verdict = state["verdicts"][point["id"]]
        replied = any(reply["author"] == author for reply in point["replies"])
        answered = self_settled(point, verdict, author) or (unbacked(verdict) and replied)
        return waiting(point, author, config) or (config.followup.reviewers_resolve and answered)

    # An acknowledged point still holds the ACK back, but the author already agreed to it.
    def holds(point: Point) -> bool:
        verdict = state["verdicts"][point["id"]]
        if later(point, verdict, author, bot):
            return False
        # The description is the author's to edit; the ACK names what it misses instead of waiting.
        if verdict["verdict"] in ("open", "acknowledged"):
            return point.get("kind") != "description"
        doubted = self_settled(point, verdict, author) or unbacked(verdict)
        return doubted and not named(point)

    still = [i for i in items if holds(i)]
    # The stage reads these threads as settled, but only the person who left a thread resolves
    # it. A thread on code that left the pull request has nothing left to address. The ACK names
    # these threads instead of waiting for someone to resolve them.
    pending = [
        (i, state["verdicts"][i["id"]])
        for i in items
        if i not in still and state["verdicts"][i["id"]]["verdict"] != "moot" and named(i)
    ]
    return still, pending


def answered_at(verdict: Mapping[str, Any], head: str, author: str) -> bool:
    """Returns whether a verdict read at `head` says someone other than the pull request's author
    answered its point there."""
    return (
        (verdict.get("seen") or [None])[0] == head
        and verdict.get("verdict") == "answered"
        and verdict.get("by") not in (None, author)
    )


def unsettled(store: Store, snapshot: Snapshot) -> list[str] | None:
    """Returns the review points the last check of `snapshot`'s head left open, or None when no
    check read every point at that head."""
    checked = (ledger(store).get(snapshot.key) or {}).get("checked") or {}
    return list(checked.get("open", [])) if checked.get("head") == snapshot.head else None


def unread(ctx: Context, snapshot: Snapshot, pr: Mapping[str, Any]) -> bool:
    """Returns whether the pull request has a review point the last check of `snapshot`'s head did
    not read, such as a thread opened or reopened since, or a request for changes."""
    checked = (ledger(ctx.store).get(snapshot.key) or {}).get("checked") or {}
    if "read" not in checked:
        return True
    now = points(ctx.github, ctx.identity, snapshot, str(identity.author(pr)))
    return not {p["id"] for p in now} <= set(checked["read"])


def repeated(
    ctx: Context, roots: Sequence[Path], snapshot: Snapshot, pr: Mapping[str, Any]
) -> list[int]:
    """Returns the bot's earlier comments that a finding of the runs at `roots` said again and
    that nobody other than the pull request's author answered at the head. The finding being
    found again shows the defect is there now, so no resolve, and no fix read at an earlier
    head or claimed at this one, settles it. A comment on a pull request below this one has no
    answer read here, so it holds until the finding is gone."""
    author = str(identity.author(pr))
    dropped = [d for root in roots for d in disk.read(root / "repeats.json", {}).get("dropped", [])]
    verdicts = (ledger(ctx.store).get(snapshot.key) or {}).get("verdicts") or {}
    here = [d["repeats"] for d in dropped if d.get("pull") in (None, snapshot.number)]
    left = [d["repeats"] for d in dropped if d.get("pull") not in (None, snapshot.number)]
    if here:
        inline = ctx.github.pages(f"/repos/{snapshot.repo}/pulls/{snapshot.number}/comments")
        rooted = {c["id"]: c.get("in_reply_to_id") or c["id"] for c in inline}
        left += [
            c
            for c in here
            if not answered_at(
                verdicts.get(f"thread-{rooted.get(c, c)}") or {}, snapshot.head, author
            )
        ]
    return left


def followed(state: dict[str, Any], items: list[Point], author: str, bot: str) -> None:
    """Records each point agreed to be followed up, with where it was said, so it can be found
    once its thread is resolved."""
    for item in items:
        verdict = state["verdicts"][item["id"]]
        if later(item, verdict, author, bot) and item["id"] not in state.get("followups", {}):
            state.setdefault("followups", {})[item["id"]] = {
                "at": clock.now(),
                "comment_id": item.get("comment_id"),
                "path": item.get("path"),
                "author": item["author"],
                "by": verdict.get("by"),
                "reply": verdict.get("reply"),
                "url": item.get("url"),
            }
