"""The claims a side check makes, their confirmation by an independent verifier and then by a
checker of another model, and the open points the confirmed claims leave."""

import re
import shutil
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from oakagent import config, findings, prompts
from oakagent.basis import disk, egress, errors, text
from oakagent.basis.privacy import Visibility
from oakagent.basis.stage import Agent
from oakagent.review import crosscheck
from oakagent.review.context import Context

VERDICTS = ("confirm", "dismiss")
MIN_QUOTE = 8

type Validator = Callable[[Any, Path], Any]


class Issue(TypedDict):
    """A claim a side check makes against the head. `quote` must open at the `evidence` line, and
    `reason` and `by` are set only once the claim is dismissed."""

    id: str
    quote: str
    problem: str
    evidence: str
    reason: NotRequired[str]
    by: NotRequired[str]


class Crossed(TypedDict):
    """The other model's verdict on one claim. `by` names the command-line checker that gave it."""

    id: str
    verdict: str
    reason: str
    by: str


class Reply(TypedDict):
    """A person's answer to a review point. The bot's own replies are never kept as one."""

    id: int
    author: str | None
    association: str | None
    body: str
    at: str | None


class Point(TypedDict):
    """An open review point the ACK waits on: an inline thread, a review's body, or a claim a
    check confirmed. A point a check found has no `comment_id`, `path`, `line`, `commit` or
    `hunk`."""

    id: str
    kind: NotRequired[str]
    issue: NotRequired[Mapping[str, Any]]
    comment_id: int | None
    author: str | None
    association: NotRequired[str | None]
    path: str | None
    line: int | None
    commit: str | None
    hunk: str | None
    body: str
    replies: list[Reply]
    at: str | None
    url: str | None
    answerable_by: NotRequired[list[str]]
    changes_since: NotRequired[str]
    in_diff: NotRequired[bool]
    threads: NotRequired[list[str]]
    thread_verdicts: NotRequired[dict[str, str]]
    waits: NotRequired[bool]
    eyes: NotRequired[str]
    resolved_by: NotRequired[str]
    # A person's last word in the thread names the bot, and the bot has not replied since.
    asked: NotRequired[bool]
    # GitHub marks the thread outdated: its lines changed since the comment.
    outdated: NotRequired[bool]


@dataclass(frozen=True)
class Confirmed[I: Issue]:
    """The outcome of `confirm`: claims both models confirmed, and the rest with the reason each
    was dismissed. `verified` is the verifier's raw answer."""

    kept: list[I]
    dismissed: list[I]
    verified: Mapping[str, Any]


flat = text.flat


def matches(repo: str, patterns: tuple[str, ...]) -> bool:
    """Returns whether `repo`, as `owner/name`, matches one of the glob `patterns`. Matching is
    case sensitive."""
    return any(fnmatchcase(repo, pattern) for pattern in patterns)


def cited(evidence: str, work: Path, commits: list[dict[str, Any]] | None = None) -> bool:
    """Returns whether `evidence` cites a non-blank line of the head as path:line, or one of the
    pull request's commits, in a form a code span can show."""
    if "`" in evidence:
        return False
    if commits is not None and re.fullmatch(r"[0-9a-f]{7,40}", evidence):
        return any(c["sha"].startswith(evidence) for c in commits)
    lines = lines_from(evidence, work / "repo")
    return bool(lines and lines[0].strip())


def lines_from(evidence: str, root: Path) -> list[str] | None:
    """Returns the lines of the file `evidence` names under `root`, from the cited line on. Returns
    None unless `evidence` names such a line; a path that leaves `root` names none."""
    match = re.fullmatch(r"(.+):(\d+)", evidence)
    if not match or Path(match.group(1)).is_absolute() or ".." in Path(match.group(1)).parts:
        return None
    path = root / match.group(1)
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        return None
    lines = text.git_lines(path.read_bytes())
    line = int(match.group(2))
    return lines[line - 1 :] if 1 <= line <= len(lines) else None


