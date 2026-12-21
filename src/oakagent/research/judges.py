"""The findings each judge of the review chain received and kept, over finished runs, and where
consecutive judges parted."""

import itertools
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, stats
from oakagent.basis.stats import percent
from oakagent.basis.store import Store
from oakagent.feedback import acceptance
from oakagent.feedback.labels import Outcome
from oakagent.research import replay
from oakagent.review import gate, publish, verify

STAGES = ("curator", "challenger", "quotes", "verifier", "crosscheck", "cap")
NAMES = {
    "curator": "Curator",
    "challenger": "Challenger",
    "quotes": "Quote check",
    "verifier": "Evidence verifier",
    "crosscheck": "Crosscheck",
    "cap": "Publication cap",
}
REPORT = "eval/judge-report"
DROPS = "eval/drop-readings"
MEANING = (
    "Each judge reads only what the one before it kept, so a pass rate is conditional on every "
    "judge upstream. Of two consecutive judges, a finding the first dropped never reaches the "
    "second: both dropping it cannot be seen, and a second judge that seldom drops what the first "
    "kept is the visible sign of judges that err together. Intervals count whole pull requests; "
    "the largest pull request's share of what a judge received says how far one pull request "
    "alone moves them."
)
# Comment outcomes under the names the judges' table gives them.
FOLLOWED = {
    "implemented": Outcome.RESOLVED,
    "rejected": Outcome.PUSHBACK,
    "ignored": Outcome.IGNORED,
}
# The outcomes a share is of. A pull request closed without merging, or with a comment nobody
# answered, ends with no signal: nothing became of the comment, so it is in no share.
SHOWN = (*acceptance.DECIDING, Outcome.IGNORED)
MATCHING = (
    "A kept finding is followed to the comment it became through its run's publication records: "
    "the review's id, the comment's path and its opening words. A finding matched to no comment "
    "is counted unmatched; one posted twice, matched to two comments or sharing its comment with "
    "another finding is counted ambiguous; neither has an outcome here, nor has one posted at "
    "pull request level. Settled counts the matched comments whose pull request closed with an "
    "outcome (agreed with, implemented, rejected or ignored, not one left with no signal), a "
    "current human reading standing in place of the others, and each share is of those. A posted "
    "finding passed every judge that ran, so the judges differ here only by the "
    "runs they ran in."
)

DROPPING = ("curator", "challenger", "quotes", "verifier", "crosscheck")
SETTLED = ("implemented", "unrelated", "unchanged")
DROPPED = (
    "Of the findings a judge dropped in pull requests that merged, a seeded sample per judge is "
    "read as comments never posted. A finding counts once per pull request, by its file, line and "
    "title, however many re-reviews dropped it again. Settled counts those read as implemented, "
    "unrelated or with their line unchanged; fixed later counts the implemented ones, whose line "
    "the author changed to do what the finding asked, as a second model confirmed, and the share "
    "is of the settled. Not read counts the readings that failed, as every implemented one does "
    "with no second model set up; they are in no share. A high share suggests the judge drops real "
    "problems. It is a sign, not proof: an author may change the same "
    "line for another reason, and a real finding may be left unfixed, so a low share does not "
    "clear a judge. The interval counts whole pull requests, since the findings dropped in one are "
    "not independent, and is left out with settled findings in fewer than two."
)

Judged = dict[str, tuple[set[str], set[str]]]
Place = tuple[str, Any, Any]
SAID = (
    "Already said counts the findings the curator or the challenger dropped as already said: "
    "covered by a comment, merged into one so covered, or posted by another run of the same pull "
    "request. They are neither received nor dropped here, since none was judged wrong."
)


def _ids(items: Iterable[Mapping[str, Any]]) -> set[str]:
    return {c["id"] for c in items}


def _excused(held: Mapping[str, Any]) -> set[str]:
    """Returns the findings a judge merged into one it kept or left out for its budget, which it
    did not judge wrong."""
    kept = _ids(held["post"])
    return {
        s["id"]
        for s in held["suppressed"]
        if isinstance(s, dict)
        and (s.get("merged_into") in kept or s.get("cause") == gate.Cause.OVER_BUDGET.value)
    }


def _said(held: Mapping[str, Any]) -> set[str]:
    """Returns the findings a judge left out as covered by a comment, or merged into one so
    covered."""
    gone = {s["id"]: s for s in held["suppressed"] if isinstance(s, dict) and "id" in s}
    said = {i for i, s in gone.items() if s.get("covered_by")}
    while more := {i for i, s in gone.items() if s.get("merged_into") in said} - said:
        said |= more
    return said


def place(finding: Mapping[str, Any]) -> Place | None:
    """Returns the place a finding points to, by its file, line and title, or None without a
    file."""
    path = finding.get("path")
    return (path, finding.get("line"), finding.get("title")) if path else None


