"""A fixed sample of the findings the review chain dropped for good, judged again by the blind
judge of `review.recheck`, for `oakagent rejudge`, so the share of drops a judge finds real can be
read per step. Findings whose comments their authors acted on are judged beside them as a control,
since a judge's confirmations mean little without its rate on findings likely to be real. Some
people resolve a thread without acting on it, and every control finding survived the whole chain,
so the control is a rough and easier comparison.

It reads the runs of a service home and writes only under a folder of its own. It builds no GitHub
client, so it posts nothing, and the service home is left as it was."""

import collections
import datetime as dt
import random
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from oakagent import prompts
from oakagent.basis import clock, disk, errors, log, stats, store
from oakagent.config import Config
from oakagent.findings import Verdict
from oakagent.review import recheck
from oakagent.runtimes import traced

# The shape `rejudge --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
# The findings drawn from those each step dropped for good, in the chain's order.
SIZES = {"curator": 15, "challenger": 10, "verify": 10, "crosscheck": 10, "final": 8}
# The findings drawn from those posted whose authors acted on the comment.
CONTROL = 10
CONTROLLED = "control"
ACTED = frozenset({"resolved", "ack"})
SAMPLE = "sample.json"
VERDICTS = "verdicts.jsonl"

__all__ = ["SCHEMA_VERSION", "begin", "judge", "report", "sample", "summary"]


class Judging(Protocol):
    """What the blind judge runs on: `basis.stage.Agent`, or a stand-in."""

    def run(
        self,
        inputs: Path,
        stage: str,
        prompt: str,
        validate: Any,
        *,
        with_references: bool = True,
        schema: str | None = None,
    ) -> tuple[Any, Path]: ...


def sample(
    home: Path,
    since: dt.datetime,
    *,
    seed: int,
    sizes: Mapping[str, int] = SIZES,
    control: int = CONTROL,
) -> list[dict[str, str]]:
    """Draws, from the newest run of each head reviewed since `since`, up to `sizes[step]` of the
    findings each step dropped for good and `control` of those posted that their authors acted
    on. The same runs and `seed` draw the same findings. Each is named by its run, relative to
    `home`, and its id."""
    read = traced.outcomes(home)
    pools: dict[str, list[dict[str, str]]] = collections.defaultdict(list)
    for _, root, _ in sorted(traced.latest(home, since).values()):
        run = str(root.relative_to(home))
        for trail in traced.followed(root, read):
            if trail["posted"] and trail["outcome"] in ACTED:
                pools[CONTROLLED].append({"run": run, "id": trail["id"], "step": CONTROLLED})
            elif not trail["posted"] and (dropped := trail["dropped"]) is not None:
                step = str(dropped.get("step"))
                pools[step].append({"run": run, "id": trail["id"], "step": step})
    drawn = random.Random(seed)
    picked = []
    for step, size in [*sizes.items(), (CONTROLLED, control)]:
        pool = sorted(pools.get(step, []), key=lambda p: (p["run"], p["id"]))
        picked += drawn.sample(pool, min(size, len(pool)))
    return sorted(picked, key=lambda p: (p["run"], p["id"]))


def begin(
    home: Path,
    into: Path,
    since: dt.datetime,
    *,
    seed: int,
    sizes: Mapping[str, int] = SIZES,
    control: int = CONTROL,
) -> list[dict[str, str]]:
    """Returns the sample kept under `into`, drawing it first when there is none. A sample once
    drawn stays, so every judging adds to the same one."""
    path = into / SAMPLE
    kept = disk.read(path, None)
    if isinstance(kept, dict) and isinstance(kept.get("picks"), list):
        return kept["picks"]
    picks = sample(home, since, seed=seed, sizes=sizes, control=control)
    disk.write(
        path,
        {
            "since": since.isoformat(),
            "seed": seed,
            "sizes": dict(sizes),
            "control": control,
            "picks": picks,
        },
    )
    return picks


def shown(root: Path, found: str) -> dict[str, Any] | None:
    """Returns the finding `found` of the run at `root` as the last step that held it was given,
    with only what the blind judge reads."""
    held = [
        item
        for name in ("candidates", "curator", "challenger")
        for item in traced.records(traced.record(root / f"{name}.json"), "post") or []
    ]
    for name, _ in traced.JUDGES:
        held += traced.offer(root, name) or []
    held += traced.records(traced.record(root / "final.json"), "post") or []
    last = None
    for item in held:
        if item.get("id") == found:
            last = item
    return {k: v for k, v in last.items() if k in recheck.SHOWN} if last else None


