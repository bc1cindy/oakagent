"""The review gate replayed over recorded verdicts, scored against team labels."""

import collections
import datetime as dt
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, stats
from oakagent.findings import Finding
from oakagent.review import corpus, gate, publish, rewrite, verify

LABELS = ("real", "rejected")
# The primary verifier's input when its own copy is gone: the last reconcile stage's output.
READ = ("challenger.json", "curator.json")


def labeled(value: Mapping[str, Any]) -> dict[str, str]:
    """Returns the labels, given bare or as records, leaving out a finding with no label."""
    given = {k: v.get("label") if isinstance(v, Mapping) else v for k, v in value.items()}
    return {k: v for k, v in given.items() if v in LABELS}


def verified(root: Path) -> list[Finding]:
    """Returns the candidates the run's verifier read. When its own copy is gone, the last reconcile
    stage's output stands in, and failing that the candidates with a recorded verdict."""
    for path in (verify.offered(root), *(root / name for name in READ)):
        if path.is_file():
            value = disk.read(path)
            return value if isinstance(value, list) else value["post"]
    ids = {v["id"] for v in disk.read(verify.recorded(root))["verdicts"]}
    return [c for c in disk.read(root / "candidates.json")["post"] if c["id"] in ids]


def team(root: Path, suffix: str) -> gate.Team | None:
    """Returns the team inputs the run's decision recorded; a run without them had no team."""
    held = disk.read(root / f"team{suffix}.json", None)
    return None if held is None else gate.Team(held["corpus"], held["notes"], held["author"])


def gated(
    root: Path, candidates: list[Finding], suffix: str = "", weighed: Collection[str] = ()
) -> tuple[list[Finding], list[dict[str, Any]]]:
    """Splits `candidates` into kept and dropped under the recorded primary verdicts, then the
    crosscheck's, at the rewording round `suffix` names."""
    primary = disk.read(verify.recorded(root, suffix), {}).get("verdicts", [])
    kept, dropped = verify.split(candidates, primary, team=team(root, suffix), weighed=weighed)
    second = disk.read(root / f"crosscheck{suffix}.json", {})
    if kept and "verdicts" in second:
        kept, refuted = verify.split(kept, second["verdicts"], gate=gate.Gate.CROSSCHECK)
        dropped += refuted
    return kept, dropped


def replayed(root: Path) -> tuple[list[Finding], list[dict[str, Any]]]:
    """Returns the findings one run posts and drops under the current gate. A misworded finding
    comes back only under its recorded rewordings' verdicts; when the first rewording was
    misworded too, the second round's verdict decides."""
    candidates = verified(root)
    kept, dropped = gated(root, candidates)
    by_id = {c["id"]: c for c in candidates}
    misworded: list[Any] = [
        by_id[x["id"]]
        for x in dropped
        if x.get("wording") and by_id[x["id"]].get("evidence", {}).get("kind") != "history"
    ]
    back: set[str] = set()
    for suffix in rewrite.ROUNDS:
        if not misworded or not verify.recorded(root, suffix).is_file():
            break
        # A rewording states the numbers the verifier measured, not the ones it objected to.
        offered = disk.read(verify.offered(root, suffix), [])
        stated = {c["id"]: {"numeric_claims": c.get("numeric_claims", [])} for c in offered}
        misworded = [{**c, **stated.get(c["id"], {})} for c in misworded]
        reworded, again = gated(root, misworded, suffix, {c["id"] for c in misworded})
        kept += reworded
        back |= {c["id"] for c in reworded}
        misworded = [by_id[x["id"]] for x in again if x.get("wording")]
    return kept, [x for x in dropped if x["id"] not in back]


def _summary(
    pulls: Mapping[Any, Mapping[str, list[Any]]], labels: Mapping[str, str]
) -> dict[str, Any]:
    """Returns the comment volume over every run and the rates over each finding once per pull
    request, counted as kept when any of its runs kept it. `labeled_precision` counts only the
    kept findings with a label, unlike `evaluation.evaluate`'s `precision`, which counts every
    posted one; the rest are `unlabeled`."""

    def real(ids: Collection[str]) -> int:
        return sum(labels.get(i) == "real" for i in ids)

    kept = [set(p["kept"]) for p in pulls.values()]
    seen = [k | {i for i, _ in p["dropped"]} for k, p in zip(kept, pulls.values(), strict=True)]
    return {
        "posted": sum(len(p["kept"]) for p in pulls.values()),
        "dropped_by_cause": dict(
            collections.Counter(c for p in pulls.values() for _, c in p["dropped"])
        ),
        "labeled_precision": stats.rate([(real(k), sum(i in labels for i in k)) for k in kept]),
        "recall_of_real": stats.rate([(real(k), real(s)) for k, s in zip(kept, seen, strict=True)]),
        "unlabeled": sum(i not in labels for k in kept for i in k),
    }


def noted(index: Path) -> set[tuple[str, int]]:
    """Returns the pull requests a team export holds notes on."""
    found = corpus.notes(index)
    if found is None:
        raise errors.Error(f"{index} is not a team export's index")
    return {(n["repo"], n["pr"]) for n in found.values()}


def run(
    runs: Path,
    labels: Mapping[str, Any],
    *,
    cut: str,
    cap: int | None,
    exclude: Collection[tuple[str, int]] = (),
) -> dict[str, Any]:
    """Replays the gate over the recorded runs and scores it against `labels`.

    A pull request whose first run is before the cut (a UTC date) is in the development set, the
    rest in the test set, unless it is excluded. Its cap counts the findings its earlier runs kept,
    in the order a post keeps them."""
    known = labeled(labels)
    boundary = clock.parse(dt.date.fromisoformat(cut).isoformat())
    recorded = sorted(
        (
            (disk.read(m), m.parent)
            for m in runs.glob("*/*/manifest.json")
            if verify.recorded(m.parent).is_file()
        ),
        key=lambda x: clock.parse(x[0]["created_at"]),
    )
    given: collections.Counter[tuple[str, int]] = collections.Counter()
    sides: dict[tuple[str, int], str] = {}
    splits: dict[str, dict[Any, dict[str, list[Any]]]] = {"dev": {}, "test": {}}
    for manifest, root in recorded:
        snapshot = manifest["snapshot"]
        pr = (snapshot["repo"], snapshot["number"])
        kept, dropped = replayed(root)
        publish.order(kept, {}, snapshot["repo"])
        kept, over = publish.capped(kept, given[pr], cap)
        given[pr] += len(kept)
        side = sides.setdefault(
            pr, "dev" if clock.parse(manifest["created_at"]) < boundary else "test"
        )
        if side == "test" and pr in exclude:
            continue
        split = splits[side]
        pull = split.setdefault(pr, {"kept": [], "dropped": []})
        pull["kept"] += [c["id"] for c in kept]
        pull["dropped"] += [(x["id"], x["cause"]) for x in dropped]
        pull["dropped"] += [(c["id"], gate.Cause.OVER_BUDGET.value) for c in over]
    return {"level": stats.LEVEL} | {name: _summary(pulls, known) for name, pulls in splits.items()}
