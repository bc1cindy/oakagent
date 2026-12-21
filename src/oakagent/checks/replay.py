"""What the ACK loop would decide for the heads whose ACK waits today, posting nothing and changing
no ACK. Each head's latest run folder is copied, the loop's decisions run on the copy as a live
`ackloop.run` would, and the copy is left as the tick that posts their findings would leave it. The
reasons it then gives replace those the recorded wait read from the run; the rest stay.

Without models, only the guard's proofs run, and the records an earlier `dry` loop left in the run
decide the rest. Nothing here writes the state the ticks keep, so it runs beside them."""

import dataclasses
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors
from oakagent.checks import acks
from oakagent.config import Mode, Running
from oakagent.ledger import empty
from oakagent.review import backfill, context, defer, entry, guard, pipeline, salvage
from oakagent.review.context import Context
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

SCHEMA_VERSION = 1
FOLDER = "replay"
# Reasons that pass by themselves: the ACK goes once the head stays quiet or the next tick has room.
PASSING = (acks.UNQUIET, acks.TICK_LIMIT, acks.DAY_LIMIT)
# What a recorded entry review decided, as the reason the hold becomes.
ENTRY_DECIDED = {
    "released": "",
    "held": guard.ENTRY_EFFECT,
    "watched": guard.ENTRY_POLICY,
    "uncontained": guard.ENTRY_UNCONTAINED,
}


def live(ctx: Context) -> Context:
    """Returns `ctx` with the ACK loop live and the run dry."""
    settings = ctx.config
    loop = dataclasses.replace(settings.ackloop, run=Running.LIVE)
    return dataclasses.replace(
        ctx, config=dataclasses.replace(settings, ackloop=loop), mode=Mode.DRY
    )


def copied(root: Path, work: Path) -> Path:
    """Copies the run at `root` into `work`, without the stages' inputs, and returns the copy."""

    def inputs(folder: str, names: list[str]) -> list[str]:
        return ["input"] if Path(folder).parent.name == "stages" else []

    target = work / root.name
    shutil.copytree(root, target, symlinks=True, ignore=inputs)
    return target


def guarded(ctx: Context, run: Run, seen: Mapping[str, Any], *, models: bool) -> None:
    """Settles the guard's rules for the copied run and records the guard there."""
    root = run.root
    ctx = context.over(ctx, root)
    found = guard.load(root)
    if not found.fired():
        return
    patch = (root / "diff.patch").read_text(errors="replace")
    commits = disk.read(root / "commits.json", [])
    settled = pipeline.proven(ctx, run, found, seen, patch, commits)
    if settled.entry_points:
        if models:
            becomes = entry.review(ctx, run, patch, settled)
        else:
            becomes = ENTRY_DECIDED.get(disk.read(root / entry.RECORD, {}).get("decision"))
        if becomes is not None:
            settled = dataclasses.replace(settled, moved={**settled.moved, guard.ENTRY: becomes})
    guard.record(root, settled)


def relabeled(root: Path, name: str) -> dict[str, Any] | None:
    """Returns the record `name` of the copied run marked live, or None without one."""
    record = disk.read(root / name, None)
    return record | {"run": Running.LIVE.value} if isinstance(record, dict) else None


def fresh(root: Path) -> None:
    """Removes from the copied run what the stages the loop runs again left there."""
    for name in (salvage.RECORD, defer.RECORD, entry.RECORD):
        (root / name).unlink(missing_ok=True)
    for folder in [root / entry.NAME, *(root / "stages").glob("*")]:
        if folder.name in (defer.NAME, entry.NAME) or folder.name.endswith(salvage.SUFFIX):
            disk.remove_tree(folder)


