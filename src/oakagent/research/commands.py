"""The `oakagent research` commands, grouped by their inputs: `standalone` reads no configuration,
`offline` reads recorded state, and `online` needs a `Context` with GitHub access."""

import argparse
import json
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors, store
from oakagent.config import ChatMode, Config
from oakagent.feedback import acceptance
from oakagent.feedback.labels import LABELS
from oakagent.fix import run as fixing
from oakagent.fix import trigger
from oakagent.research import (
    asof,
    calibrate,
    canary,
    chat_eval,
    drops,
    evaluation,
    judges,
    labeler,
    martian,
    merged,
    noise,
    outcomes,
    replay,
    requests,
)
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline


def show(value: Any) -> None:
    """Prints `value` as indented JSON, keeping non-ASCII text as written."""
    print(json.dumps(value, indent=2, ensure_ascii=False))


def standalone(args: argparse.Namespace) -> bool:
    """Runs the command if it reads no configuration, and returns whether it ran."""
    if args.sub != "eval-replay":
        return False
    exclude = replay.noted(args.exclude_noted) if args.exclude_noted else set()
    labels = disk.read(args.labels)
    show(replay.run(args.runs, labels, cut=args.cut.isoformat(), cap=args.cap, exclude=exclude))
    return True


def offline(home: Path, settings: Config, args: argparse.Namespace) -> bool:
    """Runs the command if it reads recorded state alone, and returns whether it ran."""
    held = store.Disk(home / "state")
    match args.sub:
        case "eval":
            show(evaluation.report(held, settings))
        case "eval-capture":
            print(evaluation.capture(held, args.run))
        case "annotate-template":
            show(acceptance.annotation_template(held))
        case "judge-rates":
            print(judges.write(held, home / "runs"), end="")
        case "annotate":
            print(f"Annotations recorded: {acceptance.annotate(held, disk.read(args.file))}")
            acceptance.acceptance_report(held, exclude=settings.metrics.exclude_prs)
        case "bench-export":
            data, missing = martian.export(home, args.golden, disk.read(args.reviewed), settings)
            disk.write(args.out, data)
            if missing:
                print(*missing, sep="\n")
        case _:
            return False
    return True


def online(home: Path, ctx: Context, args: argparse.Namespace) -> int:
    """Runs a command that needs GitHub access through `ctx`, and returns the exit status."""
    match args.sub:
        case "read-outcomes":
            # The backfill runs beside the tick under the harvest's lock alone, so a long backfill
            # holds no review back.
            since = args.since.isoformat() if args.since else None
            show(outcomes.backfill(Pipeline(ctx), since=since, limit=args.limit))
            acceptance.acceptance_report(ctx.store, exclude=ctx.config.metrics.exclude_prs)
        case "merge-labels":
            labels = ctx.store.document(LABELS).read({})
            found = merged.report(labels, merged.Landing(ctx.github))
            with ctx.store.document("eval/merge-labels").mutate({}) as kept:
                kept.clear()
                kept.update(found)
            show(found["counts"])
        case "label-check":
            labels = ctx.store.document(LABELS).read({})
            show(labeler.run(ctx, labels, args.count, args.seed, args.out)["report"])
        case "read-drops":
            with ctx.store.lock("drops"):
                show(drops.read(ctx, home / "runs", args.per_judge, args.seed))
        case "as-of":
            with ctx.store.lock("tick"):
                show(
                    asof.review(
                        ctx,
                        args.repo,
                        args.number,
                        args.head,
                        args.cutoff,
                        force=args.force,
                        base=args.base,
                    )
                )
        case "aa":
            with ctx.store.lock("tick"):
                chosen = noise.heads(disk.read(args.state), args.count, args.seed)
                drawn = {"count": args.count, "seed": args.seed}
                show(noise.run(ctx, chosen, args.out, drawn=drawn)["summary"])
        case "canary":
            with ctx.store.lock("tick"):
                held = disk.read(args.state)["publications"]
                chosen = canary.defective(disk.read(args.labels), held, args.count, args.seed)
                drawn = {"count": args.count, "seed": args.seed, "inject": args.inject}
                found = canary.run(ctx, chosen, args.inject, args.author, args.out, drawn=drawn)
                show(found["summary"])
        case "chat-eval":
            # The harness only reads answers; it never calls the senders, whatever the mode.
            with ctx.store.lock("tick"):
                found = chat_eval.run(ctx, chat_eval.cases(args.cases))
                disk.write(args.out, found)
                show(found["summary"])
        case "fix-detect":
            found = requests.run(ctx)
            disk.write(args.out, found)
            show(found["counts"])
        case "fix-calibrate":
            chosen = [mode(m) for m in args.judges.split(",") if m]
            found = calibrate.run(
                ctx,
                disk.read(args.cases)["cases"],
                repeat=args.repeat,
                judges=chosen or list(ctx.config.fix.judges) or [None],
                adversary=mode(args.adversary) if args.adversary else ctx.config.fix.adversary,
            )
            disk.write(args.out, found)
            show(found["summary"])
        case "fix-dry":
            # Each fix writes only its own run folder, so several run side by side.
            show(fixing.fix(ctx, fix_case(ctx, args)))
    return 0


def mode(given: str) -> ChatMode:
    """Parses a judge named as `model` or `runtime:model`, such as `codex:gpt-6`."""
    runtime, _, model = given.rpartition(":")
    return ChatMode(model, runtime or None)


def fix_case(ctx: Context, args: argparse.Namespace) -> fixing.Case:
    """Returns the request a dry fix runs on: given in words, or a message the home's state
    recorded."""
    if args.message:
        entry = disk.read(ctx.home / "state" / "conversations.json", {}).get(args.message, {})
        case = trigger.message(
            ctx.store, args.message, args.author or entry.get("author", ""), entry.get("source", "")
        )
        if case is None:
            raise errors.Error(f"no recorded message {args.message}")
        return case
    conversation = disk.read(args.conversation) if args.conversation else {}
    return fixing.Case(args.repo, args.number, args.author, args.request, conversation)