def posted(root: Path) -> set[Place]:
    """Returns the places a run posted to, or would have posted to in dry mode."""
    comments = list(disk.read(root / "final.json", {}).get("post", []))
    for record in (root / "publications").glob("*.json"):
        comments += disk.read(record).get("comments", [])
    return {p for c in comments if (p := place(c))}


def finished(runs: Path) -> list[tuple[Path, Mapping[str, Any]]]:
    """Returns each finished run with its snapshot."""
    return [
        (m.parent, disk.read(m)["snapshot"])
        for m in sorted(runs.glob("*/*/manifest.json"))
        if (m.parent / "final.json").is_file() and (m.parent / "candidates.json").is_file()
    ]


def elsewhere(done: Iterable[tuple[Path, Mapping[str, Any]]]) -> dict[Path, set[Place]]:
    """Returns, per run, the places the other runs of its pull request posted to."""
    by_pr: dict[tuple[str, int], dict[Path, set[Place]]] = {}
    for root, snapshot in done:
        by_pr.setdefault((snapshot["repo"], snapshot["number"]), {})[root] = posted(root)
    return {
        root: set().union(*(p for other, p in runs.items() if other != root))
        for runs in by_pr.values()
        for root in runs
    }


def _samples(root: Path) -> list[set[int]]:
    """Returns the samples behind each candidate, including those of the candidates a judge
    merged into it."""
    found = {
        c["id"]: set(c.get("samples", [])) for c in disk.read(root / "candidates.json")["post"]
    }
    for name in ("curator", "challenger"):
        for s in disk.read(root / f"{name}.json", {"suppressed": []})["suppressed"]:
            into = s.get("merged_into") if isinstance(s, dict) else None
            if into in found and s.get("id") in found and into != s["id"]:
                found[into] |= found.pop(s["id"])
    return list(found.values())


def judged(root: Path, before: Collection[Place] = ()) -> Judged:
    """Returns the findings each judge that ran in one run received and kept. `before` holds the
    places other runs of the pull request posted to."""
    return split(root, before)[0]


def split(root: Path, before: Collection[Place] = ()) -> tuple[Judged, dict[str, set[str]]]:
    """Returns the findings each judge received and kept, and the ones the curator and the
    challenger dropped as already said."""
    offered = disk.read(root / "candidates.json")["post"]
    places = {c["id"]: place(c) for c in offered}
    current = _ids(offered)
    found: Judged = {}
    said: dict[str, set[str]] = {}
    for name in ("curator", "challenger"):
        held = disk.read(root / f"{name}.json", None)
        if held is not None:
            received, kept = current - _excused(held), _ids(held["post"])
            again = {i for i in received if places.get(i) in before}
            said[name] = (received - kept) & (_said(held) | again)
            found[name] = (received - said[name], kept)
            current = kept
    quoted = disk.read(root / "quotes.json", None)
    if quoted is not None:
        checked = set(quoted["checked"])
        found["quotes"] = (checked, checked - _ids(quoted["dropped"]))
    if verify.recorded(root).is_file():
        read = replay.verified(root)
        primary = disk.read(verify.recorded(root))["verdicts"]
        passed, _ = verify.split(read, primary, team=replay.team(root, ""))
        found["verifier"] = (_ids(read), _ids(passed))
        second = disk.read(root / "crosscheck.json", {})
        if passed and "verdicts" in second:
            checked, _ = verify.split(passed, second["verdicts"], gate=gate.Gate.CROSSCHECK)
            found["crosscheck"] = (_ids(passed), _ids(checked))
    attempt = disk.read(root / "publication-attempt.json", None)
    publication = disk.read(root / "publication.json", None)
    if attempt is not None or publication is not None:
        over = {
            x["id"]
            for x in (publication or {}).get("suppressed", [])
            if x.get("cause") == gate.Cause.OVER_BUDGET.value
        }
        sent = _ids((attempt or {}).get("comments", [])) | set((attempt or {}).get("deferred", []))
        found["cap"] = (sent | over, sent)
    return found, said


def followed(
    root: Path, labels: Mapping[str, Any], annotations: Mapping[str, Any]
) -> dict[str, tuple[str, str | None]]:
    """Returns how each posted inline finding of one run stands: matched to one comment, with its
    outcome (None while it waits), unmatched, or ambiguous, which means posted twice, matched to
    two comments, or sharing its comment with another finding."""
    postings: list[tuple[str, list[str]]] = []
    for record in sorted((root / "publications").glob("*.json")):
        publication = disk.read(record)
        theirs = [
            (k, e)
            for k, e in labels.items()
            if ":c" in k and not e.get("deleted") and e.get("review_id") == publication["review_id"]
        ]
        for finding in publication.get("comments", []):
            if finding.get("scope") == "pr":
                continue
            opening = publish.rendered(finding)
            keys = [
                k
                for k, e in theirs
                if e.get("path") == finding.get("path")
                and ((e.get("comment") or {}).get("body") or "").startswith(opening)
            ]
            postings.append((finding["id"], keys))
    posted = Counter(finding for finding, _ in postings)
    claimed = Counter(k for _, keys in postings for k in keys)
    found: dict[str, tuple[str, str | None]] = {}
    for finding, keys in postings:
        if posted[finding] > 1 or len(keys) > 1 or any(claimed[k] > 1 for k in keys):
            found[finding] = ("ambiguous", None)
        elif not keys:
            found[finding] = ("unmatched", None)
        else:
            found[finding] = (
                "matched",
                acceptance.final(labels[keys[0]], annotations.get(keys[0])),
            )
    return found


