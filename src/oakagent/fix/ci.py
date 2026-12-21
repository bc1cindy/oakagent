"""The checks GitHub runs on a commit a live fix pushed. The checks the harness can run pass before
the push. The checks only GitHub runs, with its tokens and runners, are read once every check run
on the commit ends. The bot says a failure once in the pull request, with the notes each failed run
reported, so its own pull request does not sit red unremarked. The bot stops watching a commit
that was pushed over, or whose checks it still could not see end, or tell of, `WATCH` later."""

import datetime as dt
from collections.abc import Mapping, Sequence
from typing import Any

from oakagent import signature
from oakagent.basis import clock, errors, once
from oakagent.basis.markdown import code, inline
from oakagent.basis.store import Document
from oakagent.fix import live
from oakagent.review.context import Context

WATCH = dt.timedelta(hours=12)
# The conclusions of a check that did not fail. Any other, as `action_required` or `cancelled`,
# is a check that did not pass.
SETTLED = {"success", "neutral", "skipped"}
PASSED, FAILING, SUPERSEDED, UNFINISHED = "passed", "failed", "superseded", "unfinished"
# The notice keeps at most this many notes of each failed run, so a long log does not become a
# long comment.
NOTES = 3


def watched(entry: Mapping[str, Any]) -> bool:
    """Returns whether the entry's fix pushed a commit whose checks are not settled yet. A failure
    whose notice is not sent yet counts as unsettled."""
    step = entry.get("live") or {}
    checks = step.get("checks") or {}
    unsent = checks.get("state") == FAILING and "sent" not in checks
    return (
        step.get("state") == live.DONE
        and bool(step.get("pushed"))
        and ("state" not in checks or unsent)
    )


def late(moment: str) -> bool:
    """Returns whether `WATCH` has passed since `moment`."""
    return clock.parse(clock.now()) - clock.parse(moment) >= WATCH


def number(step: Mapping[str, Any]) -> int:
    """Returns the number of the pull request the pushed commit heads: the one amended, or the one
    opened."""
    return step["pr"]["number"] if step["action"] == live.OPEN else step["number"]


def notes(ctx: Context, repo: str, run: Mapping[str, Any]) -> list[str]:
    """Returns at most `NOTES` failure annotations of one check run, else its output's title."""
    found = ctx.github.pages(f"/repos/{repo}/check-runs/{run['id']}/annotations")
    said = [a["message"] for a in found if a.get("annotation_level") == "failure"]
    title = (run.get("output") or {}).get("title")
    return said[:NOTES] or ([title] if title else [])


def body(ctx: Context, sha: str, failed: Sequence[tuple[str, list[str]]], tag: str) -> str:
    """Returns the comment that lists each failed check of `sha` with its annotations, ending with
    the footer and `tag`."""
    lines = [f"Checks failed on {code(sha[:7])}:"]
    for name, said in failed:
        reported = "; ".join(inline(s) for s in said)
        lines.append(f"- {code(name)}" + (f": {reported}" if reported else ""))
    return "\n".join([*lines, "", signature.footer(config=ctx.config), tag])


def watch(ctx: Context, document: Document, name: str) -> None:
    """Settles the checks of the commit the fix recorded under `name` pushed, once they end, and
    says a failure once in its pull request."""
    step = document.read({})[name]["live"]
    checks = step.setdefault("checks", {})

    def save() -> None:
        with document.mutate({}) as latest:
            latest[name]["live"] = step

    repo, sha, pr = step["repo"], step["pushed"], number(step)
    if "state" not in checks:
        try:
            settled = _settle(ctx, step, repo, sha, pr)
        except errors.OPERATIONAL:
            if not late(step.get("pushed_at") or step["at"]):
                raise
            settled = {"state": UNFINISHED}
        if settled is None:
            return
        checks |= settled | {"at": clock.now()}
        save()
    if checks["state"] != FAILING:
        return
    sending = checks.setdefault("notice", {})
    if "payload" not in sending:
        path = f"/repos/{repo}/issues/{pr}/comments"
        tag = once.marker("fix-checks", f"{name} {sha}")
        text = body(ctx, sha, [(f["name"], f["notes"]) for f in checks["failed"]], tag)
        sending |= once.outbox(path, {"body": text}, path, tag)
        save()
    # A notice GitHub refused for good is not sent again.
    try:
        checks["sent"] = clock.now() if once.deliver(ctx, sending, save) is not None else None
    except errors.OPERATIONAL:
        if not late(checks["at"]):
            raise
        checks["sent"] = None
    save()


def _settle(
    ctx: Context, step: Mapping[str, Any], repo: str, sha: str, pr: int
) -> dict[str, Any] | None:
    """Returns how the commit's checks ended, or None while they run and `WATCH` has not passed."""
    if ctx.github.get(f"/repos/{repo}/pulls/{pr}")["head"]["sha"] != sha:
        return {"state": SUPERSEDED}
    runs = ctx.github.pages(f"/repos/{repo}/commits/{sha}/check-runs", "check_runs")
    if not runs or any(r.get("status") != "completed" for r in runs):
        return {"state": UNFINISHED} if late(step.get("pushed_at") or step["at"]) else None
    failed = [
        {"name": r["name"], "notes": notes(ctx, repo, r)}
        for r in runs
        if r.get("conclusion") not in SETTLED
    ]
    return {"state": FAILING, "failed": failed} if failed else {"state": PASSED}
