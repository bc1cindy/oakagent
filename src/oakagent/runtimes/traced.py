"""A pull request's review runs, for `oakagent runs`; one run's chain of steps and its stage
attempts, for `run`; one attempt's tool calls, for `attempt`.

Like `pr`, these hold the findings' and the agents' words, for the home's owner to read. A path
given resolves inside the home's `runs/` or is refused. A file an agent could have replaced is
read only when it is a plain file of its own. A log is read a line at a time and only the printed
part is kept, so a damaged line is passed over.
"""

import collections
import contextlib
import datetime as dt
import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent import signature
from oakagent.basis import disk, errors, stage
from oakagent.feedback.labels import DecidedBy, Outcome
from oakagent.review import defer, gate, repro, rewrite, salvage
from oakagent.review.run import folder
from oakagent.runtimes import logs, pull

# The shape `runs`, `run` and `attempt --json` print; see `cli._show`.
SCHEMA_VERSION = 1
# How many characters of each field a reader gets.
PROMPT = 2000
INPUT = 300
OUTPUT = 2000
TEXT = 4000
FINDING = 300
FAILURE = 2000
# The steps after the samples that judge findings one by one: each record's verdicts decide them.
JUDGES = (("verify", gate.Gate.PRIMARY), ("crosscheck", gate.Gate.CROSSCHECK))
# The outcome read of each posted comment, as the feedback check labels it.
LABELS = Path("state/eval/auto-labels.json")
# A posted finding whose comment has no outcome read yet.
UNREAD = "unread"
# A posted finding whose comment went in the review's body, on no line, so no line's label reads it.
BODY = "in-review-body"
# A finding the run chose to post that none of its publications carried.
UNPUBLISHED = "not-published"
# A drop its step gave no cause for.
UNSTATED = "unstated"
# A recipe is shown by its first characters.
RECIPE_SHOWN = 12


def listing(home: Path, repo: str, number: int, limit: int) -> dict[str, Any]:
    """Lists the `limit` newest runs of `repo`#`number`."""
    parent = home / "runs" / folder(repo, number)
    found = (
        [brief(home, root) for root in parent.iterdir() if root.is_dir()] if parent.is_dir() else []
    )
    found.sort(key=lambda run: (run["created_at"] or "", run["run"]), reverse=True)
    return {"runs": found[:limit]}


def brief(home: Path, root: Path) -> dict[str, Any]:
    """Sums up a run: its head, start, the findings it posted and set aside, and whether it
    failed."""
    manifest = record(root / "manifest.json")
    final = record(root / "final.json")
    posted, suppressed = (records(final, key) for key in ("post", "suppressed"))
    staged = root / "stages"
    return {
        "run": shown(home, root),
        "head": (manifest.get("snapshot") or {}).get("head"),
        "created_at": manifest.get("created_at"),
        "posted": None if posted is None else len(posted),
        "suppressed": None if suppressed is None else len(suppressed),
        "failed": (root / "failure.json").exists(),
        "stages": sum(p.is_dir() for p in staged.iterdir()) if staged.is_dir() else 0,
    }


def run(home: Path, given: str) -> dict[str, Any]:
    """Shows the run at `given`: its chain of steps, every stage attempt and the final result."""
    root = inside(home, given)
    manifest = record(root / "manifest.json")
    snapshot = manifest.get("snapshot") or {}
    final = record(root / "final.json")
    return {
        "run": shown(home, root),
        "repo": snapshot.get("repo"),
        "number": snapshot.get("number"),
        "head": snapshot.get("head"),
        "created_at": manifest.get("created_at"),
        "recipe": manifest.get("recipe"),
        "chain": chain(root),
        "flow": followed(root, outcomes(home, early=True)),
        "stages": stages(home, root / "stages"),
        "final": None
        if not final
        else {
            "post": [
                {key: finding.get(key) for key in ("id", "title", "path", "line")}
                for finding in records(final, "post") or []
            ],
            "suppressed": [
                {
                    "id": item.get("id"),
                    "finding": clip(item.get("finding") or item.get("title"), FINDING),
                    "reason": item.get("reason"),
                    "cause": item.get("cause"),
                }
                for item in records(final, "suppressed") or []
            ],
        },
    }


