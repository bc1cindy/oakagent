"""The central gate, which passes a change that meets the whole request correctly and in keeping
with its repository. Every criterion needs evidence the harness verified itself, every blind judge
scores every dimension at least `PASS`, and no hard barrier fails. A run iterates until the gate
passes or its progress stalls."""

import dataclasses
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from oakagent.basis import diff, errors
from oakagent.fix import barriers
from oakagent.fix.criteria import Criterion, Verify, argv, pattern

PASS = 9
DIMENSIONS = ("correctness", "completeness", "alignment")
SIDES = ("added", "removed")
CITES = re.compile(r"\bC\d+\b|[\w./-]:\d")


def key(check: Mapping[str, Any]) -> str:
    """Returns the name of a test or a command among the results the harness ran."""
    if check["kind"] == "test":
        return "test: " + check["test"]
    return "command: " + shlex.join(check["argv"])


def pointer(value: Any) -> dict[str, Any]:
    """Returns one piece of the generator's evidence, validated: a test, a command, or a changed
    line."""
    if not isinstance(value, Mapping):
        raise errors.ContractError("each piece of evidence is an object")
    match value.get("kind"):
        case "test" if isinstance(value.get("test"), str) and value["test"].strip():
            return {"kind": "test", "test": value["test"].strip()}
        case "command":
            return {"kind": "command", "argv": argv(value.get("argv"))}
        case "diff" if type(value.get("line")) is int and value.get("side", "added") in SIDES:
            return {
                "kind": "diff",
                "path": pattern(value.get("path")),
                "line": value["line"],
                "side": value.get("side", "added"),
            }
    raise errors.ContractError(
        "evidence is a test, a command, or a diff path and line, added or removed"
    )