def quoted(evidence: str, quote: str, root: Path) -> bool:
    """Returns whether the quote, at least `MIN_QUOTE` characters besides spaces, starts at the
    cited line of the tree at `root` and runs on only over the lines it wraps onto."""
    lines = lines_from(evidence, root)
    if lines is None or len(flat(quote).replace(" ", "")) < MIN_QUOTE:
        return False
    return text.opens(lines, quote)


def two_lines(problem: Any) -> bool:
    """Returns whether a claim's `problem` is a non-blank string of at most two lines. Each side
    check refuses a claim with a longer one."""
    return (
        isinstance(problem, str)
        and bool(problem.strip())
        and len(problem.strip().splitlines()) <= 2
    )


def verdicts_ok(value: Any, ids: list[str], stage: str) -> dict[str, Any]:
    """Returns the verdicts in `value` by issue id. Raises `ContractError` unless every one of
    `ids`, and no other id, is confirmed or dismissed with a reason."""
    found = value.get("issues") if isinstance(value, dict) else None
    if not isinstance(found, dict) or set(found) != set(ids):
        told = f": {errors.unmatched(found, ids)}" if isinstance(found, dict) else ""
        raise errors.ContractError(f"{stage} needs a verdict for every issue{told}")
    for key, v in found.items():
        if not isinstance(v, dict) or v.get("verdict") not in VERDICTS or not v.get("reason"):
            raise errors.ContractError(
                f"issues[{key!r}]: each issue is confirmed or dismissed, with a reason"
            )
    return found


def verdicts(stage: str, ids: list[str]) -> Validator:
    """Returns a validator that accepts a verifier's answer when it confirms or dismisses each of
    `ids` with a reason."""

    def validate(value: Any, work: Path) -> Any:
        verdicts_ok(value, ids, stage)
        return value

    return validate


def posted_or_dropped(stage: str, what: str) -> Validator:
    """Returns a validator that accepts a verifier's answer when its `verdict` is `post` or `drop`
    and it gives a reason. `what` names the item in the error a rejected answer raises."""

    def validate(value: Any, work: Path) -> Any:
        if (
            not isinstance(value, dict)
            or value.get("verdict") not in ("post", "drop")
            or not value.get("reason")
        ):
            raise errors.ContractError(f"{stage} posts or drops the {what}, with a reason")
        return value

    return validate


def as_given(inputs: Path, validate: Validator) -> Validator:
    """Returns `validate` bound to a copy of `inputs` made now, before any agent runs, so it never
    reads the workspace the agent wrote in. The copy sits beside `inputs` and is removed with
    their folder."""
    given = inputs.parent / "given"
    shutil.copytree(inputs, given, symlinks=True)
    return lambda value, work: validate(value, given)


def stage(
    ctx: Context,
    inputs: Path,
    name: str,
    validate: Validator,
    *,
    repo: str,
    holds: Visibility,
    agent: Agent | None = None,
    note: str = "",
) -> Any:
    """Runs `agent`, the context's by default, over `inputs` and returns its answer. The inputs
    are removed afterwards, and `validate` reads them as given. `note` closes the kickoff message,
    for inputs only some runs of the stage get."""
    try:
        validate = as_given(inputs, validate)
        prompt = prompts.message(name, bot=ctx.config.identity.login) + note
        return (agent or ctx.agent).run(
            inputs,
            name,
            prompt,
            validate,
            with_references=False,
            repo=repo,
            holds=holds,
            schema=name,
        )[0]
    finally:
        disk.remove_tree(inputs.parent)


