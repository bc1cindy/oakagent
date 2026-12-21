"""The review chain's yield over the last days, for `oakagent quality`: the findings each step
kept, how often the crosscheck vetoed one, the runs the posted ACKs stood on and the model behind
each configured alias.

Only counts and model names leave here, never a finding's words. It reads the run folders and the
ACK record and writes nothing.
"""

import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import disk
from oakagent.checks import acks
from oakagent.config import Config
from oakagent.runtimes import reviewed, traced

# The shape `quality --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
DAY = 86400
# Each step of a run's chain, under the name the funnel gives it.
FUNNEL = {
    "samples": "candidates",
    "curator": "curator",
    "challenger": "challenger",
    "verify": "verify",
    "crosscheck": "crosscheck",
    "final": "final",
}


def report(home: Path, settings: Config, days: int, now: float | None = None) -> dict[str, Any]:
    """Counts, over the review runs whose final record is from the last `days`, the findings each
    step kept, the crosscheck's vetoes, and the ACKs posted in that time by the candidates of their
    run. The final review is what a run would post, whether or not it was. A step no run recorded
    counts as None."""
    since = (time.time() if now is None else now) - days * DAY
    roots = list(finished(home / "runs", since))
    funnel: dict[str, int | None] = dict.fromkeys(FUNNEL.values())
    seen: int | None = None
    vetoed: int | None = None
    for root in roots:
        for step in traced.chain(root):
            name = FUNNEL.get(step["step"])
            if name:
                funnel[name] = (funnel[name] or 0) + step["out"]
            if step["step"] == "crosscheck" and step["in"] is not None:
                seen = (seen or 0) + step["in"]
                vetoed = (vetoed or 0) + step["in"] - step["out"]
    return {
        "days": days,
        "runs": len(roots),
        "funnel": funnel,
        "crosscheck": {"seen": seen, "vetoed": vetoed},
        "acks": acked(home / "state", since),
        "models": models(settings, roots),
    }


def finished(runs: Path, since: float) -> Iterator[Path]:
    """Yields each review run folder whose final record was written at `since` or later."""
    for root in runs.glob("*/*"):
        final = root / "final.json"
        try:
            recent = final.stat().st_mtime >= since
        except OSError:
            continue
        if recent and traced.records(traced.record(final), "post") is not None:
            yield root


def acked(state: Path, since: float) -> dict[str, int]:
    """Counts the ACKs posted since `since`, rebase edits included, and splits them by their run:
    one whose samples found nothing (`no_candidates`), one whose candidates were all dropped
    (`set_aside`). An ACK whose run is gone is in neither."""
    record: dict[str, Any] = disk.read(state / f"{acks.DOCUMENT}.json", {})
    counts = {"posted": 0, "no_candidates": 0, "set_aside": 0}
    for ack in record.values():
        for this in [ack, *ack.get("history", [])]:
            if not this.get("posted") or reviewed.moment(this.get("at")) < since:
                continue
            counts["posted"] += 1
            run = this.get("run")
            held = traced.record(Path(run) / "candidates.json") if run else {}
            sampled = traced.records(held, "post")
            if sampled is not None:
                counts["set_aside" if sampled else "no_candidates"] += 1
    return counts


def models(settings: Config, roots: list[Path]) -> dict[str, Any]:
    """Maps each model alias the configuration names to its real name, from `models.names` or else
    from the attempts of `roots`, None when neither knows it."""
    configured = settings.models
    aliases = [configured.review, configured.verify, *configured.stages.values(), *configured.names]
    recorded = dict(named(roots))
    return {alias: configured.names.get(alias) or recorded.get(alias) for alias in aliases}


def named(roots: list[Path]) -> Iterator[tuple[str, str]]:
    """Yields the model each attempt asked for and the name it recorded, where they differ."""
    for root in roots:
        for path in root.glob("stages/*/attempt-*/execution.json"):
            execution: Mapping[str, Any] = traced.record(path)
            model, name = execution.get("model"), execution.get("name")
            if isinstance(model, str) and isinstance(name, str) and name != model:
                yield model, name


def summary(found: Mapping[str, Any]) -> str:
    """Writes the report for a person: the funnel, the vetoes, the ACKs and the models."""
    funnel = " -> ".join(f"{k} {v}" for k, v in found["funnel"].items())
    crossed, given = found["crosscheck"], found["acks"]
    lines = [
        f"{found['runs']} review runs in {found['days']} days",
        funnel,
        f"crosscheck vetoed {crossed['vetoed']} of {crossed['seen']}",
        f"ACKs posted {given['posted']}: {given['no_candidates']} with no candidate, "
        f"{given['set_aside']} with every candidate set aside",
        *(f"{alias} = {name}" for alias, name in found["models"].items()),
    ]
    return "\n".join(lines)
