"""Each finding quotes the code it is anchored on. One whose quote stands on exactly one other line
of the diff is moved there; one whose quote is nowhere near is left to the rewrite, and is not
posted unless the rewrite places it."""

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from oakagent import findings
from oakagent.basis import disk, repository, text
from oakagent.findings import Finding, Review
from oakagent.review import gate
from oakagent.review.run import Run

NEAR = 3
MIN_QUOTE = 8
UNPLACED = (
    "the quote is not found at the comment's line: anchor the comment on the line it is about "
    "and quote the words there"
)


def _side(finding: Mapping[str, Any], head: Path, patch: str) -> dict[int, str]:
    """Returns the lines of the anchored file. They come from the intact head for an added or kept
    line, and from the diff for a removed line or a file the head's archive left out
    (export-ignore)."""
    path, side = finding["path"], finding["side"]
    file = head / path
    if side == "RIGHT" and file.is_file():
        if Path(path).is_absolute() or not file.resolve().is_relative_to(head.resolve()):
            return {}
        return dict(enumerate(text.git_lines(file.read_bytes()), 1))
    return {n: t for (p, n, s), t in repository.lines(patch).items() if (p, s) == (path, side)}


def _wanted(finding: Mapping[str, Any]) -> list[str]:
    """Returns the quote and its forms without the backticks or the diff markers that a quote
    copied from the patch may carry, on its first line or on each of its lines."""
    quote = finding.get("quote")
    if not isinstance(quote, str):
        return []
    given = text.flat(quote)
    bare = given.strip("`").strip()
    unmarked = bare[1:].strip().strip("`").strip() if bare[:1] in ("+", "-") else bare
    rows = quote.strip("\n").split("\n")
    each = text.flat(" ".join(r[1:] for r in rows)) if all(r[:1] in "+- " for r in rows) else ""
    return [q for q in dict.fromkeys((given, bare, unmarked, each)) if q]


def _at(lines: Mapping[int, str], start: int, wanted: str) -> bool:
    """Returns whether the quote starts on line `start` and runs on only over the lines it wraps
    onto. A quote shorter than `MIN_QUOTE` characters besides spaces must be the whole line. Only
    the lines the quote can reach are read."""
    first = lines.get(start)
    if first is None:
        return False
    opening = text.flat(first)
    if len(wanted.replace(" ", "")) < MIN_QUOTE and wanted != opening:
        return False
    # The quote's first word lies within the line it starts on.
    if wanted.split(" ")[0] not in opening:
        return False
    run, size, budget = [first], len(opening), len(opening) + len(wanted)
    while size < budget and start + len(run) in lines:
        size += len(text.flat(lines[start + len(run)])) + 1
        run.append(lines[start + len(run)])
    return text.opens(run, wanted)


def found(finding: Mapping[str, Any], head: Path, patch: str) -> bool:
    """Returns whether the quote starts on a line at most `NEAR` lines from the anchor."""
    lines = _side(finding, head, patch)
    line = finding["line"]
    window = range(line - NEAR, line + NEAR + 1)
    return any(_at(lines, n, wanted) for wanted in _wanted(finding) for n in window)


def starts(finding: Mapping[str, Any], head: Path, patch: str) -> list[int]:
    """Returns the lines the quote starts on, under the first form of the quote that starts on
    any. The lines are the whole file's, or the diff's for a removed line or a file the head's
    archive left out."""
    lines = _side(finding, head, patch)
    for wanted in _wanted(finding):
        if begun := [n for n in lines if _at(lines, n, wanted)]:
            return begun
    return []


def check(run: Run, current: Review, *, suffix: str = "", exempt: Collection[str] = ()) -> Review:
    """Keeps the findings whose quote stands in the intact head and suppresses the rest with the
    reason. A finding whose quote starts on exactly one line (see `starts`) that is an anchor in
    the diff is moved there instead. Findings without an anchor and those in `exempt` were
    generated rather than written, so they quote nothing and pass. The `quotes.json` record lists
    the findings checked, moved and dropped, and keeps each dropped finding for the rewrite."""
    patch = repository.read_patch(run.root / "diff.patch")
    head = run.root / "head"
    anchors = repository.anchors(patch)
    keep: list[Finding] = []
    moved: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    unplaced: list[Finding] = []
    for finding in current["post"]:
        if finding.get("scope") == "pr" or finding["id"] in exempt or found(finding, head, patch):
            keep.append(finding)
            continue
        begun = starts(finding, head, patch)
        at = findings.anchor(finding)
        if len(begun) == 1 and (at["path"], begun[0], at["side"]) in anchors:
            move = {"from": at["line"], "to": begun[0]}
            keep.append({**finding, "line": begun[0], "reanchored": move})
            moved.append({"id": finding["id"], **move})
            continue
        unplaced.append(finding)
        dropped.append(
            {
                "id": finding["id"],
                "finding": finding["body"],
                "reason": f"quote not found at {at['path']}:{at['line']}",
                "cause": gate.Cause.UNQUOTED.value,
                "quote": finding.get("quote"),
                # A quote found nowhere was made up; one found elsewhere may be a real finding.
                "elsewhere": bool(begun),
            }
        )
    disk.write(
        run.root / f"quotes{suffix}.json",
        {
            "checked": [c["id"] for c in current["post"]],
            "reanchored": moved,
            "dropped": dropped,
            "findings": unplaced,
        },
    )
    return {**current, "post": keep, "suppressed": [*current["suppressed"], *dropped]}