def decided(ctx: Context, run: Run, ledgered: Mapping[str, Any], *, models: bool) -> None:
    """Runs the loop's decisions on the copied run, live, and leaves it as the tick would: the
    findings the review adds posted with it, and the noted findings posted."""
    root = run.root
    ctx = context.over(ctx, root)
    if models:
        fresh(root)
    guarded(ctx, run, ledgered.get("identities") or {}, models=models)
    final = disk.read(root / "final.json", {"post": [], "suppressed": []})
    if models:
        final = salvage.run(ctx, run, final, reads=ctx.config.review.reads)
        defer.run(ctx, run, final, backfill.seen(root))
    elif (record := relabeled(root, salvage.RECORD)) is not None:
        disk.write(root / salvage.RECORD, record)
        final["post"] = [*final["post"], *({"id": i} for i in record.get("posted", {}))]
    if (record := relabeled(root, defer.RECORD)) is not None:
        outcomes = record.get("outcomes", [])
        noted = {o["id"]: {"replayed": True} for o in outcomes if o["outcome"] == defer.NOTED}
        disk.write(root / defer.RECORD, record | {"posts": noted | (record.get("posts") or {})})
    disk.write(root / "final.json", final)


def heads(ctx: Context) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """Returns each pull request whose ACK waits, with its wait and its ledger entry, newest
    wait first."""
    waits = ctx.store.document(acks.WAITS).read({})
    reviewed = ctx.store.document("state").read(empty()).get("reviewed", {})
    found = [(k, w, reviewed.get(k) or {}) for k, w in waits.items() if isinstance(w, dict)]
    return sorted(found, key=lambda item: item[1].get("at") or "", reverse=True)


def replayed(
    ctx: Context, key: str, wait: Mapping[str, Any], ledgered: Mapping[str, Any], *, models: bool
) -> dict[str, Any]:
    """Returns the head's recorded reasons, the reasons the loop would leave with who acts next on
    each, and whether its ACK would go out once only reasons that pass by themselves are left."""
    old = list(wait.get("reasons", []))
    shown = {"key": key, "head": wait.get("head"), "old": old}
    root = Path(ledgered.get("run_dir") or "")
    if not ledgered.get("run_dir") or not root.is_dir():
        return shown | {"error": "no run folder"}
    work = ctx.store.workdir(FOLDER)
    try:
        run = Run(copied(root, work), Snapshot(**ledgered["snapshot"]), ledgered.get("recipe", ""))
        decided(live(ctx), run, ledgered, models=models)
        before = acks.doubts(root)
        kept = (r for r in old if r not in before and r not in guard.REASONS)
        proven = guard.load(run.root).holds()
        new = list(dict.fromkeys([*kept, *acks.doubts(run.root), *proven]))
        why = details(run.root)
    except (*errors.OPERATIONAL, KeyError) as error:
        return shown | {"run": str(root), "error": str(error)}
    finally:
        disk.remove_tree(work)
    ack = all(r in PASSING for r in new)
    return shown | {"run": str(root), "new": acks.parties(new), "ack": ack} | why


def details(root: Path) -> dict[str, Any]:
    """Returns what the loop decided on the copy at `root`, enough to judge each decision: each
    entry-point breach with its line and rule, the refused hosts, and each dismissed finding's
    outcome with its ground."""
    entered = disk.read(root / entry.RECORD, {})
    deferred = disk.read(root / defer.RECORD, {})
    return {
        "entry": {
            "decision": entered.get("decision"),
            "breaches": [
                {k: b.get(k) for k in ("kind", "path", "line", "quote", "why")}
                for b in entered.get("breaches", [])
            ],
            "refused": entered.get("refused", []),
        },
        "defer": [
            {k: o.get(k) for k in ("id", "outcome", "ground", "proof")}
            for o in deferred.get("outcomes", [])
        ],
    }


def replay(ctx: Context, limit: int, *, models: bool = True) -> list[dict[str, Any]]:
    """Returns what the loop would decide for at most `limit` heads whose ACK waits."""
    return [replayed(ctx, *found, models=models) for found in heads(ctx)[:limit]]


def text(found: Mapping[str, Any]) -> str:
    """Returns the lines that show one replayed head."""
    head = f"{found['key']} {(found.get('head') or '')[:7]}"
    was = "; ".join(found["old"]) or "nothing"
    if "error" in found:
        return f"{head}: not replayed: {found['error']}\n  was: {was}"
    verdict = "ACK would go out" if found["ack"] else "still waits"
    now = "; ".join(f"{r} ({p})" for r, p in found["new"].items()) or "nothing"
    return f"{head}: {verdict}\n  was: {was}\n  now: {now}"