def _followed(units: Counter[str]) -> dict[str, Any]:
    settled = units["settled"]
    found: dict[str, Any] = {k: units[k] for k in ("matched", "unmatched", "ambiguous")}
    found["settled"] = settled
    for name in FOLLOWED:
        found[name] = units[name]
        found[f"{name}_share"] = round(units[name] / settled, 3) if settled else None
    return found


def confirmed(reading: Mapping[str, Any]) -> str:
    """Returns the verdict of a drop's reading. One read as implemented before a second model
    confirmed such readings is still to be read."""
    alone = reading["verdict"] == "implemented" and "crossed" not in reading
    return "failed" if alone else reading["verdict"]


def _drops(held: Mapping[str, Any]) -> dict[str, Any]:
    rows = []
    for name in DROPPING:
        keys = held["sample"].get(name, [])
        read = {k: confirmed(held["readings"][k]) for k in keys if k in held["readings"]}
        verdicts = Counter(read.values())
        settled, fixed = sum(verdicts[v] for v in SETTLED), verdicts["implemented"]
        units: dict[str, list[int]] = {}
        for k, verdict in read.items():
            if verdict in SETTLED:
                stats.tally(units, k.rsplit(":", 2)[0], verdict == "implemented")
        rows.append(
            {
                "stage": name,
                "merged": held["eligible"].get(name, 0),
                "sampled": len(keys),
                "unread": verdicts["failed"],
                "settled": settled,
                "fixed": fixed,
                "fixed_share": round(fixed / settled, 3) if settled else None,
                "prs": len(units),
                "interval": stats.clustered([(k, n) for k, n in units.values()]),
            }
        )
    return {
        "meaning": DROPPED,
        "seed": held["seed"],
        "per_judge": held["per_judge"],
        "stages": rows,
    }


def _rate(units: Mapping[str, list[int]]) -> dict[str, Any]:
    kept, received = sum(k for k, _ in units.values()), sum(n for _, n in units.values())
    return {
        "received": received,
        "kept": kept,
        "pass_rate": round(kept / received, 3) if received else None,
        "interval": stats.clustered([(k, n) for k, n in units.values()]),
        "largest_pr_share": (
            round(max(n for _, n in units.values()) / received, 3) if received else None
        ),
    }


def report(runs: Path, store: Store | None = None) -> dict[str, Any]:
    """Returns, per judge over the finished runs, the runs, pull requests and findings received
    and kept and, given a store, the fate of the kept findings that were posted."""
    by_stage: dict[str, dict[str, list[int]]] = {name: {} for name in STAGES}
    outcomes: dict[str, Counter[str]] = {name: Counter() for name in STAGES}
    labels = store.document(acceptance.LABELS).read({}) if store else {}
    annotations = acceptance.annotations(store) if store else {}
    ran: Counter[str] = Counter()
    pairs: dict[tuple[str, str], Counter[str]] = {}
    sampled: dict[str, list[int]] = {}
    seen: Counter[str] = Counter()
    already: Counter[str] = Counter()
    done = finished(runs)
    before = elsewhere(done)
    for root, snapshot in done:
        pr = f"{snapshot['repo']}#{snapshot['number']}"
        found, said = split(root, before[root])
        already.update({name: len(ids) for name, ids in said.items()})
        became = followed(root, labels, annotations) if store else {}
        for name, (received, kept) in found.items():
            ran[name] += 1
            stats.tally(by_stage[name], pr, len(kept), len(received))
            for finding in kept & set(became):
                counted, (match, outcome) = outcomes[name], became[finding]
                counted[match] += 1
                counted["settled"] += outcome in SHOWN
                for word, value in FOLLOWED.items():
                    counted[word] += outcome == value
        chain = [name for name in STAGES if name in found]
        for first, second in itertools.pairwise(chain):
            (got, kept), (asked, passed) = found[first], found[second]
            counted = pairs.setdefault((first, second), Counter())
            counted["both_kept"] += len(kept & passed)
            counted["second_dropped"] += len((kept & asked) - passed)
            counted["first_dropped"] += len(got - kept)
        for samples in _samples(root):
            many = len(samples)
            word = "several" if many > 1 else "one" if many else "none"
            seen[word] += 1
            if many:
                stats.tally(sampled, pr, many > 1)
    agreeing = seen["several"] + seen["one"]
    result: dict[str, Any] = {
        "generated": clock.now(),
        "level": stats.LEVEL,
        "meaning": MEANING,
        "said": SAID,
        "stages": [
            {"stage": name, "runs": ran[name], "prs": len(by_stage[name])}
            | _rate(by_stage[name])
            | {"said": already[name]}
            for name in STAGES
        ],
        "pairs": [
            {"first": first, "second": second}
            | {k: counted[k] for k in ("both_kept", "second_dropped", "first_dropped")}
            for (first, second), counted in pairs.items()
        ],
        "samples": {
            "several": seen["several"],
            "one": seen["one"],
            "none": seen["none"],
            "share_several": round(seen["several"] / agreeing, 3) if agreeing else None,
            "interval": stats.clustered([(k, n) for k, n in sampled.values()]),
        },
    }
    if store:
        result["outcomes"] = {
            "meaning": MATCHING,
            "stages": [{"stage": name} | _followed(outcomes[name]) for name in STAGES],
        }
        held = store.document(DROPS).read({})
        if held:
            result["drops"] = _drops(held)
    return result