def pointers(value: Any, ids: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    """Returns the generator's evidence by criterion. A criterion the generator gives none for has
    none."""
    given = value.get("evidence") if isinstance(value, Mapping) else None
    if not isinstance(given, Mapping) or not set(given) <= set(ids):
        raise errors.ContractError("evidence maps criterion ids to lists")
    found: dict[str, list[dict[str, Any]]] = {}
    for id, items in given.items():
        if not isinstance(items, list):
            raise errors.ContractError("evidence maps criterion ids to lists")
        found[id] = [dict(pointer(item)) for item in items]
    return found


def runs(criteria: Sequence[Criterion], given: Mapping[str, Sequence[Any]]) -> list[Verify]:
    """Returns every test and command the harness must run to verify the evidence, once each."""
    found: dict[str, Verify] = {}
    for check in [c["verify"] for c in criteria] + [p for ps in given.values() for p in ps]:
        if check["kind"] != "diff":
            found.setdefault(key(check), check)
    return list(found.values())


def changed(patch: str) -> set[tuple[str, str, int]]:
    """Returns each line the change adds, by its path and number with the change applied, and each
    line it removes, by its path and number before the change."""
    found: set[tuple[str, str, int]] = set()
    for file in diff.files(patch):
        for line in file.lines():
            if line.kind is diff.Kind.ADDED and file.new and line.new is not None:
                found.add(("added", file.new, line.new))
            elif line.kind is diff.Kind.REMOVED and file.old and line.old is not None:
                found.add(("removed", file.old, line.old))
    return found


class Evidence(TypedDict):
    """One criterion's evidence, as `evidence` builds it. Each item carries `verified`, and only
    verified items count toward `met`."""

    met: bool
    says: str
    evidence: list[dict[str, Any]]


def evidence(
    criteria: Sequence[Criterion],
    given: Mapping[str, Sequence[Mapping[str, Any]]],
    ran: Mapping[str, bool | None],
    patch: str,
) -> dict[str, Evidence]:
    """Returns each criterion with the evidence the harness confirmed. A test or command criterion
    is met when its own check now passes. A diff criterion is met when a pointed line is one the
    change adds or removes within the criterion's paths, or when a pointed test or command passes.
    Evidence the harness could not confirm counts as nothing."""
    lines = changed(patch)
    found: dict[str, Evidence] = {}
    for criterion in criteria:
        own = criterion["verify"]
        items = []
        for item in given.get(criterion["id"], []):
            if item["kind"] == "diff":
                # A path is inside by the rule the scope barrier reads the same patterns with.
                inside = barriers.allowed(item["path"], criterion["paths"])
                verified = inside and (item["side"], item["path"], item["line"]) in lines
            else:
                verified = ran.get(key(item)) is True
            items.append({**item, "verified": verified})
        if own["kind"] == "diff":
            met = any(item["verified"] for item in items)
        else:
            met = ran.get(key(own)) is True
            items.insert(0, {**own, "verified": met, "required": True})
        found[criterion["id"]] = {"met": met, "says": criterion["says"], "evidence": items}
    return found


def defects(value: Any) -> list[dict[str, str]]:
    """Returns the defects a judge found, validated. Each names a dimension, a criterion or a line
    where it lies, and the defect itself."""
    if not isinstance(value, list):
        raise errors.ContractError("defects is a list, empty when none was found")
    for index, item in enumerate(value):
        with errors.located(f"defects[{index}]"):
            if not (
                isinstance(item, Mapping)
                and item.get("dimension") in DIMENSIONS
                and isinstance(item.get("where"), str)
                and CITES.search(item["where"])
                and isinstance(item.get("what"), str)
                and item["what"].strip()
            ):
                raise errors.ContractError(
                    "each defect has a dimension, where (C2 or path:line) and what it is"
                )
    return [{k: item[k] for k in ("dimension", "where", "what")} for item in value]


PLACEHOLDERS = {"pending", "todo", "tbd", "..."}


def said(text: Any) -> bool:
    """Returns whether `text` is a placeholder written before the judging, such as "pending"."""
    return isinstance(text, str) and text.strip().lower() in PLACEHOLDERS


def scores(value: Any, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Returns a judge's scores, each dimension 0 to 10, given after checking each criterion. A
    dimension with a defect listed on it scores at most 9, so a 10 given beside a defect counts as
    9. A score below 10 with no defect listed stands, since only a stricter reading is ever taken.
    Each dimension's reason carries its defects for the next round."""
    given = value.get("scores") if isinstance(value, Mapping) else None
    if not isinstance(given, Mapping) or set(given) != set(DIMENSIONS):
        raise errors.ContractError(f"scores has exactly {', '.join(DIMENSIONS)}")
    checked = value.get("checked")
    if (
        not isinstance(checked, Mapping)
        or set(checked) != set(ids)
        or not all(isinstance(v, str) and v.strip() for v in checked.values())
    ):
        raise errors.ContractError("checked says, for every criterion, where it holds or not")
    if any(said(v) for v in checked.values()) or any(
        isinstance(item, Mapping) and said(item.get("reason")) for item in given.values()
    ):
        raise errors.ContractError(
            "every reason and check is the judgement itself, not a placeholder"
        )
    listed = defects(value.get("defects"))
    found = {}
    for name in DIMENSIONS:
        item = given[name]
        score = item.get("score") if isinstance(item, Mapping) else None
        if type(score) is not int or not 0 <= score <= 10:
            raise errors.ContractError(f"{name}.score is a whole number from 0 to 10")
        on = [d for d in listed if d["dimension"] == name]
        mine = [f"{d['where']}: {d['what']}" for d in on]
        if mine:
            score = min(score, 9)
        reason = item.get("reason")
        reason = reason if isinstance(reason, str) else ""
        found[name] = {
            "score": score,
            "reason": "; ".join([reason, *mine]).strip("; "),
            "defects": on,
        }
    return found


PLACE = re.compile(r"(?<![\w./-])([\w./-]++):\d")


def outside(
    judge: Mapping[str, Mapping[str, Any]], criteria: Sequence[Mapping[str, Any]]
) -> list[dict[str, str]]:
    """Returns the defects a judge places at a line of a file no criterion may touch."""
    patterns = [p for c in criteria for p in c["paths"]]
    return [
        d
        for item in judge.values()
        for d in item.get("defects", [])
        if (place := PLACE.search(d["where"])) and not barriers.allowed(place[1], patterns)
    ]


def beyond(entry: Mapping[str, Any], criteria: Sequence[Mapping[str, Any]]) -> list[dict]:
    """Returns the defects most judges still place outside the criteria's paths in a round that met
    every criterion and held every barrier. Such defects mean the criteria fall short, not the
    change. Any other round returns an empty list."""
    judges = entry["judges"]
    if entry["failed"] or not judges or not all(e["met"] for e in entry["evidence"].values()):
        return []
    named = [outside(judge, criteria) for judge in judges]
    if 2 * sum(bool(n) for n in named) <= len(judges):
        return []
    return list({(d["where"], d["what"]): d for n in named for d in n}.values())


def lowest(judged: Sequence[Mapping[str, Mapping[str, Any]]]) -> int | None:
    """Returns the lowest score any judge gave on any dimension, or `None` when nobody judged."""
    return min((s["score"] for j in judged for s in j.values()), default=None)


class Decision(TypedDict):
    """The gate's verdict, as `decide` builds it. `missing` gives each reason it did not pass, and
    is empty when it passed."""

    passed: bool
    missing: list[str]


def decide(
    found: Mapping[str, Evidence],
    judged: Sequence[Mapping[str, Mapping[str, Any]]],
    held: Mapping[str, barriers.Barrier],
) -> Decision:
    """Passes only with every criterion met, at least one judge, every judge at `PASS` or more on
    every dimension, and no hard barrier failing. `missing` lists each reason it did not pass."""
    missing = [
        f"{id} has no verified evidence: {e['says']}" for id, e in found.items() if not e["met"]
    ]
    missing += [f"barrier {name}: {held[name]['detail']}" for name in barriers.failed(held)]
    if not judged:
        missing.append("no judge scored the change")
    for number, judge in enumerate(judged, 1):
        missing += [
            f"judge {number} scores {name} {item['score']}: {item['reason']}"
            for name, item in judge.items()
            if item["score"] < PASS
        ]
    return {"passed": not missing, "missing": missing}


@dataclasses.dataclass
class Progress:
    """The best reached across the rounds so far: the criteria met, the barriers held and each
    judge's best score on each dimension. `still` counts the rounds in a row that added nothing."""

    met: set[str] = dataclasses.field(default_factory=set)
    held: set[str] = dataclasses.field(default_factory=set)
    best: dict[str, int] = dataclasses.field(default_factory=dict)
    still: int = 0

    def advance(
        self,
        met: set[str],
        held: set[str],
        judged: Sequence[Mapping[str, Mapping[str, Any]]],
    ) -> bool:
        """Takes in a round. Returns whether it met a new criterion, held a new barrier or raised a
        judge's score on a dimension."""
        raised = {
            f"{number}:{name}": item["score"]
            for number, judge in enumerate(judged, 1)
            for name, item in judge.items()
            if item["score"] > self.best.get(f"{number}:{name}", -1)
        }
        moved = bool(met - self.met or held - self.held or raised)
        self.met |= met
        self.held |= held
        self.best |= raised
        self.still = 0 if moved else self.still + 1
        return moved


READY = "ready"
CEILING = "ceiling"


def stop(passed: bool, rounds: int, *, most: int) -> str | None:
    """Returns why the run stops after this round, or None to go on. The run is ready once the gate
    passes and stops at the ceiling of `most` rounds. A stall does not stop it; the run starts
    again."""
    if passed:
        return READY
    if rounds >= most:
        return CEILING
    return None


def rank(entry: Mapping[str, Any]) -> tuple[int, int, int, float]:
    """Returns a sort key for how good a round's attempt is: fewer failing barriers, then more
    criteria met, then a higher lowest score, then a higher mean. The mean keeps a round judged by
    more judges from winning by their number. A placeholder judgement counts as 0; rounds judged
    before placeholders were refused may hold one."""
    given = [
        0 if said(item.get("reason")) else item["score"]
        for judged in entry["judges"]
        for item in judged.values()
    ]
    mean = sum(given) / len(given) if given else 0.0
    return (-len(entry["failed"]), len(entry["met"]), min(given, default=-1), mean)