def chain(root: Path) -> list[dict[str, Any]]:
    """Counts the findings each recorded step of the run took in and kept."""
    found: list[dict[str, Any]] = []
    if (sampled := records(record(root / "candidates.json"), "post")) is not None:
        found.append({"step": "samples", "out": len(sampled)})
    for name in ("curator", "challenger"):
        if (kept := records(record(root / f"{name}.json"), "post")) is not None:
            found.append({"step": name, "in": given(root, name), "out": len(kept)})
    for name, judged in JUDGES:
        verdicts = records(record(root / f"{name}.json"), "verdicts")
        if verdicts is not None:
            offered = {c.get("id"): c for c in offer(root, name) or []}
            passed = sum(
                isinstance(
                    gate.decide(offered.get(v.get("id"), {}), gate.read(v), gate=judged), gate.Post
                )
                for v in verdicts
            )
            found.append({"step": name, "in": given(root, name), "out": passed})
    final = records(record(root / "final.json"), "post")
    if (root / "stages" / "rewrite").is_dir():
        # A rewording keeps its finding's id, so the reworded ids in the final result came through.
        reworded = {c.get("id") for c in offer(root, "rewrite") or []}
        out = sum(c.get("id") in reworded for c in final or [])
        found.append({"step": "rewrite", "in": given(root, "rewrite"), "out": out})
    if final is not None:
        found.append({"step": "final", "out": len(final)})
    return found


Trails = dict[str, dict[str, Any]]


def _trail(finding: Mapping[str, Any], source: str) -> dict[str, Any]:
    """Returns the trail of `finding` as it comes from `source`, before any step."""
    return {
        "id": finding["id"],
        "title": clip(finding.get("title"), FINDING),
        "from": source,
        "samples": [],
        "reached": [],
        "posted": False,
        "dropped": None,
        "reworded": None,
    }


def _drop(trail: dict[str, Any], step: str, cause: Any, reason: Any) -> None:
    trail["dropped"] = {"step": step, "cause": cause, "reason": reason}


def _checked(root: Path, record_name: str) -> set[Any]:
    """Returns the ids of the findings the record of a judge has a verdict on."""
    return {v.get("id") for v in records(record(root / f"{record_name}.json"), "verdicts") or []}


def _curated(root: Path, trails: Trails, alive: list[str]) -> list[str]:
    """Follows the findings `alive` through the curator and the challenger. Returns those left."""
    for name in ("curator", "challenger"):
        result = record(root / f"{name}.json")
        if (kept := records(result, "post")) is None:
            continue
        keep = {c.get("id") for c in kept}
        why = {s.get("id"): s for s in records(result, "suppressed") or [] if s.get("id")}
        # A kept finding carries the samples of the duplicates merged into it.
        for c in kept:
            if c.get("id") in trails and isinstance(c.get("samples"), list):
                trails[c["id"]]["samples"] = c["samples"]
        for found in alive:
            trails[found]["reached"].append(name)
            if found not in keep:
                aside = why.get(found, {})
                _drop(
                    trails[found],
                    name,
                    aside.get("cause") or aside.get("code"),
                    aside.get("reason"),
                )
        alive = [found for found in alive if found in keep]
    return alive


def _weighed(root: Path, trails: Trails, alive: list[str]) -> None:
    """Follows the findings through the judges, which leave in `alive` those they keep."""
    for name, judged in JUDGES:
        verdicts = records(record(root / f"{name}.json"), "verdicts")
        if verdicts is None:
            continue
        offered = {c.get("id"): c for c in offer(root, name) or []}
        said = {v.get("id"): v for v in verdicts}
        for found in [f for f in alive if f in offered]:
            trails[found]["reached"].append(name)
            verdict = gate.read(said[found]) if found in said else None
            decision = gate.decide(offered[found], verdict, gate=judged)
            if isinstance(decision, gate.Drop):
                _drop(trails[found], name, decision.cause.value, decision.reason)
                alive.remove(found)


