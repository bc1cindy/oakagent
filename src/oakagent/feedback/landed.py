"""What became of the bot's comments in the code that was merged: whether the commit a pull
request landed as still has the defect each comment states."""

import datetime as dt
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, log
from oakagent.basis.privacy import Visibility
from oakagent.basis.repository import Repository
from oakagent.checks import borne_out, claims
from oakagent.feedback import outcomes
from oakagent.feedback.labels import LABELS, Label, visibilities
from oakagent.review import context, repro
from oakagent.review.context import Context

RECORD = "eval/landed"
# The comments read are those posted in this many days, the longest span the dashboard sums.
DAYS = 30
CROSSCHECK = "followup-landed-crosscheck"
DIFF_LIMIT = 20000


def merged(entry: Mapping[str, Any]) -> bool:
    """Returns whether the comment's pull request was merged, by its label."""
    return bool((entry.get("settled") or {}).get("merged"))


def _due(ctx: Context, now: dt.datetime) -> dict[str, list[tuple[str, Label]]]:
    """Returns the comments to read by pull request, the last merged first."""
    since = now - dt.timedelta(days=DAYS)
    read = ctx.store.document(RECORD).read({})
    found: dict[str, list[tuple[str, Label]]] = {}
    for key, entry in ctx.store.document(LABELS).read({}).items():
        if (
            merged(entry)
            and not entry.get("deleted")
            and entry.get("comment_id")
            and outcomes.readable(entry.get("path"))
            and dt.datetime.fromisoformat(entry["comment"]["created_at"]) >= since
            and outcomes.pending(read.get(key))
        ):
            found.setdefault(key.rpartition(":")[0], []).append((key, entry))
    return dict(
        sorted(
            found.items(),
            key=lambda pull: (pull[1][0][1].get("settled") or {}).get("at") or "",
            reverse=True,
        )
    )


def _finding(
    git: Repository, key: str, entry: Mapping[str, Any], made: str | None, commit: str
) -> dict[str, Any]:
    """Returns the comment as the judge reads it, without the status the bot wrote above it, which
    says whether it was fixed."""
    try:
        since = git.git("diff", f"{made}..{commit}", "--", entry["path"]) if made else ""
    except errors.Error:
        since = "unavailable: the commented commit is not in the local history"
    return {
        "id": key,
        "body": repro.unstated(entry["comment"]["body"]),
        "path": entry["path"],
        "line": entry.get("line"),
        "changes_since": since[:DIFF_LIMIT],
    }


def _confirmed(
    ctx: Context,
    cross: Path,
    findings: Sequence[dict[str, Any]],
    verdicts: dict[str, dict[str, Any]],
    *,
    repo: str,
    holds: Visibility,
) -> dict[str, dict[str, Any]]:
    """Returns the verdicts with the other model's beside each `fixed` and `present` one, which
    turns `inconclusive` when that model does not confirm it. Raises when no checker answers."""
    issues = [
        finding | {k: verdicts[finding["id"]].get(k) for k in ("verdict", "evidence", "reason")}
        for finding in findings
        if verdicts[finding["id"]]["verdict"] != "inconclusive"
    ]
    if not issues:
        return verdicts
    disk.write(cross / "issues.json", issues)
    ids = {str(issue["id"]) for issue in issues}
    other = claims.crossed(ctx, cross, CROSSCHECK, ids, repo=repo, holds=holds, untrusted=False)
    for id, said in other.items():
        crossed = {k: said[k] for k in ("verdict", "reason", "by")}
        verdicts[id] |= {"crossed": crossed}
        if said["verdict"] != "confirm":
            verdicts[id] |= {"read": verdicts[id]["verdict"], "verdict": "inconclusive"}
    return verdicts


def _judged(
    ctx: Context, pull: str, batch: Sequence[tuple[str, Label]], holds: Visibility
) -> dict[str, dict[str, Any]]:
    """Returns the verdict on each comment of `pull` at the commit it landed as."""
    repo, _, number = pull.partition("#")
    commit = ctx.github.get(f"/repos/{repo}/pulls/{number}")["merge_commit_sha"]
    made = {
        c["id"]: c.get("original_commit_id")
        for c in ctx.github.pages(f"/repos/{repo}/pulls/{number}/comments")
    }
    git = context.clone(ctx, repo)
    git.fetch(int(number), (commit,))
    inputs = ctx.store.workdir("landed") / "input"
    cross = ctx.store.workdir("landed-crosscheck") / "input"
    try:
        inputs.mkdir()
        cross.mkdir()
        git.snapshot(commit, inputs / "repo")
        shutil.copytree(inputs / "repo", cross / "repo")
        findings = [
            _finding(git, key, entry, made.get(entry["comment_id"]), commit) for key, entry in batch
        ]
        verdicts = borne_out.judged(ctx, inputs, findings, holds)
        verdicts = _confirmed(ctx, cross, findings, verdicts, repo=repo, holds=holds)
        return {key: said | {"commit": commit, "at": clock.now()} for key, said in verdicts.items()}
    finally:
        disk.remove_tree(inputs.parent)
        disk.remove_tree(cross.parent)


def read_landed(ctx: Context, limit: int, now: dt.datetime | None = None) -> dict[str, str]:
    """Reads up to `limit` comments of merged pull requests at the commit each landed as, once
    each. A failed reading is tried again as an outcome's is."""
    now = now or dt.datetime.now(dt.UTC)
    document, hidden = ctx.store.document(RECORD), visibilities(ctx)
    read: dict[str, str] = {}
    for pull, waiting in _due(ctx, now).items():
        batch = waiting[: limit - len(read)]
        if not batch:
            break
        try:
            holds = hidden(pull.partition("#")[0], batch[0][1])
            said = _judged(ctx, pull, batch, holds)
        except errors.Fatal:
            raise
        except errors.OPERATIONAL as error:
            log.info(f"merged code not read: {pull}: {error}")
            earlier = document.read({})
            said = {key: outcomes.failed(earlier.get(key), str(error)) for key, _ in batch}
        with document.mutate({}) as saved:
            saved.update(said)
        read |= {key: found["verdict"] for key, found in said.items()}
    return read
