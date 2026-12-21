"""The progress of the recorded fix runs, read from `runs/fix/` and the fix record. For each
request it shows the latest run, the round that is its best attempt so far, its last rounds judge
by judge, and the steps a live fix took on GitHub."""

import hashlib
import re
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import disk
from oakagent.fix import gate, live
from oakagent.ledger import FIXES
from oakagent.threads import answers, mentions

RUNNING = "running"
# A `@bot fix` by a trusted person that no run has taken yet, and one by anyone else.
WAITING, UNTRUSTED = "waiting", "untrusted"
# The characters of a mention's first spoken line `requests` keeps.
EXCERPT = 140
# The shape `fixes --json` prints, the runs under `fixes`; see `cli._show`.
SCHEMA_VERSION = 1


def fixes(home: Path, recent: int = 3) -> list[dict[str, Any]]:
    """Lists each request the fix record holds with its latest run, then the latest run of each
    request folder it names none of, the most recently started first, with its `recent` last
    rounds."""
    record: dict[str, Any] = disk.read(home / "state" / f"{FIXES}.json", {})
    folders = home / "runs" / "fix"
    found = [recorded(folders, key, entry, recent) for key, entry in record.items()]
    named = {Path(item["path"]).parent for item in found}
    for request in sorted(p for p in folders.glob("*") if p.is_dir() and p not in named):
        runs = sorted(p for p in request.iterdir() if p.is_dir())
        if runs:
            found.append(described(runs[-1], recent) | {"key": None, "live": None})
    return sorted(found, key=lambda item: item["run"], reverse=True)


def recorded(folders: Path, key: str, entry: Mapping[str, Any], recent: int) -> dict[str, Any]:
    """Describes the run the record keeps for the request `key`, with its live steps on GitHub.
    The run is looked up under `folders` by its last two path parts, so a home that moved since
    the run still finds it."""
    given = Path(entry.get("run") or "")
    run = folders / given.parent.name / given.name
    item = described(run, recent) | {"key": key, "live": acted(entry.get("live"))}
    if run.is_dir():
        return item
    place, request = key.rsplit(":", 1)
    repo, number = place.rsplit("#", 1)
    return item | {
        "repo": repo,
        "number": int(number),
        "request": request,
        "state": entry.get("decision"),
    }