def _reworded(root: Path, trails: Trails, alive: list[str]) -> None:
    """Brings back to `alive` each finding a judge dropped for its wording, under the same id,
    after the judges checked the new wording in each round's records."""
    rechecks = {
        name: set().union(*(_checked(root, name + suffix) for suffix in rewrite.ROUNDS))
        for name, _ in JUDGES
    }
    for c in offer(root, "rewrite") or []:
        if isinstance(found := c.get("id"), str) and found in trails:
            trails[found]["reached"].append("rewrite")
            trails[found]["reworded"] = {
                "at": (trails[found]["dropped"] or {}).get("step"),
                "rechecked": [name for name, _ in JUDGES if found in rechecks[name]],
            }
            trails[found]["dropped"] = None
            alive.append(found)


def _finished(root: Path, trails: Trails, alive: list[str]) -> None:
    """Follows the findings into the final result, which posts or drops each."""
    final = record(root / "final.json")
    if (posted := records(final, "post")) is None:
        return
    why = {s.get("id"): s for s in records(final, "suppressed") or [] if s.get("id")}
    out = {c.get("id") for c in posted}
    # A judge asked again may keep a finding it dropped, so what the final result posts stands.
    for found in [f for f in trails if f in out and f not in alive]:
        again = {name: _checked(root, name + salvage.SUFFIX) for name, _ in JUDGES}
        reached = trails[found]["reached"]
        reached += [name for name in again if found in again[name] and name not in reached]
        trails[found]["dropped"] = None
        alive.append(found)
    for found in alive:
        trails[found]["reached"].append("final")
        if found in out:
            trails[found]["posted"] = True
        else:
            aside = why.get(found, {})
            _drop(trails[found], "final", aside.get("cause"), aside.get("reason"))
    for c in posted:
        if isinstance(found := c.get("id"), str) and found not in trails:
            trails[found] = _trail(c, "guard") | {"reached": ["final"], "posted": True}


def flow(root: Path) -> list[dict[str, Any]]:
    """Follows each finding of the run through the steps it reached: where it came from, the
    samples that made it or a duplicate merged into it, and the step that posted or dropped it,
    with the cause and reason. A reworded finding names the judge that dropped it for its wording
    and the judges that checked the new wording again. The steps are those of `chain`, in its
    order. A finding the final result posts that no sample made comes from the guard, which
    posted after the agents in runs from before it stopped posting."""
    trails = {
        c["id"]: _trail(c, "samples") | {"samples": c.get("samples") or [], "reached": ["samples"]}
        for c in records(record(root / "candidates.json"), "post") or []
        if isinstance(c.get("id"), str)
    }
    alive = _curated(root, trails, list(trails))
    _weighed(root, trails, alive)
    _reworded(root, trails, alive)
    _finished(root, trails, alive)
    return list(trails.values())


# The labels' outcome of each posted comment, None before any reading, by its review and file,
# then by the line it is on now.
Labeled = dict[tuple[str, str], dict[int, str | None]]


def outcome(entry: Mapping[str, Any]) -> str | None:
    """Returns the outcome a label holds, None before any reading. While the pull request is open,
    a label without a signal takes what the answers so far say, which can still change. A finding
    the harness read as fixed is resolved, unless a person objected to it."""
    held = entry.get("outcome")
    if entry.get("outcome_src") != DecidedBy.HUMAN:
        if held == Outcome.NO_SIGNAL:
            held = inner(entry, "settled").get("outcome") or held
        body = inner(entry, "comment").get("body")
        if held != Outcome.PUSHBACK and isinstance(body, str) and repro.FIXED.match(body):
            held = Outcome.RESOLVED.value
    return held if isinstance(held, str) else None


