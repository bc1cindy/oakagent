"""Every emitted claim counted against human goldens, including claims without a label."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors, stats, store, text
from oakagent.config import Config

LABEL_INSTRUCTIONS = (
    "Add independently adjudicated post/suppress claims, including missed bugs; pin each to "
    "snapshot. Record labeler, rationale, and human_reviewed:true only after human adjudication."
)


def matches(golden: Mapping[str, Any], finding: Mapping[str, Any]) -> bool:
    """Returns whether `finding` is the claim `golden` labels: by `claim_id` when the golden has
    one, else by path and normalized text."""
    if golden.get("claim_id"):
        return golden["claim_id"] == finding.get("id")
    return golden.get("path") == finding.get("path") and text.norm(
        golden.get("text", "")
    ) == text.norm(finding.get("body", ""))


def adjudicated(golden: Mapping[str, Any]) -> bool:
    """Returns whether a person decided the golden: a `post` or `suppress` label, marked
    `human_reviewed`, with a labeler and a rationale."""
    return (
        golden.get("label") in ("post", "suppress")
        and golden.get("human_reviewed") is True
        and bool(golden.get("labeler"))
        and bool(golden.get("rationale"))
    )


def evaluate(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Scores the emitted findings against the goldens. Precision is `None` while any finding is
    unlabeled, and `precision_bounds` brackets it instead; coverage counts only cases marked
    `exhaustive`, since only those were searched for missed problems."""
    tp = fp = fn = unknown = total = 0
    # Only a case someone searched for missed problems says anything about coverage.
    covered = known = 0
    excluded = []
    # Findings of one pull request are not independent, so the interval counts whole pull
    # requests, however many cases each has.
    per_pr: dict[str, list[int]] = {}
    scored = 0
    for case in cases:
        if not case.get("snapshot") or not case.get("recipe"):
            excluded.append({"case": case.get("id"), "reason": "unversioned inputs"})
            continue
        if any(g.get("snapshot") != case["snapshot"] for g in case["goldens"]):
            excluded.append({"case": case.get("id"), "reason": "golden snapshot mismatch"})
            continue
        seen: set[int] = set()
        before = (tp, total)
        for finding in case["post"]:
            total += 1
            found = [(i, g) for i, g in enumerate(case["goldens"]) if matches(g, finding)]
            if len(found) != 1 or not adjudicated(found[0][1]):
                unknown += 1
                continue
            index, golden = found[0]
            if golden["label"] == "post" and index not in seen:
                tp += 1
                seen.add(index)
            else:
                fp += 1
        snapshot = case["snapshot"]
        held = per_pr.setdefault(f"{snapshot['repo']}#{snapshot['number']}", [0, 0])
        held[0] += tp - before[0]
        held[1] += total - before[1]
        scored += 1
        missed = sum(
            adjudicated(g) and g.get("label") == "post" and i not in seen
            for i, g in enumerate(case["goldens"])
        )
        fn += missed
        if case.get("exhaustive") is True:
            covered += tp - before[0]
            known += tp - before[0] + missed
    return {
        "emitted": total,
        "true_positive": tp,
        "false_positive": fp,
        "unlabeled": unknown,
        "false_negative": fn,
        "precision": tp / total if total and not unknown else None,
        "precision_bounds": [tp / total, (tp + unknown) / total] if total else None,
        "precision_interval": (
            stats.clustered([(k, n) for k, n in per_pr.values()]) if total and not unknown else None
        ),
        "level": stats.LEVEL,
        "cases": scored,
        "pull_requests": len(per_pr),
        "coverage": covered / known if known else None,
        "excluded_cases": excluded,
    }


def capture(held: store.Store, run: Path) -> Path:
    """Freezes a finished run as an evaluation case that waits for human labels, and returns its
    folder."""
    manifest = disk.read(run / "manifest.json")
    final = disk.read(run / "final.json")
    target = held.root / "eval/cases" / f"{manifest['run_id']}.json"
    if target.exists():
        raise errors.Error("evaluation case already exists; preserve its human labels")
    case = {
        "id": manifest["run_id"],
        "snapshot": manifest["snapshot"],
        "recipe": manifest["recipe"],
        "post": final["post"],
        "goldens": [],
        "label_instructions": LABEL_INSTRUCTIONS,
    }
    disk.write(target, case)
    return target


def report(held: store.Store, settings: Config) -> dict[str, Any]:
    """Scores the labeled cases, leaving out the development pull requests and unversioned
    cases, together and under `by_recipe` for each recipe apart, since a score pooled across
    recipes measures no one recipe."""
    excluded = set(settings.metrics.exclude_prs)
    cases = [
        case
        for case in (disk.read(p) for p in sorted((held.root / "eval/cases").glob("*.json")))
        if not case.get("snapshot")
        or f"{case['snapshot']['repo']}#{case['snapshot']['number']}" not in excluded
    ]
    recipes: dict[str, list[Mapping[str, Any]]] = {}
    for case in cases:
        recipes.setdefault(str(case.get("recipe")), []).append(case)
    result = evaluate(cases) | {"by_recipe": {r: evaluate(c) for r, c in sorted(recipes.items())}}
    disk.write(held.root / "eval/report-v3.json", result)
    return result
