"""Two reviews of each head of a fixed set under one recipe, in dry mode, and how far they part:
the noise a comparison of two recipes has to beat."""

import collections
import contextlib
import datetime as dt
import random
import shutil
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import stages
from oakagent.basis import clock, disk, errors, stats, text
from oakagent.research import asof, judges
from oakagent.review.context import Context

# Two findings on one file at most this many lines apart, with like titles or bodies, are one.
LINES = 3
# A review's own comments are written a moment before its post is recorded, so a head is read
# as it stood this long before.
BEFORE = dt.timedelta(minutes=5)
# The heads a state posted on and those it left clean, drawn in equal numbers.
STRATA = ("posted", "clean")

Head = dict[str, Any]


def head(snapshot: Mapping[str, Any], at: str) -> Head:
    """Returns a head to review, read as it stood just before `at`."""
    cutoff = clock.parse(at) - BEFORE
    return {
        "repo": snapshot["repo"],
        "number": snapshot["number"],
        "head": snapshot["head"],
        "base": snapshot["base"],
        "cutoff": cutoff.isoformat(),
    }


def earliest(given: Iterable[Head]) -> dict[str, Head]:
    """Returns each head once, by its commit, read as of its earliest cutoff."""
    found: dict[str, Head] = {}
    for h in given:
        held = found.get(h["head"])
        if held is None or asof.moment(h["cutoff"]) < asof.moment(held["cutoff"]):
            found[h["head"]] = h
    return found