def outcomes(home: Path, *, early: bool = False) -> Labeled:
    """Returns the outcome read of each posted comment the home's labels hold, None before any
    reading, by the comment's review and file, then by the line it is on now. With `early`, each is
    read as `outcome` reads it."""
    found: Labeled = {}
    for entry in record(home / LABELS).values():
        if not isinstance(entry, dict) or not isinstance(line := entry.get("line"), int):
            continue
        held = outcome(entry) if early else entry.get("outcome")
        on = found.setdefault((str(entry.get("review_id")), str(entry.get("path"))), {})
        on[line] = held if isinstance(held, str) else None
    return found


def paired(labeled: Mapping[int, Any], lines: Iterable[int]) -> dict[int, int]:
    """Returns, for each of `lines` a review posted comments on in one file, the line of `labeled`
    that holds its label: the same line when one does, else the lines left over in order, since a
    push that moves the comments of a file keeps their order. A line left without a label is
    absent."""
    lines = sorted(set(lines))
    found = {line: line for line in lines if line in labeled}
    left = sorted(set(labeled) - set(found))
    found |= dict(zip([line for line in lines if line not in found], left, strict=False))
    return found


def followed(root: Path, read: Labeled) -> list[dict[str, Any]]:
    """Returns the run's `flow`, each posted trail with the outcome `read` of the comment that
    posted its finding: `UNREAD` before any reading, `BODY` for a comment on no line, and
    `UNPUBLISHED` when no publication carried it. The run's publications name the finding each
    comment carried."""
    carried: dict[str, str] = {}
    for path in sorted((root / "publications").glob("*.json")):
        published = record(path)
        review = str(published.get("review_id"))
        for c in records(published, "comments") or []:
            if isinstance(found := c.get("id"), str):
                carried[found] = UNREAD if isinstance(c.get("line"), int) else BODY
        posted = [
            c
            for c in records(published, "comments") or []
            if isinstance(c.get("line"), int) and isinstance(c.get("id"), str)
        ]
        for file in {str(c.get("path")) for c in posted}:
            labeled = read.get((review, file), {})
            here = [c for c in posted if str(c.get("path")) == file]
            on = paired(labeled, [c["line"] for c in here])
            for c in here:
                if c["line"] in on and (held := labeled[on[c["line"]]]) is not None:
                    carried[c["id"]] = held
    return [
        t | {"outcome": carried.get(t["id"], UNPUBLISHED) if t["posted"] else None}
        for t in flow(root)
    ]


# A head by repository, pull request and commit; a run by when it began, its folder and its recipe.
Head = tuple[Any, Any, Any]
Begun = tuple[str, Path, str]


def begun(home: Path, since: dt.datetime, repo: str | None = None) -> Iterator[tuple[Head, Begun]]:
    """Yields each run kept that began at or after `since` and sampled findings, of `repo` or of
    every repository, with the head it reviewed."""
    for root in sorted((home / "runs").glob("*/*")):
        manifest = record(root / "manifest.json")
        snapshot = inner(manifest, "snapshot")
        created = manifest.get("created_at")
        if not isinstance(created, str) or not (root / "candidates.json").is_file():
            continue
        with contextlib.suppress(ValueError):
            if dt.datetime.fromisoformat(created) < since:
                continue
        if repo is not None and snapshot.get("repo") != repo:
            continue
        head = (snapshot.get("repo"), snapshot.get("number"), snapshot.get("head"))
        recipe = manifest.get("recipe")
        yield head, (created, root, recipe if isinstance(recipe, str) else "")


def latest(home: Path, since: dt.datetime, repo: str | None = None) -> dict[Head, Begun]:
    """Returns the newest of the runs `begun` yields for each head."""
    newest: dict[Head, Begun] = {}
    for head, run in begun(home, since, repo):
        if head not in newest or run[0] > newest[head][0]:
            newest[head] = run
    return newest


def keyed(home: Path, since: dt.datetime, repo: str | None = None) -> dict[str, Mapping[str, Any]]:
    """Returns the label of each comment posted on a line at or after `since`, on `repo` or on
    every repository, by the label's key."""
    found: dict[str, Mapping[str, Any]] = {}
    for key, entry in record(home / LABELS).items():
        where, _, id = key.rpartition(":c")
        if not id.isdigit() or repo not in (None, where.partition("#")[0]):
            continue
        with contextlib.suppress(KeyError, TypeError, ValueError):
            if dt.datetime.fromisoformat(inner(entry, "comment")["created_at"]) >= since:
                found[key] = entry
    return found


