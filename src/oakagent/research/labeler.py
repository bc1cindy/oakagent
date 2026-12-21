"""Whether the outcome reader and its second model can be trusted to label merges, measured with no
person.

A disguised case is a comment from a pull request, one per pull request, read with the final file
replaced by the file where the comment was made with one name on the commented line renamed
throughout. The disguise changes the line and fixes nothing, so an `implemented` reading of it,
which stands only once both models agree, is a false label for certain. A real case is a comment
people settled as fixed, on a line the pull request changed, read as it is. It has no such
certainty, since people also resolve threads they did not act on, so it bounds how often a real
fix is labelled from below and decides nothing alone."""

import random
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors, log, stats
from oakagent.feedback import outcomes
from oakagent.review.context import Context

# The outcomes people give by their own signals that mark a comment as acted on.
SETTLED = ("resolved", "ack")
# The share of disguised cases the labels must keep from confirming, at the lower end of the
# interval over pull requests, for the labels to be used. A rename is the easiest edit to tell from
# a fix, so passing is needed, not enough: a partial fix of the line is not tested.
HOLD = 0.95
WORDS = frozenset(
    (
        "and",
        "as",
        "async",
        "await",
        "break",
        "class",
        "const",
        "continue",
        "def",
        "else",
        "enum",
        "false",
        "fn",
        "for",
        "from",
        "function",
        "if",
        "impl",
        "import",
        "in",
        "is",
        "let",
        "loop",
        "match",
        "mod",
        "mut",
        "none",
        "not",
        "or",
        "pub",
        "return",
        "self",
        "some",
        "static",
        "struct",
        "super",
        "trait",
        "true",
        "type",
        "use",
        "var",
        "where",
        "while",
    )
)
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def disguised(then: str, line: int) -> str | None:
    """Returns `then` with the first name on `line` that is not a keyword renamed throughout, or
    None when that line holds no such name."""
    lines = then.splitlines()
    if not 1 <= line <= len(lines):
        return None
    name = next((m for m in NAME.findall(lines[line - 1]) if m.lower() not in WORDS), None)
    if name is None:
        return None
    return re.sub(rf"\b{re.escape(name)}\b", f"{name}_renamed", then)


def real(labels: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Returns the keys of comments on closed, merged pull requests that people settled as acted
    on by their own signals, on a line that changed."""
    found = []
    for key, entry in sorted(labels.items()):
        settled = entry.get("settled") or {}
        if (
            entry.get("path")
            and entry.get("line")
            and settled.get("final")
            and settled.get("merged")
            and settled.get("outcome") in SETTLED
            and settled.get("outcome_source") == "signals"
            and (settled.get("signals") or {}).get("line_changed")
        ):
            found.append(key)
    return found


def disguises(labels: Mapping[str, Mapping[str, Any]], count: int, seed: int) -> list[str]:
    """Draws under `seed` one comment from each of up to `count` pull requests, whatever became of
    it: a disguise fixes nothing, so its truth does not depend on the comment. One per pull request
    keeps the cases independent."""
    pulls: dict[str, list[str]] = {}
    for key, entry in sorted(labels.items()):
        settled = entry.get("settled") or {}
        if (
            "comment_id" in entry
            and entry.get("path")
            and entry.get("line")
            and settled.get("head")
        ):
            pulls.setdefault(key.split(":", 1)[0], []).append(key)
    draw = random.Random(seed)
    chosen = sorted(pulls)
    draw.shuffle(chosen)
    return sorted(draw.choice(pulls[p]) for p in chosen[:count])


def _side(results: Sequence[Mapping[str, Any]], side: str, confirming: bool) -> dict[str, Any]:
    """Counts one side's read cases, and the interval, clustered by pull request, of the share
    that came out as that side should: a disguise not confirmed, a real fix confirmed."""
    read = [r for r in results if r["side"] == side and r["verdict"] != "failed"]
    by_pull: dict[str, list[int]] = {}
    for r in read:
        right = (r["verdict"] == "implemented") == confirming
        by_pull.setdefault(r["key"].split(":", 1)[0], []).append(int(right))
    confirmed = sum(1 for r in read if r["verdict"] == "implemented")
    return {
        "n": len(read),
        "confirmed": confirmed,
        "held": stats.clustered([(sum(v), len(v)) for v in by_pull.values()]),
    }


def report(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns each side's counts and interval, how many readings failed, and whether the labels
    pass: the disguised side's lower bound above `HOLD`."""
    disguise = _side(results, "disguised", confirming=False)
    held = disguise["held"]
    return {
        "disguised": disguise,
        "real": _side(results, "real", confirming=True),
        "failed": sum(1 for r in results if r["verdict"] == "failed"),
        "passes": bool(held) and held[0] > HOLD,
    }


def run(
    ctx: Context, labels: Mapping[str, Any], count: int, seed: int, out: Path
) -> dict[str, Any]:
    """Reads every real case as it is and the comments drawn from up to `count` pull requests
    disguised, and returns every reading with the report, writing both to `out` after each case.
    The readings `out` already holds are kept and not made again, except failed ones, and only
    under the `count` and `seed` that drew them, which `out` records. Nothing else is stored, and
    nothing is posted."""
    hidden = outcomes.visibilities(ctx)
    drawn_by = {"count": count, "seed": seed}
    kept = disk.read(out, {}) if out.is_file() else {}
    if (before := kept.get("drawn", drawn_by)) != drawn_by:
        raise errors.Error(
            f"{out} holds a draw of count {before['count']} and seed {before['seed']}: "
            "go on with those, or write to another file"
        )
    earlier = kept.get("results", [])
    results = [r for r in earlier if r["verdict"] != "failed"]
    held = {(r["key"], r["side"]) for r in results}
    drawn = [(k, "real") for k in real(labels)] + [
        (k, "disguised") for k in disguises(labels, count, seed)
    ]
    for key, side in drawn:
        if (key, side) in held:
            continue
        entry = labels[key]
        visibility = hidden(key.split("#", 1)[0], entry)

        def alter(then: str | None, final: str | None, line: int = entry["line"]) -> str:
            made = disguised(then, line) if then is not None else None
            if made is None:
                raise errors.Error("the commented line holds no name to rename")
            return made

        try:
            given = alter if side == "disguised" else None
            reading = outcomes.judge(ctx, key, entry, visibility, alter=given)
        except errors.Fatal:
            raise
        except errors.OPERATIONAL as error:
            log.info(f"labeler case not read: {key} ({side}): {error}")
            reading = {"verdict": "failed", "error": str(error)}
        results.append({"key": key, "side": side} | reading)
        disk.write(out, {"drawn": drawn_by, "report": report(results), "results": results})
    found = {"drawn": drawn_by, "report": report(results), "results": results}
    disk.write(out, found)
    return found
