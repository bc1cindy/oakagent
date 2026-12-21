"""The checks an ACK rests on, run on clean reviews made before those checks existed: the guard,
the blind recheck, and the decision on each dropped finding the recheck found real. Such a review
holds its head's ACK until a push brings a new review, and a head nobody pushes to never gets one.
Each check runs on the review's own folder, the guard under the current rules, and a review whose
guard and recheck both ran is marked as one the ACK may rest on, so the next tick decides its ACK
as for a review made today. Identity changes are read against the commits recorded since, which
hold the head's own, so the guard finds none of them."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent import ledger, stages
from oakagent.basis import clock, disk, errors, log
from oakagent.config import Running
from oakagent.review import authorship, context, defer, guard, recheck
from oakagent.review.context import Context
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

# The files a review writes with the findings each stage was offered or gave, in the order the
# stages ran; the blind judge reads the last form of each finding.
OFFERED = ("candidates.json", "curator.json", "challenger.json", "final.json")


def undecided(ctx: Context, root: Path) -> bool:
    """Returns whether the review at `root` has a dropped finding the recheck found real that no
    live `ackloop.run` decided. With `ackloop.run` not live, its ACK waits on the operator."""
    return ctx.config.ackloop.run is Running.LIVE and bool(defer.undecided(root))


def decide(ctx: Context, run: Run, final: Any) -> None:
    """Decides the findings of `run` the recheck found real from the start, and keeps what was
    posted and settled of each one whose outcome stands."""
    before = defer.live(run.root) or {}
    disk.remove_tree(run.root / "stages" / defer.NAME)
    defer.run(ctx, run, final, seen(run.root))
    record = defer.live(run.root) or {"outcomes": []}
    was = {o["id"]: o["outcome"] for o in before.get("outcomes", [])}
    same = {o["id"] for o in record["outcomes"] if was.get(o["id"]) == o["outcome"]}
    for name in ("posts", "sending", "settled"):
        if kept := {i: value for i, value in before.get(name, {}).items() if i in same}:
            disk.write(run.root / defer.RECORD, record := record | {name: kept})


def rechecked(root: Path) -> bool:
    """Returns whether the blind judge of the review at `root` ran: a judge that could not run is
    owed again."""
    record = disk.read(root / recheck.RECORD, None)
    return isinstance(record, dict) and record.get("status") != "unavailable"


def deep(root: Path) -> bool:
    """Returns whether triage gave the review at `root` a deep one. A review triage judged trivial
    owes no recheck."""
    return disk.read(root / "triage.json", {}).get("deep", True)


def folders(entry: Mapping[str, Any], head: str) -> list[Path]:
    """Returns the folders of the runs an ACK of `head` rests on: the last run, and those that
    covered a cut head."""
    record = entry.get("coverage") or {}
    named = [entry.get("run_dir")]
    if record.get("head") == head:
        named += record.get("runs", [])
        named += [file.get("run") for file in record.get("files", {}).values()]
    return [Path(folder) for folder in dict.fromkeys(filter(None, named))]


def owed(entry: Mapping[str, Any], head: str, ctx: Context) -> list[Path]:
    """Returns the folders of the clean review of `head` that lack a check the ACK rests on, the
    decision of a live `ackloop.run` on a dismissed finding included."""
    if entry.get("status") != "clean" or entry.get("head_sha") != head:
        return []
    return [
        root
        for root in folders(entry, head)
        if (root / "diff.patch").is_file()
        and (
            not (root / guard.RECORD).is_file()
            or (deep(root) and not rechecked(root))
            or undecided(ctx, root)
        )
    ]


def seen(root: Path) -> dict[str, Any]:
    """Returns each finding the review's stages were offered, in its last form."""
    found: dict[str, Any] = {}
    for name in OFFERED:
        found.update((f["id"], f) for f in disk.read(root / name, {}).get("post", []))
    return found