def commented(
    home: Path, since: dt.datetime, repo: str | None = None
) -> dict[int, Mapping[str, Any]]:
    """Returns the labels `keyed` does, by the comment's id."""
    return {int(key.rpartition(":c")[2]): v for key, v in keyed(home, since, repo).items()}


def titled(body: Any) -> str:
    """Returns the first line of a posted comment, without the status a later check wrote above it
    or its bold marks."""
    lines = repro.unstated(body if isinstance(body, str) else None).strip().splitlines()
    return clip(lines[0].strip("* "), FINDING) or "" if lines else ""


def flows(home: Path, since: dt.datetime, repo: str | None, examples: int) -> dict[str, Any]:
    """Sums the flows of the runs kept that began at or after `since`, of `repo` or of every
    repository: how many findings reached each step, the causes that dropped them, how many were
    posted and the outcome read of each, with up to `examples` findings of each drop and outcome. A
    finding no publication carried counts as dropped at the final step. A finding a step dropped and
    the harness posted on its own afterwards counts as dropped, as posted, and in `later`. `apart`
    counts the other comments posted on lines since then, such as those of a run whose folder is
    gone, so with those counted here they make up every comment. The steps are in the order of each
    run's `chain`."""
    summed = sorted((run for _, run in begun(home, since, repo)), key=lambda run: run[:2])
    repos: set[str] = set()
    labels = commented(home, since, repo)
    later = 0
    read = outcomes(home, early=True)
    order: list[str] = []
    reached: collections.Counter[str] = collections.Counter()
    dropped: dict[str, dict[str, list[dict[str, Any]]]] = {}
    posted: dict[str, list[dict[str, Any]]] = {}
    joined = 0
    # Each recipe's runs, from the first one summed, with the findings that reached each step and
    # the step that dropped each finding it did not post.
    by_recipe: dict[str, dict[str, Any]] = {}
    for created, root, recipe in summed:
        repos.add(str(inner(record(root / "manifest.json"), "snapshot").get("repo")))
        apart = (
            by_recipe.setdefault(
                recipe,
                {
                    "since": created,
                    "runs": 0,
                    "reached": collections.Counter(),
                    "dropped": collections.Counter(),
                    "posted": 0,
                },
            )
            if recipe
            else None
        )
        if apart is not None:
            apart["runs"] += 1
        steps = [link["step"] for link in chain(root)]
        for at, step in enumerate(steps):
            if step not in order:
                before = [s for s in steps[:at] if s in order]
                order.insert(order.index(before[-1]) + 1 if before else 0, step)
        run = shown(home, root)
        for trail in followed(root, read):
            if trail["outcome"] == UNPUBLISHED:
                trail |= {"posted": False, "dropped": {"step": "final", "cause": UNPUBLISHED}}
            joined += trail["from"] != "samples"
            reached.update(trail["reached"])
            if apart is not None:
                apart["reached"].update(trail["reached"])
                apart["posted"] += bool(trail["posted"])
                if not trail["posted"] and trail["dropped"] is not None:
                    apart["dropped"][trail["dropped"]["step"]] += 1
            brief = {"run": run, "id": trail["id"], "title": trail["title"]}
            if trail["posted"]:
                posted.setdefault(trail["outcome"] or UNREAD, []).append(brief)
            elif (drop := trail["dropped"]) is not None:
                cause = drop.get("cause") or UNSTATED
                dropped.setdefault(drop["step"], {}).setdefault(str(cause), []).append(brief)

        for finding in defer.posted(root):
            later += 1
            if apart is not None:
                apart["posted"] += 1
            on_line = "#discussion" in str(finding["url"])
            read_as = outcome(labels.get(finding["comment_id"], {})) or (
                UNREAD if on_line else BODY
            )
            brief = {"run": run, "id": finding["id"], "title": clip(finding.get("title"), FINDING)}
            posted.setdefault(read_as, []).append(brief)

    on_lines = sum(len(briefs) for name, briefs in posted.items() if name != BODY)

    def counted(found: Mapping[str, list[dict[str, Any]]], name: str) -> list[dict[str, Any]]:
        most = sorted(found.items(), key=lambda item: (-len(item[1]), item[0]))
        return [{name: k, "count": len(v), "examples": v[:examples]} for k, v in most]

    for step in reached:
        if step not in order:
            order.append(step)
    return {
        "since": since.isoformat(),
        "repo": repo,
        "runs": len(summed),
        "repos": sorted(repos),
        "order": order,
        "steps": [
            {"step": s, "reached": reached[s], "dropped": counted(dropped.get(s, {}), "cause")}
            for s in order
        ],
        "joined": joined,
        "later": later,
        "apart": max(0, len(labels) - on_lines),
        "recipes": [
            {
                "recipe": recipe[:RECIPE_SHOWN],
                "since": apart["since"],
                "runs": apart["runs"],
                "reached": {s: apart["reached"][s] for s in order if apart["reached"][s]},
                "dropped_at": {s: apart["dropped"][s] for s in order if apart["dropped"][s]},
                "posted": apart["posted"],
            }
            for recipe, apart in by_recipe.items()
        ],
        "posted": {
            "count": sum(len(v) for v in posted.values()),
            "outcomes": counted(posted, "outcome"),
        },
    }