def acted(step: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Returns the live steps of a fix as a reader needs them: how far they got and why they
    stopped short, the commit pushed, the pull request it went to, the reply and how the commit's
    checks ended; None for a fix that never acted on GitHub."""
    if not step:
        return None
    action, checks = step.get("action"), step.get("checks") or {}
    opened = (step.get("pr") or {}) if action == live.OPEN else {}
    number = opened.get("number") if action == live.OPEN else step.get("number")
    return {
        "state": step.get("state"),
        "reason": step.get("denied") or step.get("reason"),
        "action": action,
        "pushed": step.get("pushed"),
        "pushed_at": step.get("pushed_at"),
        "pr": None
        if action not in (live.OPEN, live.AMEND) or number is None
        else {"repo": step.get("repo"), "number": number, "url": opened.get("url")},
        "reply_url": (step.get("reply") or {}).get("url"),
        "checks": {
            "state": checks.get("state"),
            "failed": checks.get("failed", []),
            "notice_sent": bool(checks.get("sent")),
        },
    }


def described(run: Path, recent: int) -> dict[str, Any]:
    """Returns one run's request, state and rounds: its best round by `gate.rank` and its last
    `recent` rounds. The state stays `RUNNING` until the run writes `outcome.json`."""
    asked = disk.read(run / "request.json", {})
    ended = disk.read(run / "outcome.json", None)
    rounds = judged_rounds(run)
    best = max(rounds, key=gate.rank) if rounds else None
    return {
        "repo": asked.get("repo"),
        "number": asked.get("number"),
        "request": asked.get("id"),
        "run": run.name,
        "path": str(run),
        "state": RUNNING if ended is None else ended.get("decision"),
        "stage": current(run) if ended is None else None,
        "stop": None if ended is None else ended.get("stop"),
        "error": None if ended is None else ended.get("error"),
        "rounds": len(rounds),
        "best": None if best is None else brief(best),
        "recent": [brief(entry) for entry in rounds[-recent:]] if recent > 0 else [],
    }


def current(run: Path) -> str | None:
    """Returns the stage a running fix is in: the last stage folder it started, such as
    `fix-generate-3`, or None before the first."""
    stages = [p for p in (run / "stages").glob("*") if p.is_dir()]
    return max(stages, key=lambda p: p.stat().st_mtime).name if stages else None


def judged_rounds(run: Path) -> list[dict[str, Any]]:
    """Returns the judged rounds of `run` in order. A round still being made has no `round.json`
    yet and is left out."""
    places = sorted(
        (run / "rounds").glob("*"), key=lambda p: int(p.name) if p.name.isdigit() else 0
    )
    entries = [(place, disk.read(place / "round.json", None)) for place in places]
    return [
        entry | {"change": changed(place)}
        for place, entry in entries
        if isinstance(entry, dict) and "judges" in entry
    ]


def changed(place: Path) -> str | None:
    """Returns a digest of the round's patch, or None for a round that made none. Two rounds with
    the same digest judged the same change, as a rejudging of the best attempt does."""
    patch = disk.peek(place / "patch.diff")
    return hashlib.sha256(patch.encode()).hexdigest()[:16] if patch else None


def brief(entry: dict[str, Any]) -> dict[str, Any]:
    """Returns a round's result: its barriers and criteria, the gate's decision, each judge's
    lowest score with how it was reached, and the proof of its guard, None in a round without one.
    The cross-provider judge is the one past the end of `judged_by`."""
    by = entry.get("judged_by", [])
    judges = []
    for number, judged in enumerate(entry["judges"]):
        how = by[number] if number < len(by) else {"stage": "cross", **entry.get("cross", {})}
        scores = [item["score"] for item in judged.values()]
        judges.append(
            {
                "stage": how.get("stage"),
                "model": how.get("model"),
                "lowest": min(scores, default=None),
                "scores": {name: item["score"] for name, item in judged.items()},
                **{k: how[k] for k in ("cut_off", "fallback", "unjudged") if how.get(k)},
            }
        )
    return {
        "round": entry.get("round"),
        "failed": entry.get("failed", []),
        "met": entry.get("met", []),
        "passed": bool(entry.get("decision", {}).get("passed")),
        "lowest": entry.get("lowest"),
        "change": entry.get("change"),
        "judges": judges,
        "guard": entry.get("guard"),
    }


def summary(found: list[dict[str, Any]]) -> str:
    """Renders `fixes` for a person: a line per run, then its live steps, its best round and its
    last rounds."""
    if not found:
        return "no fix runs"
    lines = []
    for item in found:
        stop = f", {item['stop']}" if item["stop"] else ""
        lines.append(
            f"{item['repo']}#{item['number']}: {item['state']}{stop}, {item['rounds']} rounds"
        )
        if acting := item["live"]:
            pushed = f" {acting['pushed'][:7]}" if acting["pushed"] else ""
            checks = acting["checks"]["state"]
            said = f", checks {checks}" if checks else ""
            why = f": {acting['reason']}" if acting["reason"] else ""
            lines.append(f"  live: {acting['action']} {acting['state']}{pushed}{said}{why}")
        if item["error"]:
            lines.append(f"  error: {item['error']}")
        if best := item["best"]:
            lines.append(f"  best: {line(best)}")
        lines += [f"  {line(entry)}" for entry in item["recent"]]
    return "\n".join(lines)


def line(entry: dict[str, Any]) -> str:
    """Returns one round as a line: the barriers it failed, or each judge's lowest score and
    whether the round passed."""
    if entry["failed"]:
        return f"round {entry['round']}: failed {', '.join(entry['failed'])}"
    judges = " ".join(
        f"{j['model'] or j['stage']}={j['lowest']}{marks(j)}" for j in entry["judges"]
    )
    passed = " passed" if entry["passed"] else ""
    return f"round {entry['round']}: {judges}{passed}"


def marks(judge: dict[str, Any]) -> str:
    """Returns how a judge's score was reached, or an empty string when the first ask gave it."""
    said = [
        f"{k}{judge[k] if judge[k] is not True else ''}"
        for k in ("cut_off", "unjudged", "fallback")
        if k in judge
    ]
    return f" ({', '.join(said)})" if said else ""


def requests(
    home: Path, bot: str, trusted: Collection[str], limit: int = 50
) -> list[dict[str, Any]]:
    """Lists the recorded mentions of the bot, the newest `limit` first. A mention that says
    `@bot fix` carries how its fix stands: `WAITING` until a run takes it, `UNTRUSTED` when its
    author may not start one, else its latest run's state with the pull request or reply it led
    to. Other mentions carry None."""
    record = disk.read(home / "state" / f"{mentions.DOCUMENT}.json", mentions.empty())
    latest: dict[tuple[Any, Any, str], dict[str, Any]] = {}
    for run in fixes(home, recent=0):
        latest.setdefault((run["repo"], run["number"], str(run["request"])), run)
    found = []
    for key, item in record["items"].items():
        id = key.rsplit(":", 1)[1]
        said = answers.spoken(item.get("body"))
        fix = None
        if mentions.commands_fix(said, bot):
            run = latest.get((item.get("repo"), item.get("number"), id))
            fix = standing(run, item.get("author") in trusted)
        first = next((line for line in said.splitlines() if line.strip()), "")
        found.append(
            {
                "repo": item.get("repo"),
                "number": item.get("number"),
                "kind": item.get("kind"),
                "author": item.get("author"),
                "at": item.get("at"),
                "url": item.get("url"),
                "said": re.sub(r"\s+", " ", first).strip()[:EXCERPT],
                "read": bool(item.get("read")),
                "fix": fix,
            }
        )
    found.sort(key=lambda m: m["at"] or "", reverse=True)
    return found[:limit]


def standing(run: Mapping[str, Any] | None, trusted: bool) -> dict[str, Any]:
    """Returns how the fix a `@bot fix` asked for stands, from its latest run."""
    if run is None:
        return {"state": WAITING if trusted else UNTRUSTED, "rounds": 0}
    acting = run.get("live") or {}
    return {
        "state": run["state"],
        "rounds": run.get("rounds", 0),
        "stop": run.get("stop"),
        "error": run.get("error"),
        "live": acting.get("state"),
        "pr_url": (acting.get("pr") or {}).get("url"),
        "reply_url": acting.get("reply_url"),
    }


def mentioned(found: list[dict[str, Any]]) -> str:
    """Renders `requests` for a person: a line per mention, with its fix's state when it asks for
    one."""
    if not found:
        return "no mentions"
    lines = []
    for item in found:
        fix = f" [fix {item['fix']['state']}]" if item["fix"] else ""
        place = f"{item['repo']}#{item['number']}"
        lines.append(f"{item['at']} {place} {item['author']}{fix}: {item['said']}")
    return "\n".join(lines)