def heads(state: Mapping[str, Any], count: int, seed: int) -> list[Head]:
    """Draws under the seed up to `count` heads a state reviewed, half among those it posted on
    and the rest among those it left clean, each read as of its first review and named by its
    stratum."""
    posted = earliest(head(p["snapshot"], p["at"]) for p in state["publications"])
    clean = {
        e["snapshot"]["head"]: head(e["snapshot"], e["reviewed_at"])
        for e in state["reviewed"].values()
        if e.get("status") == "clean"
        and e.get("reviewed_at")
        and e["snapshot"]["head"] not in posted
    }
    choice = random.Random(seed)
    drawn = choice.sample(sorted(posted), min(len(posted), count - count // 2))
    drawn += choice.sample(sorted(clean), min(len(clean), count - len(drawn)))
    return [
        posted[h] | {"stratum": "posted"} if h in posted else clean[h] | {"stratum": "clean"}
        for h in drawn
    ]


def finding(item: Mapping[str, Any]) -> dict[str, Any]:
    return {k: item.get(k) for k in ("id", "path", "line", "title", "body")}


def tokens(roots: Sequence[Path]) -> int:
    """Returns the tokens the stage attempts of the runs billed."""
    return sum(
        stages.tokens(disk.read(usage))
        for root in roots
        for usage in root.glob("stages/*/attempt-*/context-usage.json")
    )


def summary(roots: Sequence[Path]) -> dict[str, Any]:
    """Returns what the runs of one head's review would post, whether the review ended clean
    (None when a run failed), the candidates each step kept and the tokens billed."""
    posted = [finding(c) for r in roots for c in disk.read(r / "final.json", {}).get("post", [])]
    failed = not roots or any(
        (r / "failure.json").exists() or not (r / "final.json").is_file() for r in roots
    )
    steps: collections.Counter[str] = collections.Counter()
    for root in roots:
        if (root / "candidates.json").is_file():
            steps["candidates"] += len(disk.read(root / "candidates.json")["post"])
            for name, (_, kept) in judges.judged(root).items():
                steps[name] += len(kept)
    return {
        "runs": [str(r) for r in roots],
        "posted": posted,
        "clean": None if failed else not posted,
        "trivial": bool(roots) and not disk.read(roots[0] / "triage.json", {}).get("deep", True),
        "steps": dict(steps, posted=len(posted)),
        "tokens": tokens(roots),
    }


def _put_back(cache: Path, aside: Path) -> None:
    """Moves into `cache` each commit's samples set `aside` that it does not hold anew."""
    cache.mkdir(exist_ok=True)
    for held in aside.iterdir():
        if not (cache / held.name).exists():
            held.rename(cache / held.name)
    shutil.rmtree(aside, ignore_errors=True)


@contextlib.contextmanager
def unsampled(state: Path) -> Iterator[None]:
    """Sets the home's commit cache aside for the block, so a review inside it samples every
    commit afresh, and puts it back after, beside the samples the block made, which a later
    review from the same samples reads. The cache is the reviewer's own, and its samples cost
    what a review costs."""
    cache, aside = state / "commit-cache", state / "commit-cache.aside"
    if aside.exists():
        # A measurement killed midway left the cache aside.
        _put_back(cache, aside)
    if cache.exists():
        cache.rename(aside)
    try:
        yield
    finally:
        if aside.exists():
            _put_back(cache, aside)


def review(
    ctx: Context,
    given: Head,
    *,
    planted: Mapping[str, list[dict[str, Any]]] | None = None,
    described: str = "",
    samples: bool = True,
) -> dict[str, Any]:
    """Reviews one head as of its cutoff, with the `planted` comments and the `described`
    paragraph, and returns its summary, or the error that stopped it. With `samples`, its commits
    are sampled afresh rather than read from the home's cache, as `unsampled` arranges."""
    with unsampled(ctx.store.root) if samples else contextlib.nullcontext():
        return _review(ctx, given, planted, described)


def _review(
    ctx: Context,
    given: Head,
    planted: Mapping[str, list[dict[str, Any]]] | None,
    described: str,
) -> dict[str, Any]:
    started = time.monotonic()
    # Each review has the time a tick gives one, not what is left of the command's.
    held = ctx.within(clock.Deadline(ctx.config.tick.run_timeout_secs, stop=ctx.deadline.stop))
    try:
        done = asof.review(
            held,
            given["repo"],
            given["number"],
            given["head"],
            given["cutoff"],
            force=True,
            base=given["base"],
            fresh=True,
            planted=planted,
            described=described,
        )
    # One head that cannot be reviewed is a result of the measurement, not its end.
    except Exception as error:
        found = {"error": f"{type(error).__name__}: {error}", "clean": None}
    else:
        found = summary([Path(r) for r in done["runs"]]) | {"result": done["result"]}
    return found | {"seconds": round(time.monotonic() - started)}


def same(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Returns whether two findings are one: the same identity, or the same file within `LINES`
    lines with like titles or bodies."""
    if a["id"] and a["id"] == b["id"]:
        return True
    near = a["path"] == b["path"] and abs((a["line"] or 0) - (b["line"] or 0)) <= LINES
    return near and (
        text.similar(a["title"] or "", b["title"] or "")
        or text.similar(a["body"] or "", b["body"] or "")
    )


def matched(first: Sequence[Mapping[str, Any]], second: Sequence[Mapping[str, Any]]) -> int:
    """Returns the most findings of `first` that pair one to one with findings of `second`, by
    augmenting paths."""
    alike = [[j for j, b in enumerate(second) if same(a, b)] for a in first]
    paired: dict[int, int] = {}

    def augment(i: int, seen: set[int]) -> bool:
        for j in alike[i]:
            if j not in seen:
                seen.add(j)
                if j not in paired or augment(paired[j], seen):
                    paired[j] = i
                    return True
        return False

    return sum(augment(i, set()) for i in range(len(first)))


def compare(first: Mapping[str, Any], second: Mapping[str, Any]) -> dict[str, Any]:
    """Returns how two reviews of one head part: the findings each would post and those they
    share, whether each ended clean, and whether one ended clean and the other not."""
    sizes = [len(first.get("posted", [])), len(second.get("posted", []))]
    common = matched(first.get("posted", []), second.get("posted", []))
    union = sum(sizes) - common
    clean = [first["clean"], second["clean"]]
    return {
        "posted": sizes,
        "matched": common,
        "overlap": round(common / union, 3) if union else None,
        "clean": clean,
        "flipped": None if None in clean else clean[0] != clean[1],
    }


def flips(done: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns the share of the compared heads whose two reviews disagree on ending clean, with
    its interval over heads and over pull requests."""
    flipped = sum(c["flipped"] for c in done)
    pulls: dict[tuple[str, int], list[bool]] = {}
    for c in done:
        pulls.setdefault((c["repo"], c["number"]), []).append(c["flipped"])
    return {
        "compared": len(done),
        "flipped": flipped,
        "flip_rate": round(flipped / len(done), 3) if done else None,
        "flip_interval": stats.clopper_pearson(flipped, len(done)),
        "pull_requests": len(pulls),
        "pr_interval": stats.clustered([(sum(v), len(v)) for v in pulls.values()]),
    }


def report(compared: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns the share of heads whose two reviews disagree on ending clean, over all heads and
    per stratum, and the share of the distinct findings posted that both reviews posted. Since
    the strata are drawn in equal numbers, the overall share weighs them alike. A head with a
    failed review counts in neither."""
    done = [c for c in compared if c["flipped"] is not None]
    flipped = flips(done)
    common = sum(c["matched"] for c in done)
    union = sum(sum(c["posted"]) - c["matched"] for c in done)
    steps = [collections.Counter[str]() for _ in range(2)]
    for c in done:
        for counted, held in zip(steps, c["reviews"], strict=True):
            counted.update(held["steps"])
    overlap = common / union if union else None
    return {
        "level": stats.LEVEL,
        "heads": len(compared),
        **flipped,
        "strata": {s: flips([c for c in done if c.get("stratum") == s]) for s in STRATA},
        "clean": [sum(c["clean"][i] for c in done) for i in range(2)],
        "posted": [sum(c["posted"][i] for c in done) for i in range(2)],
        "matched": common,
        "overlap": None if overlap is None else round(overlap, 3),
        "steps": [dict(s) for s in steps],
        "tokens": sum(r.get("tokens", 0) for c in compared for r in c["reviews"]),
        "seconds": sum(r["seconds"] for c in compared for r in c["reviews"]),
        "summary": (
            f"{flipped['flipped']} of {len(done)} heads flip between clean and not clean on a "
            f"rerun; {common} of {union} distinct posted findings were posted by both reviews."
        ),
    }


def done(out: Path, drawn: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Returns the heads an earlier run already wrote to `out`, so a stopped run goes on from
    them. It raises `errors.Error` when that run drew its heads otherwise than `drawn` says, since
    the heads of two draws are no one sample."""
    kept = disk.read(out, {}) if out.is_file() else {}
    if (before := kept.get("drawn", drawn)) != drawn:
        raise errors.Error(
            f"{out} holds heads drawn by {before}: go on with those, or write to another file"
        )
    return list(kept.get("heads", []))


def named(given: Mapping[str, Any]) -> tuple[str, int, str]:
    return given["repo"], given["number"], given["head"]


def run(
    ctx: Context, chosen: Sequence[Head], out: Path, *, drawn: Mapping[str, Any]
) -> dict[str, Any]:
    """Reviews each head twice, writing to `out` after each head what was found so far, with
    `drawn`, how the heads were drawn. The heads `out` already holds are kept and not reviewed
    again."""
    compared = done(out, drawn)
    found: dict[str, Any] = {"drawn": dict(drawn), "heads": compared, "summary": report(compared)}
    held = {named(c) for c in compared}
    for given in chosen:
        if named(given) in held:
            continue
        reviews = [review(ctx, given), review(ctx, given)]
        compared.append({**given, **compare(*reviews), "reviews": reviews})
        found["summary"] = report(compared)
        disk.write(out, found)
    return found