def offer(root: Path, name: str) -> list[dict[str, Any]] | None:
    """Reads the findings the stage `name` was given from its input folder."""
    value = loaded(root / "stages" / name / "input" / "candidates.json")
    return records({"post": value} if isinstance(value, list) else value, "post")


def given(root: Path, name: str) -> int | None:
    """Returns how many findings the stage `name` was given, or None when its input holds no list of
    them."""
    offered = offer(root, name)
    return None if offered is None else len(offered)


def stages(home: Path, root: Path) -> list[dict[str, Any]]:
    """Lists each stage folder's attempts in order. A checker's turn counts as one attempt, logged
    in the stage folder itself."""
    found = []
    for named in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        tries = sorted(
            (p for p in named.glob("attempt-*") if p.is_dir() and number(p) is not None),
            key=lambda p: number(p) or 0,
        )
        attempts = [attempt_brief(home, p) for p in tries] + [
            checked(home, named, tool)
            for tool in pull.CHECKERS
            if (named / f"{tool}.log").is_file()
        ]
        found.append({"stage": named.name, "attempts": attempts})
    return found


def number(path: Path) -> int | None:
    """Returns the number of an `attempt-N` folder, or None for a folder of another name, which is
    no attempt."""
    tail = path.name.removeprefix("attempt-")
    return int(tail) if tail.isdigit() else None


def attempt_brief(home: Path, root: Path) -> dict[str, Any]:
    """Sums up how an attempt ended, its model, time, context, tokens and tool calls."""
    execution, usage = record(root / "execution.json"), record(root / "context-usage.json")
    calls, first, last = 0, None, None
    for event in events(root / "agent.log"):
        if isinstance(at := event.get("timestamp"), int | float):
            first, last = first if first is not None else at, at
        calls += event.get("type") == "tool_use"
    counted = [usage[k] for k in pull.TOKENS if isinstance(usage.get(k), int)]
    return {
        "attempt": number(root),
        "path": shown(home, root),
        "outcome": stage.ended(root),
        "model": execution.get("name") or execution.get("model"),
        "seconds": None if first is None or last is None else round((last - first) / 1000),
        "peak_fraction": usage.get("peak_fraction"),
        "tokens": sum(counted) if counted else None,
        "last_step_reason": record(root / "runtime-summary.json").get("last_step_reason"),
        "failure": disk.peek(root / "failure.txt", FAILURE),
        "tools": calls if (root / "agent.log").is_file() else None,
    }