def judge(home: Path, into: Path, agent: Judging, *, bot: str, runs: int) -> int:
    """Has the blind judge read the findings of up to `runs` runs of the sample not judged yet, at
    most `recheck.MOST` a session, each session given only the findings, the run's diff and its
    tree. Each verdict is kept as it comes, so a judging stopped halfway goes on where it was.
    Returns how many findings it judged."""
    picks = disk.read(into / SAMPLE, {}).get("picks", [])
    kept = store.DiskLog(into / VERDICTS)
    done = {(v.get("run"), v.get("id")) for v in kept.records()}
    pending: dict[str, list[dict[str, str]]] = {}
    for pick in picks:
        if (pick["run"], pick["id"]) not in done:
            pending.setdefault(pick["run"], []).append(pick)
    judged = 0
    for run, waiting in list(pending.items())[:runs]:
        root = home / run
        manifest = traced.record(root / "manifest.json")
        repo = traced.inner(manifest, "snapshot").get("repo")
        if not (root / "head").is_dir() or not (root / "diff.patch").is_file():
            log.info(f"{run} keeps no tree or diff; its findings stay unjudged")
            continue
        for at in range(0, len(waiting), recheck.MOST):
            chunk = waiting[at : at + recheck.MOST]
            found = {p["id"]: shown(root, p["id"]) for p in chunk}
            given = [f for f in found.values() if f is not None]
            if not given:
                continue
            inputs = into / "stages" / store.uuid7() / "input"
            shutil.copytree(root / "head", inputs / "repo")
            shutil.copyfile(root / "diff.patch", inputs / "diff.patch")
            disk.write(inputs / "meta.json", {"repo": repo})
            disk.write(inputs / "findings.json", given)
            try:
                value, _ = agent.run(
                    inputs,
                    recheck.STAGE,
                    prompts.message(recheck.STAGE, bot=bot),
                    recheck.validator(f["id"] for f in given),
                    with_references=False,
                    schema=recheck.STAGE,
                )
            except errors.OPERATIONAL as error:
                log.info(
                    f"the blind judge did not run on {run}; its findings stay unjudged: {error}"
                )
                continue
            steps = {p["id"]: p["step"] for p in chunk}
            for verdict in value.get("verdicts", []):
                kept.append(
                    {
                        "at": clock.now(),
                        "run": run,
                        "id": verdict["id"],
                        "step": steps.get(verdict["id"]),
                        "verdict": verdict.get("verdict"),
                        "reason": verdict.get("reason"),
                        "evidence": verdict.get("evidence"),
                    }
                )
                judged += 1
    return judged


def report(into: Path) -> dict[str, Any]:
    """Counts, for each step of the sample in the chain's order and then the control, the findings
    drawn, those judged, those the judge confirmed and those it left open, with the interval over
    pull requests of the share confirmed. With no sample under `into`, there is no step and
    `since` is None."""
    drawn = disk.read(into / SAMPLE, {})
    picks = drawn.get("picks", [])
    verdicts = {(v.get("run"), v.get("id")): v for v in store.DiskLog(into / VERDICTS).records()}
    order = [s for s in (*SIZES, CONTROLLED) if any(p["step"] == s for p in picks)]
    order += sorted({p["step"] for p in picks} - set(order))
    steps = []
    for step in order:
        mine = [p for p in picks if p["step"] == step]
        read = [verdicts[(p["run"], p["id"])] for p in mine if (p["run"], p["id"]) in verdicts]
        units: dict[str, list[int]] = {}
        for v in read:
            real = v.get("verdict") == Verdict.CONFIRMED.value
            stats.tally(units, str(Path(v["run"]).parent), real)
        steps.append(
            {
                "step": step,
                "sampled": len(mine),
                "judged": len(read),
                "confirmed": sum(v.get("verdict") == Verdict.CONFIRMED.value for v in read),
                "open": sum(v.get("verdict") == Verdict.INCONCLUSIVE.value for v in read),
                "interval": stats.clustered([(k, n) for k, n in units.values()]),
            }
        )
    return {
        "level": stats.LEVEL,
        "since": drawn.get("since"),
        "seed": drawn.get("seed"),
        "steps": steps,
    }


def agent(into: Path, settings: Config) -> Judging:
    """Returns the agent the judge runs on, as the service builds it, but with its state, logs and
    stage folders under `into`."""
    from oakagent.runtimes import daemon

    into.mkdir(parents=True, exist_ok=True)
    held = store.Disk(into / "state")
    deadline = clock.Deadline(settings.tick.run_timeout_secs)
    return daemon._agent(into, settings, held, deadline)


def summary(found: dict[str, Any]) -> str:
    """Writes `report` for a person: a line per step."""
    if found["since"] is None:
        return "no sample drawn yet"
    lines = [f"sample since {found['since']}, seed {found['seed']}, {found['level']:.0%} intervals"]
    for s in found["steps"]:
        span = "no interval"
        if s["interval"]:
            span = " to ".join(map(stats.percent, s["interval"]))
        lines.append(
            f"{s['step']}: {s['confirmed']} confirmed of {s['judged']} judged, {span}"
            f" ({s['open']} open), {s['sampled']} drawn"
        )
    return traced.printable(lines)
