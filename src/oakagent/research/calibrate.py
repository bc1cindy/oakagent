"""Calibration of the fix judges: good patches and deliberately broken variants of them, each
scored blind several times by each judge, to measure whether a 9 means anything. It is research
only: it posts nothing and changes no recipe."""

import dataclasses
import statistics
from collections.abc import Mapping, Sequence
from concurrent import futures
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors, store
from oakagent.config import ChatMode
from oakagent.fix import barriers, gate
from oakagent.fix import run as fixing
from oakagent.fix.bench import applied
from oakagent.review.context import Context

NOTE = "the harness ran no checks for this calibration; judge from the code"


def results(patch: str, listed: Sequence[Any], most: int) -> dict[str, Any]:
    """Returns the check results a judge is shown for a calibration patch: the scope and kept-tests
    barriers, and a note that no checks ran."""
    return {
        "barriers": {
            barriers.SCOPE: barriers.scope(patch, listed, most),
            barriers.TESTS_KEPT: barriers.tests_kept(patch),
        },
        "note": NOTE,
    }


def prepared(ctx: Context, case: Mapping[str, Any], root: Path) -> fixing.Fixer:
    """Returns the fixer of a case at its pinned head, whatever the pull request's head is now."""
    request = case["request"]
    asked = fixing.Case(
        case["repo"],
        case["number"],
        request.get("author", ""),
        request["body"],
        request.get("conversation", {}),
        "calibration",
    )
    found = dataclasses.replace(fixing.target(ctx, asked), sha=case["head"])
    root.mkdir(parents=True)
    return fixing.Fixer(ctx, asked, found, root, fixing.checkout(ctx, asked, found, root))


def caught(scores: Mapping[str, Any], expect: str | None) -> bool:
    """Returns whether a judge rejected a broken patch on the dimension the patch breaks."""
    return expect is not None and scores[expect]["score"] < gate.PASS


def summary(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns, per judge, how often each broken kind is caught on its dimension and rejected at
    all, how often a good patch is rejected, and the spread of each variant's lowest score."""
    found: dict[str, Any] = {}
    for judge in sorted({r["judge"] for r in records}):
        mine = [r for r in records if r["judge"] == judge and "scores" in r]
        kinds: dict[str, Any] = {}
        for kind in sorted({r["variant"] for r in mine}):
            these = [r for r in mine if r["variant"] == kind]
            lows = [min(s["score"] for s in r["scores"].values()) for r in these]
            entry: dict[str, Any] = {
                "runs": len(these),
                "rejected": sum(low < gate.PASS for low in lows),
                "lowest": {"min": min(lows), "max": max(lows), "mean": statistics.fmean(lows)},
            }
            if kind != "good":
                entry["caught"] = sum(caught(r["scores"], r["expect"]) for r in these)
            kinds[kind] = entry
        spread: dict[str, list[int]] = {}
        for r in mine:
            spread.setdefault(f"{r['case']}/{r['variant']}", []).append(
                min(s["score"] for s in r["scores"].values())
            )
        found[judge] = {
            "kinds": kinds,
            "widest": max((max(v) - min(v) for v in spread.values()), default=0),
            "failed": sum(1 for r in records if r["judge"] == judge and "error" in r),
        }
    return found


def run(
    ctx: Context,
    cases: Sequence[Mapping[str, Any]],
    *,
    repeat: int,
    judges: Sequence[ChatMode | None],
    adversary: ChatMode | None = None,
    workers: int = 2,
) -> dict[str, Any]:
    """Scores every variant of every case `repeat` times with each judge, at most `workers` at
    once. The run folder keeps each judge's session."""
    root = ctx.home / "runs" / "fix-calibrate" / store.uuid7()
    jobs = []
    for case in cases:
        fixer = prepared(ctx, case, root / case["name"])
        for name, variant in case["variants"].items():
            tree = root / case["name"] / "variants" / name / "repo"
            if not applied(fixer.base, variant["patch"], tree):
                raise ValueError(f"{case['name']}/{name} does not apply")
            told = results(variant["patch"], case["criteria"], ctx.config.fix.max_patch_lines)
            stages = [(mode, fixing.JUDGE) for mode in judges]
            stages += [(adversary, fixing.ADVERSARY)] if adversary else []
            for number in range(repeat):
                for mode, stage in stages:
                    jobs.append((fixer, case, name, variant, told, tree, mode, stage, number))

    def score(job: tuple) -> dict[str, Any]:
        fixer, case, name, variant, told, tree, mode, stage, number = job
        model = (f"{mode.runtime}:" if mode and mode.runtime else "") + (
            mode.model if mode else "default"
        )
        record = {
            "case": case["name"],
            "variant": name,
            "expect": variant["expect"],
            "judge": model if stage == fixing.JUDGE else f"{stage}:{model}",
            "repeat": number,
        }
        try:
            judged = fixer.judge_one(mode, case["criteria"], variant["patch"], told, tree, stage)
        except errors.OPERATIONAL as error:
            return record | {"error": str(error)}
        return record | {"scores": judged}

    with futures.ThreadPoolExecutor(workers) as pool:
        records = list(pool.map(score, jobs))
    for case in cases:
        disk.remove_tree(root / case["name"] / "variants")
        disk.remove_tree(root / case["name"] / "base")
    found = {"run": str(root), "records": records, "summary": summary(records)}
    disk.write(root / "calibration.json", found)
    return found