def checked(home: Path, root: Path, tool: str) -> dict[str, Any]:
    """Sums up a command-line checker's turn from the tokens its log reports."""
    counted = signature.used(tool, root / f"{tool}.log", None)
    tokens = [n for counts in counted.values() for n in counts.values()]
    return {
        "attempt": 1,
        "path": shown(home, root),
        "outcome": "ok" if tokens else "failed",
        "model": next(iter(counted), None),
        "seconds": None,
        "peak_fraction": None,
        "tokens": sum(tokens) if tokens else None,
        "last_step_reason": None,
        "failure": None,
        "tools": None,
    }


def attempt(home: Path, given: str, keep: int) -> dict[str, Any]:
    """Shows the attempt at `given`: its prompt, its last `keep` tool calls, its text and the
    hosts its proxy saw. A checker's turn has no calls, and its text is the end of its log."""
    root = inside(home, given)
    tools: collections.deque[dict[str, Any]] = collections.deque(maxlen=keep)
    text, calls = [], 0
    for event in events(root / "agent.log"):
        part = inner(event, "part")
        match event.get("type"):
            case "tool_use":
                tools.append(call(event, part))
                calls += 1
            case "text":
                text.append(clip(part.get("text"), TEXT))
    for tool in pull.CHECKERS:
        if logged := ending(root / f"{tool}.log", TEXT):
            text.append(logged)
    prompt = disk.peek(root / "prompt.txt", PROMPT * 4)
    return {
        "path": shown(home, root),
        "prompt": None if prompt is None else prompt[:PROMPT],
        "tools": list(tools),
        "text": text,
        "egress": egress(root.with_name(f"{root.name}.egress.jsonl")),
        "truncated": calls > keep,
    }


def call(event: dict[str, Any], part: dict[str, Any]) -> dict[str, Any]:
    """Cuts one tool call's input and output to the length a reader gets."""
    state = inner(part, "state")
    given, timed = inner(state, "input"), inner(state, "time")
    start, end = timed.get("start"), timed.get("end")
    command = given.get("command")
    stated = command if isinstance(command, str) else json.dumps(given, ensure_ascii=False)
    return {
        "at": moment(start if isinstance(start, int | float) else event.get("timestamp")),
        "tool": part.get("tool"),
        "input": clip(stated if given else None, INPUT),
        "output": clip(state.get("output"), OUTPUT),
        "seconds": round((end - start) / 1000, 3)
        if isinstance(start, int | float) and isinstance(end, int | float)
        else None,
    }


def egress(path: Path) -> list[dict[str, Any]]:
    """Lists each host the attempt's proxy was asked for, once as allowed and once as refused at
    most."""
    seen = {
        (event.get("target"), event.get("allowed")): None
        for event in events(path)
        if event.get("kind") == "connect"
    }
    return [{"target": target, "allowed": allowed} for target, allowed in seen]


def events(path: Path) -> Iterator[dict[str, Any]]:
    """Yields each JSON object of a JSON lines file a line at a time, passing over a line that
    does not parse."""
    stream = disk.under(path.parent, path.name)
    if stream is None:
        return
    with stream:
        for line in stream:
            with contextlib.suppress(ValueError, RecursionError):
                if isinstance(event := json.loads(line), dict):
                    yield event


def ending(path: Path, limit: int) -> str | None:
    """Reads the last `limit` characters of a text log, or returns `None` when there is none."""
    stream = disk.under(path.parent, path.name)
    if stream is None:
        return None
    with stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - limit * 4))
        return stream.read().decode(errors="replace")[-limit:]


def inside(home: Path, given: str) -> Path:
    """Resolves `given`, relative to the home or absolute, through every link, and refuses it
    unless it is a folder inside the home's `runs/`."""
    runs = (home / "runs").resolve()
    found = (home / given).resolve()
    if found == runs or not found.is_relative_to(runs) or not found.is_dir():
        raise errors.Error(f"{given} is not a folder inside {runs}")
    return found