def _span(value: list[float] | None) -> str:
    return "-" if value is None else f"{value[0]:.1%} to {value[1]:.1%}"


def _line(cells: Iterable[Any]) -> str:
    return "| " + " | ".join(map(str, cells)) + " |"


def table(found: Mapping[str, Any]) -> str:
    """Renders a judges report as Markdown, the form `write` saves beside the JSON."""
    lines = [
        "# Judges of the review chain",
        "",
        found["meaning"],
        "",
        found["said"],
        "",
        "| Judge | Runs | Pull requests | Received | Kept | Pass rate | Interval | Largest PR "
        "| Already said |",
        "|---|---:|---:|---:|---:|---:|---|---:|---:|",
    ]
    for s in found["stages"]:
        cells = [NAMES[s["stage"]], s["runs"], s["prs"], s["received"], s["kept"]]
        rate = [percent(s["pass_rate"]), _span(s["interval"]), percent(s["largest_pr_share"])]
        lines.append(_line([*cells, *rate, s["said"]]))
    lines += [
        "",
        "## Consecutive judges",
        "",
        "| First | Second | Both kept | Second dropped | First dropped, second unasked |",
        "|---|---|---:|---:|---:|",
    ]
    for p in found["pairs"]:
        cells = [NAMES[p["first"]], NAMES[p["second"]], p["both_kept"], p["second_dropped"]]
        lines.append(_line([*cells, p["first_dropped"]]))
    s = found["samples"]
    shared = [percent(s["share_several"]), _span(s["interval"])]
    lines += [
        "",
        "## Samples",
        "",
        "| Several samples | One sample | No sample | Share by several | Interval |",
        "|---:|---:|---:|---:|---|",
        _line([s[k] for k in ("several", "one", "none")] + shared),
    ]
    if "outcomes" in found:
        lines += [
            "",
            "## What became of the kept findings",
            "",
            found["outcomes"]["meaning"],
            "",
            "| Judge | Matched | Unmatched | Ambiguous | Settled | Implemented | Rejected "
            "| Ignored | Implemented share | Rejected share | Ignored share |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for o in found["outcomes"]["stages"]:
            words = ("matched", "unmatched", "ambiguous", "settled", *FOLLOWED)
            counts = [o[word] for word in words]
            shares = [percent(o[f"{name}_share"]) for name in FOLLOWED]
            lines.append(_line([NAMES[o["stage"]], *counts, *shares]))
    if "drops" in found:
        d = found["drops"]
        lines += [
            "",
            "## What became of the dropped findings",
            "",
            d["meaning"],
            f"At most {d['per_judge']} findings per judge, seed {d['seed']}.",
            "",
            "| Judge | Dropped in merged pull requests | Sampled | Not read | Settled "
            "| Fixed later | Fixed share | Pull requests | Interval |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for r in d["stages"]:
            cells = [NAMES[r["stage"]], r["merged"], r["sampled"]]
            cells += [r["unread"], r["settled"], r["fixed"]]
            shown = [percent(r["fixed_share"]), r["prs"], _span(r["interval"])]
            lines.append(_line([*cells, *shown]))
    return "\n".join(lines) + "\n"


def write(store: Store, runs: Path) -> str:
    """Writes the report over `runs` beside the acceptance report, and returns its table."""
    found = report(runs, store)
    shown = table(found)
    disk.write(store.root / f"{REPORT}.json", found)
    (store.root / f"{REPORT}.md").write_text(shown)
    return shown
