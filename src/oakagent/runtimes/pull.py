"""One pull request in full, for `oakagent pr`: its last review with each finding posted or set
aside and why, the verdicts behind them, every stage attempt with the model and tokens it used,
the ACK on the pull request and its fix runs.

Unlike the other reports this one holds the findings' words: it is read by the home's owner, on
the machine or over SSH, and never sent anywhere.
"""

from collections import Counter
from pathlib import Path
from typing import Any

from oakagent import signature
from oakagent.basis import disk, stage
from oakagent.checks import acks
from oakagent.fix import report
from oakagent.ledger import Entry
from oakagent.review import defer
from oakagent.runtimes import accepted, logs, reviewed

# The shape `pr --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
# The checkers that run as command lines, holding their own logs.
CHECKERS = ("claude", "codex")
# The counts a stage attempt's usage holds, as its provider reported them.
TOKENS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
)


def view(home: Path, repo: str, number: int, *, diff: bool = False) -> dict[str, Any]:
    """Returns everything the home holds on `repo`#`number`. The review's diff is included only
    with `diff`."""
    key = f"{repo}#{number}"
    entry = disk.read(home / "state" / "state.json", {}).get("reviewed", {}).get(key)
    ack = disk.read(home / "state" / f"{acks.DOCUMENT}.json", {}).get(key)
    runs = [run for run in report.fixes(home) if (run["repo"], run["number"]) == (repo, number)]
    return {
        "repo": repo,
        "number": number,
        "review": None if entry is None else review(entry, diff=diff),
        "ack": None if not ack else reviewed.brief(ack),
        "fixes": runs,
    }


def review(entry: Entry, *, diff: bool) -> dict[str, Any]:
    """Returns the last review of the pull request, from the ledger and its run folder. Without
    the run folder, only the ledger's record is returned, with `run` set to `None`."""
    found = reviewed.review(entry, None)
    del found["ack"]
    root = Path(entry.get("run_dir") or "")
    if not root.is_dir():
        return found | {"run": None}
    final = disk.read(root / "final.json", {})
    verify = verdicts(root / "verify.json")
    cross = verdicts(root / "crosscheck.json")
    triage = disk.read(root / "triage.json", {})
    patch = disk.peek(root / "diff.patch") or ""
    posted = [
        {
            key: finding.get(key)
            for key in ("id", "title", "body", "path", "line", "category", "scope")
        }
        | {
            "verify": verify.get(str(finding.get("id"))),
            "crosscheck": cross.get(str(finding.get("id"))),
        }
        for finding in final.get("post", [])
        if isinstance(finding, dict)
    ]
    # A finding the curator set aside and the deferral posted later is posted all the same.
    posted += [
        {key: finding.get(key) for key in ("id", "title", "body", "path", "line", "category")}
        | {"deferred": True, "url": finding["url"]}
        for finding in defer.posted(root)
    ]
    aside = [
        {
            "finding": item.get("finding") or item.get("title"),
            "why": item.get("cause") or item.get("reason"),
        }
        for item in final.get("suppressed", [])
        if isinstance(item, dict)
    ]
    return found | {
        "run": root.name,
        "deep": triage.get("deep"),
        "triage": triage.get("reason"),
        "commits": len(disk.read(root / "commits.json", [])),
        "diff_lines": len(patch.splitlines()),
        "identity": accepted.unaccepted(entry, root),
        "posted": posted,
        "set_aside": aside,
        "verdicts": {
            "verify": dict(Counter(verify.values())),
            "crosscheck": dict(Counter(cross.values())),
        },
        "stages": attempts(root / "stages"),
        **({"diff": patch} if diff else {}),
    }


def verdicts(path: Path) -> dict[str, str]:
    """Returns each finding's verdict in a verification record, by finding id. A verdict left
    out of an item reads `?`."""
    listed = (disk.read(path, {}) or {}).get("verdicts", [])
    return {
        item["id"]: item.get("verdict", "?")
        for item in listed
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def attempts(stages: Path) -> list[dict[str, Any]]:
    """Returns every attempt of every stage of the run, in folder order, with how it ended, its
    model and the tokens its provider reported. A checker's turn is read from its own log."""
    found: list[dict[str, Any]] = []
    for folder in sorted(p for p in stages.glob("*") if p.is_dir()) if stages.is_dir() else []:
        for tries in sorted(p for p in folder.glob("attempt-*") if p.is_dir()):
            execution = disk.read(tries / "execution.json", {})
            usage = disk.read(tries / "context-usage.json", {})
            found.append(
                {
                    "stage": folder.name,
                    "attempt": tries.name.removeprefix("attempt-"),
                    "outcome": stage.ended(tries),
                    "model": execution.get("name") or execution.get("model"),
                    "tokens": {k: usage[k] for k in TOKENS if isinstance(usage.get(k), int)},
                }
            )
        for tool in CHECKERS:
            log = folder / f"{tool}.log"
            if log.is_file():
                counted = signature.used(tool, log, None) or {None: {}}
                for model, tokens in counted.items():
                    found.append(
                        {
                            "stage": folder.name,
                            "attempt": tool,
                            "outcome": "ok" if tokens else "no count",
                            "model": model,
                            "tokens": tokens,
                        }
                    )
    return found


def summary(found: dict[str, Any]) -> str:
    """Returns the `pr` view as text: the review's outcome, each finding, and the stages."""
    lines = [f"{found['repo']}#{found['number']}"]
    done = found["review"]
    if done is None:
        lines.append("not reviewed")
    else:
        lines.append(
            f"review {done['status']} at {done['reviewed_at']}, head {(done['head'] or '?')[:7]}, "
            f"{done.get('commits', 0)} commits, {done.get('diff_lines', 0)} diff lines"
        )
        lines += [f"  identity changed: {change}" for change in done.get("identity", [])]
        for finding in done.get("posted", []):
            later = " (deferred)" if finding.get("deferred") else ""
            lines.append(
                f"  posted{later}: {finding['title']} ({finding['path']}:{finding['line']})"
            )
        lines.append(f"  set aside: {len(done.get('set_aside', []))}")
        for attempt in done.get("stages", []):
            named = f"{attempt['stage']} {attempt['attempt']}"
            lines.append(f"  {named}: {attempt['outcome']}, {attempt['model']}")
    if ack := found["ack"]:
        lines.append(f"{ack['kind']} {(ack['head'] or '?')[:7]}, posted {ack['posted']}")
    lines.append(f"fix runs: {len(found['fixes'])}")
    return "\n".join(map(logs.clean, lines))