def crossed(
    ctx: Context,
    inputs: Path,
    name: str,
    ids: Collection[str],
    *,
    repo: str,
    holds: Visibility,
    untrusted: bool,
    note: str = "",
) -> dict[str, Crossed]:
    """Returns the other model's verdict on each id, and raises when no checker answers. Inputs
    that carry anyone's words, or an `untrusted` author's work, reach no checker holding a
    login. `note` closes the checker's message, as it closes a stage's in `stage`."""
    untrusted = untrusted or any((inputs / n).exists() for n in config.UNTRUSTED)
    found = crosscheck.admitted(crosscheck.external(ctx.config), untrusted)
    try:
        if untrusted and not found:
            raise errors.Error("cross-check unavailable: untrusted words reach no checker")
        value, failures = crosscheck.check(
            ctx,
            inputs,
            prompts.message(name, bot=ctx.config.identity.login) + note,
            lambda v: findings.verdicts(v, ids),
            found,
            repo=repo,
            holds=holds,
            stage_name=name,
        )
    finally:
        # A side check's workspaces and their audits are removed together.
        for folder in [inputs.parent, *crosscheck.spares(inputs)]:
            disk.remove_tree(folder)
            egress.audit(folder).unlink(missing_ok=True)
    if value is None:
        why = "; ".join(failures) or "no command-line checker is configured"
        raise errors.Error("cross-check unavailable: " + why)
    by = value["checker"]["tool"]
    return {
        v["id"]: Crossed(id=v["id"], verdict=v["verdict"], reason=v["reason"], by=by)
        for v in value["verdicts"]
    }


def dismissal[I: Issue](issue: I, reason: str, by: str | None = None) -> I:
    """Returns a copy of `issue` marked dismissed for `reason`. `by` is set only when another
    model dismissed it."""
    out = issue.copy()
    out["reason"] = reason
    if by is not None:
        out["by"] = by
    return out


def confirm[I: Issue](
    ctx: Context,
    issues: list[I],
    workspace: Callable[[Mapping[str, Any]], Path],
    *,
    verifier: str,
    verify: Validator,
    crosschecker: str,
    extra: Mapping[str, Any] | None = None,
    repo: str,
    holds: Visibility,
    untrusted: bool,
) -> Confirmed[I]:
    """Returns the claims the verifier confirms and another model then confirms too, with the
    rest dismissed. The verifier gets the claims and `extra`, never the checker's reasoning.
    Raises when no other checker answers."""
    if not issues:
        return Confirmed([], [], {})
    payload = {"issues": issues, **(extra or {})}
    verified = stage(ctx, workspace(payload), verifier, verify, repo=repo, holds=holds)
    verdicts = verified["issues"]
    kept = [i for i in issues if verdicts[i["id"]]["verdict"] == "confirm"]
    dismissed = [dismissal(i, verdicts[i["id"]]["reason"]) for i in issues if i not in kept]
    if kept:
        # A confirmed claim holds the ACK, so another model must confirm it too.
        ids = {i["id"] for i in kept}
        other = crossed(
            ctx,
            workspace({"issues": kept}),
            crosschecker,
            ids,
            repo=repo,
            holds=holds,
            untrusted=untrusted,
        )
        dismissed += [
            dismissal(i, other[i["id"]]["reason"], other[i["id"]]["by"])
            for i in kept
            if other[i["id"]]["verdict"] != "confirm"
        ]
        kept = [i for i in kept if other[i["id"]]["verdict"] == "confirm"]
    return Confirmed(kept, dismissed, verified)


def open_point(
    *, id: str, kind: str, issue: Mapping[str, Any], author: str | None, body: str, at: str | None
) -> Point:
    """Returns a point a check found rather than a person, so it has no thread, commit or line of
    its own."""
    return Point(
        id=id,
        kind=kind,
        issue=issue,
        comment_id=None,
        author=author,
        path=None,
        line=None,
        commit=None,
        hunk=None,
        body=body,
        replies=[],
        at=at,
        url=None,
    )


def workspace(
    ctx: Context, name: str, source: Path, texts: Mapping[str, str], data: Mapping[str, Any]
) -> Path:
    """Returns a new input folder for a stage that reads a pull request: the head under `repo`,
    the diff, each of `texts` as a file and each of `data` as a JSON file. `source` is the run
    folder of the review, and `name` the working folder the input is made in."""
    inputs = ctx.store.workdir(name) / "input"
    inputs.mkdir()
    shutil.copytree(source / "head", inputs / "repo")
    (inputs / "diff.patch").write_text((source / "diff.patch").read_text())
    for file, text_ in texts.items():
        (inputs / file).write_text(text_)
    for file, value in data.items():
        disk.write(inputs / file, value)
    return inputs
