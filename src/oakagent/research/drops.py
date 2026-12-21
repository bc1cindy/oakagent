"""The fate of the findings each judge dropped, once their pull request merged. The outcome reader
reads them as comments never posted, on a seeded sample per judge."""

import random
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, log
from oakagent.feedback import outcomes
from oakagent.research import judges, replay
from oakagent.review import context, verify
from oakagent.review.context import Context

SOURCES = ("candidates.json", "curator.json", "challenger.json")

Drop = tuple[str, str, Path, Mapping[str, Any], Mapping[str, Any]]


def _findings(root: Path) -> dict[str, Mapping[str, Any]]:
    """Returns each finding of a run by id, in the version of the last judge to receive it. A
    later source in `SOURCES`, then the verifier's record, replaces an earlier one."""
    found: dict[str, Mapping[str, Any]] = {}
    for name in SOURCES:
        found |= {c["id"]: c for c in disk.read(root / name, {"post": []})["post"]}
    if verify.recorded(root).is_file():
        found |= {c["id"]: c for c in replay.verified(root)}
    return found


def _placed(finding: Mapping[str, Any]) -> bool:
    line = finding.get("line")
    return (
        finding.get("scope") != "pr"
        and outcomes.readable(finding.get("path"))
        and isinstance(line, int)
        and line > 0
    )


def dropped(runs: Path) -> Iterator[Drop]:
    """Yields every finding a judge dropped in a finished run: its key, the judge, the run, its
    snapshot and the finding. A finding already said, or posted by another run of the pull
    request, is not a drop, since a reading of it would credit the comment that said it."""
    done = judges.finished(runs)
    before = judges.elsewhere(done)
    for root, snapshot in done:
        findings = _findings(root)
        for name, (received, kept) in judges.judged(root, before[root]).items():
            if name not in judges.DROPPING:
                continue
            for id in sorted(received - kept):
                if judges.place(findings[id]) in before[root]:
                    continue
                key = f"{snapshot['repo']}#{snapshot['number']}:{root.name}:{id}"
                yield key, name, root, snapshot, findings[id]


def _distinct(drops: Iterable[Drop]) -> Iterator[Drop]:
    """Yields each drop once, so a re-review that drops the same finding at the same place adds
    none."""
    seen: set[tuple[Any, ...]] = set()
    for drop in drops:
        _, _, _, snapshot, finding = drop
        place = (snapshot["repo"], snapshot["number"], *map(finding.get, ("path", "line", "title")))
        if place not in seen:
            seen.add(place)
            yield drop


def read(ctx: Context, runs: Path, per_judge: int = 30, seed: int = 0) -> dict[str, Any]:
    """Reads whether the author later changed the line of a dropped finding as it asked, for at
    most `per_judge` findings each judge dropped in a merged pull request, chosen at random under
    `seed`. Readings already made are kept, and a failed one is made again. It only reads from
    GitHub."""
    if per_judge < 1:
        raise errors.Error("--per-judge must be at least one")
    every = list(dropped(runs))
    document = ctx.store.document(judges.DROPS)
    earlier = document.read({})
    readings = dict(earlier.get("readings", {}))
    # A merged pull request stays merged at its head: it is not asked again.
    pulls: dict[str, Mapping[str, Any]] = dict(earlier.get("pulls", {}))
    for _, _, _, snapshot, finding in every:
        pr = f"{snapshot['repo']}#{snapshot['number']}"
        if _placed(finding) and pr not in pulls:
            pulls[pr] = _pull(ctx, snapshot["repo"], snapshot["number"])
    summary: dict[str, Any] = {}
    sample: dict[str, list[str]] = {}
    eligible: dict[str, int] = {}
    for name in judges.DROPPING:
        mine = list(_distinct(d for d in every if d[1] == name))
        merged = [
            d
            for d in mine
            if _placed(d[4]) and pulls[f"{d[3]['repo']}#{d[3]['number']}"].get("merged_at")
        ]
        choice = random.Random(f"{seed}:{name}")
        chosen = sorted(choice.sample(merged, min(per_judge, len(merged))), key=lambda d: d[0])
        made = 0
        for key, _, root, snapshot, finding in chosen:
            if key in readings and judges.confirmed(readings[key]) != "failed":
                continue
            pr = pulls[f"{snapshot['repo']}#{snapshot['number']}"]
            readings[key] = {
                "judge": name,
                "run": root.name,
                "finding": finding["id"],
                "path": finding["path"],
                "line": finding["line"],
                "title": finding.get("title"),
                "then": snapshot["head"],
                "final": pr["head"]["sha"],
                "seed": seed,
                "at": clock.now(),
            } | _reading(ctx, key, snapshot, finding, pr)
            made += 1
        sample[name] = [d[0] for d in chosen]
        eligible[name] = len(merged)
        summary[name] = {
            "dropped": len(mine),
            "merged": len(merged),
            "sampled": len(chosen),
            "read": made,
        }
    with document.mutate({}) as saved:
        saved.clear()
        saved.update(
            seed=seed,
            per_judge=per_judge,
            eligible=eligible,
            sample=sample,
            readings=readings,
            pulls={k: v for k, v in pulls.items() if v.get("merged_at")},
        )
    return summary


def _pull(ctx: Context, repo: str, number: int) -> Mapping[str, Any]:
    """Returns whether and at which head a pull request merged, and its visibility. A pull request
    that cannot be read counts as unmerged."""
    try:
        pr = ctx.github.get(f"/repos/{repo}/pulls/{number}")
    except errors.Fatal:
        raise
    except errors.OPERATIONAL as error:
        log.info(f"pull request not read: {repo}#{number}: {error}")
        return {}
    return {
        "merged_at": pr.get("merged_at"),
        "head": {"sha": pr["head"]["sha"]},
        "base": {"repo": {"private": ((pr.get("base") or {}).get("repo") or {}).get("private")}},
    }


def _reading(
    ctx: Context,
    key: str,
    snapshot: Mapping[str, Any],
    finding: Mapping[str, Any],
    pr: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        return outcomes.read_dropped(
            ctx,
            snapshot["repo"],
            finding,
            snapshot["head"],
            pr["head"]["sha"],
            context.visibility(pr),
        )
    except errors.Fatal:
        raise
    except errors.OPERATIONAL as error:
        log.info(f"drop not read: {key}: {error}")
        return {"verdict": "failed", "error": str(error)[:500]}
    except Exception as error:
        # A bug in one finding's reading must not stop the others'.
        log.crashed(f"drop reading crashed: {key}", error)
        return {"verdict": "failed", "error": f"{type(error).__name__}: {error}"[:500]}