def checked(ctx: Context, entry: Mapping[str, Any], root: Path) -> bool:
    """Runs the checks the review at `root` lacks, and returns whether it lacks none now. A judge
    that could not run, or one a deadline cut that left only its folder, is run again from the
    start."""
    ctx = context.over(ctx, root)
    if not (root / guard.RECORD).is_file():
        review = ctx.config.review
        commits = disk.read(root / "commits.json", [])
        found = guard.check(
            (root / "diff.patch").read_text(errors="replace"),
            entry=review.entry_points,
            exclude=review.hidden_code_exclude,
            identity=authorship.changes(entry.get("identities") or {}, commits),
            tree=root / "head",
        )
        guard.record(root, found)
    run = Run(root, Snapshot(**entry["snapshot"]), entry.get("recipe", ""))
    final = disk.read(root / "final.json", {"post": [], "suppressed": []})
    if deep(root) and not rechecked(root):
        for name in (recheck.NAME, recheck.AGAIN):
            disk.remove_tree(root / "stages" / name)
        recheck.run(ctx, run, final, seen(root))
    if undecided(ctx, root):
        decide(ctx, run, final)
    return (not deep(root) or rechecked(root)) and not undecided(ctx, root)


def waiting(root: Path) -> bool:
    """Returns whether the checks of the review at `root` failed and are not due yet."""
    retry = disk.read(root / recheck.TRIES, {}).get("retry_at")
    return retry is not None and clock.parse(retry) > clock.parse(clock.now())


def failed(root: Path, interval: int) -> None:
    """Records one more failed try of the checks of the review at `root`, and when they are tried
    again."""
    failures = disk.read(root / recheck.TRIES, {}).get("failures", 0) + 1
    now = clock.now()
    retry = clock.parse(now) + clock.backoff(failures, interval)
    disk.write(
        root / recheck.TRIES, {"failures": failures, "tried": now, "retry_at": retry.isoformat()}
    )


def backfill(ctx: Context, heads: Mapping[str, str], limit: int) -> list[str]:
    """Runs the missing checks on at most `limit` clean reviews of the heads in `heads`, keyed by
    pull request, and returns the pull requests whose reviews the ACK may now rest on. Reviews
    never tried go first, then those tried longest ago, and one whose checks keep failing waits
    longer each time, up to a day, so it does not keep the others out. Runs nothing once
    `limits.max_tokens_per_day` leaves no room."""
    state = ctx.store.document("state")
    reviewed = state.read(ledger.empty()).get("reviewed", {})
    due = sorted(
        (
            (key, entry, roots)
            for key, entry in reviewed.items()
            if key in heads
            and (roots := owed(entry, heads[key], ctx))
            and not any(map(waiting, roots))
        ),
        key=lambda item: max(disk.read(r / recheck.TRIES, {}).get("tried", "") for r in item[2]),
    )[:limit]
    done = []
    for key, entry, roots in due:
        # A stage in a run's folder counts as the review's own, which the budget lets finish.
        if not stages.affordable(ctx.store, ctx.config):
            log.info("backfill: limits.max_tokens_per_day reached")
            break
        ready = True
        for root in roots:
            try:
                stands = checked(ctx, entry, root)
            except (errors.Expired, *errors.OPERATIONAL) as error:
                log.info(f"backfill: {key} not checked: {error}")
                failed(root, ctx.config.tick.interval_secs)
                if isinstance(error, errors.Expired):
                    raise
                stands = False
            else:
                if stands:
                    (root / recheck.TRIES).unlink(missing_ok=True)
                else:
                    failed(root, ctx.config.tick.interval_secs)
            ready = ready and stands
        if not ready:
            continue
        with state.mutate(ledger.empty()) as data:
            current = data.get("reviewed", {}).get(key)
            if (
                current
                and current.get("run_dir") == entry.get("run_dir")
                and current.get("adopted")
            ):
                current["adopted"]["keeps_acks"] = True
        done.append(key)
        log.info(f"backfill: checks recorded: {key}")
    return done