def shown(home: Path, path: Path) -> str:
    """Names `path` as a reader passes it back: under `runs/`, relative to the home."""
    return f"runs/{path.resolve().relative_to((home / 'runs').resolve()).as_posix()}"


def loaded(path: Path) -> Any:
    """Reads the JSON in `path`, or returns `None` when it is missing, damaged or not a plain file
    of its own."""
    with contextlib.suppress(ValueError):
        return disk.load(path)
    return None


def record(path: Path) -> dict[str, Any]:
    """Reads the JSON object in `path`, empty for anything else."""
    value = loaded(path)
    return value if isinstance(value, dict) else {}


def records(value: Any, key: str) -> list[dict[str, Any]] | None:
    """Keeps the objects of the list under `key`, or returns `None` when there is no such list."""
    listed = value.get(key) if isinstance(value, dict) else None
    return [x for x in listed if isinstance(x, dict)] if isinstance(listed, list) else None


def inner(value: Mapping[str, Any], key: str) -> dict[str, Any]:
    """Returns the object under `key`, empty when the value there is missing or not an object, so
    damaged records read as empty."""
    found = value.get(key)
    return found if isinstance(found, dict) else {}


def clip(value: Any, limit: int) -> str | None:
    """Returns the first `limit` characters of a string, or None for any other value."""
    return value[:limit] if isinstance(value, str) else None


def moment(millis: Any) -> str | None:
    """Returns a Unix time in milliseconds as an ISO 8601 UTC timestamp, or None for anything but a
    number."""
    if not isinstance(millis, int | float):
        return None
    return dt.datetime.fromtimestamp(millis / 1000, dt.UTC).isoformat()


def summary(found: dict[str, Any]) -> str:
    """Writes `runs` for a person, a line per run."""
    lines = [
        f"{r['run']} {(r['head'] or '?')[:7]} {r['created_at']}: {r['posted']} posted, "
        f"{r['suppressed']} set aside, {r['stages']} stages{', failed' if r['failed'] else ''}"
        for r in found["runs"]
    ]
    return printable(lines) or "no runs"


def run_summary(found: dict[str, Any]) -> str:
    """Writes `run` for a person: the chain, then each attempt."""
    lines = [f"{found['repo']}#{found['number']} {(found['head'] or '?')[:7]} {found['run']}"]
    lines += [
        f"  {s['step']}: {s.get('in', '')}{' -> ' if 'in' in s else ''}{s['out']}"
        for s in found["chain"]
    ]
    for named in found["stages"]:
        for a in named["attempts"]:
            lines.append(
                f"  {named['stage']} {a['attempt']}: {a['outcome']}, {a['model']}, "
                f"{a['seconds']}s, {a['tools']} tools"
            )
    return printable(lines)


def flows_summary(found: dict[str, Any]) -> str:
    """Writes `flows` for a person: each step with how many findings reached it and were dropped
    there, then how many were posted and the outcomes read."""
    lines = [f"{found['runs']} runs of {', '.join(found['repos']) or 'no repository'}"]
    for step in found["steps"]:
        gone = sum(d["count"] for d in step["dropped"])
        lines.append(
            f"  {step['step']}: {step['reached']}"
            + (f", dropped {gone}" if step["step"] != "samples" else "")
        )
    outcomes = ", ".join(f"{o['outcome']} {o['count']}" for o in found["posted"]["outcomes"])
    lines.append(f"  posted: {found['posted']['count']}" + (f" ({outcomes})" if outcomes else ""))
    return printable(lines)


def attempt_summary(found: dict[str, Any]) -> str:
    """Writes `attempt` for a person: each tool call's command, then the text."""
    lines = [f"{c['at']} {c['tool']}: {c['input']}" for c in found["tools"]]
    if found["truncated"]:
        lines.insert(0, "(earlier calls left out)")
    return printable(lines + found["text"])


def printable(lines: list[str]) -> str:
    """Joins `lines` for a terminal, turning each control character an agent wrote into a space,
    so no escape sequence reaches it."""
    return "\n".join(logs.clean(line) for text in lines for line in text.splitlines())
