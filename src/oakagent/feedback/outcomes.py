"""The outcome reader: a model reads, at the final head, the fate of a comment whose line
changed."""

import datetime as dt
import difflib
import shutil
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent.basis import disk, errors, identity, log, stage
from oakagent.basis.privacy import Visibility
from oakagent.checks import claims
from oakagent.feedback import acceptance
from oakagent.feedback.labels import (
    LABELS,
    QUOTE_LIMIT,
    Commented,
    Label,
    Outcome,
    SettledBy,
    Standing,
    contents,
    line_of,
    observe,
    revised,
    still_in,
    visibilities,
)
from oakagent.review import publish
from oakagent.review.context import Context

DIFF_LIMIT = 20000
READ_ATTEMPTS = 3
READ_WAIT = dt.timedelta(hours=6)
# The verdicts the reader can give on a comment whose line changed by the end.
OUTCOMES = {
    "implemented": (Outcome.RESOLVED, "the final head does what the comment asked"),
    "rejected": (Outcome.PUSHBACK, "a reply explains why not"),
    "unrelated": (Outcome.IGNORED, "the line changed for another reason; the point stands"),
}
# An implemented reading labels the comment as a real defect fixed, so another model must
# confirm it from the code alone.
CROSSCHECK = "followup-outcome-crosscheck"
CROSSED = "outcome"
# Makes a final file from the file where the comment was made and the one at the final head.
type Altered = Callable[[str | None, str | None], str | None]


def _outcome_validator(
    path: str, added: Collection[int], replies: Sequence[Mapping[str, Any]]
) -> claims.Validator:
    def validate(value: Any, given: Path) -> Any:
        verdict = value.get("verdict") if isinstance(value, dict) else None
        if verdict not in (*OUTCOMES, "unclear"):
            raise errors.ContractError("the comment is implemented, rejected, unrelated or unclear")
        if not isinstance(value.get("reason"), str) or not value["reason"].strip():
            raise errors.ContractError("every verdict gives its reason")
        quote, evidence = value.get("quote"), str(value.get("evidence"))
        where, _, line = evidence.rpartition(":")
        if verdict == "implemented" and not (
            isinstance(quote, str)
            and where == path
            and line.isdigit()
            and int(line) in added
            and claims.quoted(evidence, quote, given / "final")
        ):
            raise errors.ContractError(
                "an implemented comment cites a line the change added to its file at the final "
                "head, as path:line, quoted word for word"
            )
        if verdict == "rejected" and not (
            isinstance(quote, str)
            and len(claims.flat(quote).replace(" ", "")) >= claims.MIN_QUOTE
            and len(quote) <= QUOTE_LIMIT
            and _replied(replies, quote) is not None
        ):
            raise errors.ContractError(
                "a rejection quotes, word for word and in at least eight characters, a reply by "
                "the pull request's author or a trusted person"
            )
        return value

    return validate


def _replied(replies: Sequence[Mapping[str, Any]], quote: str) -> Mapping[str, Any] | None:
    """Returns the deciding reply: one by the pull request's author or a trusted person that holds
    the quoted words."""
    words = claims.flat(quote)
    return next(
        (r for r in replies if r["decides"] and words and words in claims.flat(r.get("body"))),
        None,
    )


def _outcome_inputs(
    ctx: Context,
    key: str,
    entry: Commented,
    inputs: Path,
    visibility: Visibility,
    alter: Altered | None = None,
) -> tuple[set[int], list[dict[str, Any]]]:
    """Writes the comment, its file where it was made and at the final head, the diff between them
    and its replies. Returns the lines the change added to the final file, and the replies the
    session read. `alter` replaces the final file from the two versions."""
    repo = key.split("#", 1)[0]
    path = entry["path"]
    number = key.split("#", 1)[1].split(":", 1)[0]
    author = identity.author(ctx.github.get(f"/repos/{repo}/pulls/{number}"))
    thread = {c["id"]: c for c in ctx.github.pages(f"/repos/{repo}/pulls/{number}/comments")}
    if entry["comment_id"] not in thread:
        raise errors.Error("the comment is no longer on GitHub")
    raw = thread[entry["comment_id"]]
    if path is None:
        raise errors.Error("the comment names no file")
    content = contents(ctx.github, repo)
    then = content(path, raw["original_commit_id"]) if raw.get("original_commit_id") else None
    final = content(path, entry["settled"]["head"])
    if alter is not None:
        final = alter(then, final)
    added = _compared(inputs, path, then, final)
    bot = ctx.config.identity.login
    replies = [
        {"id": r["id"], "author": r.get("user"), "body": r.get("body", "")}
        for r in entry.get("replies", [])
        if r.get("user") != bot
    ]
    decides = {
        r["id"]
        for r in replies
        if r["author"] == author
        or ctx.config.github.heard(
            r["author"], (thread.get(r["id"]) or {}).get("author_association"), bot
        )
    }
    trusted = [
        r
        for r in replies
        # Over a private repository the session reads only what trusted people wrote.
        if visibility is Visibility.PUBLIC or r["id"] in decides
    ]
    comment = {
        "id": key,
        "path": path,
        "line": entry.get("line"),
        "body": entry["comment"]["body"],
        "replies": trusted,
    }
    _given(inputs, comment, visibility, len(replies) - len(trusted))
    return added, [r | {"decides": r["id"] in decides} for r in trusted]


def _compared(inputs: Path, path: str, then: str | None, final: str | None) -> set[int]:
    """Writes the file at the commented commit and at the final head, and the diff between them.
    Returns the numbers of the lines the diff adds to the final file."""
    for folder, body in (("then", then), ("final", final)):
        if body is not None:
            (inputs / folder / path).parent.mkdir(parents=True, exist_ok=True)
            (inputs / folder / path).write_text(body)
    before, after = (then or "").splitlines(keepends=True), (final or "").splitlines(keepends=True)
    diff = difflib.unified_diff(
        before,
        after,
        f"then/{path}" if then is not None else "/dev/null",
        f"final/{path}" if final is not None else "/dev/null",
    )
    (inputs / "changes.diff").write_text("".join(diff)[:DIFF_LIMIT])
    return {
        n + 1
        for tag, _, _, first, last in difflib.SequenceMatcher(None, before, after).get_opcodes()
        if tag in ("replace", "insert")
        for n in range(first, last)
    }


def _code_alone(ctx: Context, inputs: Path) -> Path:
    """Returns a copy of the reader's inputs without the replies: the comment's file before and
    after and the diff between them. The comment is the bot's own words, given in `issues.json`
    beside nothing anyone else wrote, so a checker holding a login may read it."""
    cross = ctx.store.workdir("outcomes-crosscheck") / "input"
    cross.mkdir()
    for name in ("then", "final"):
        if (inputs / name).is_dir():
            shutil.copytree(inputs / name, cross / name)
    shutil.copy2(inputs / "changes.diff", cross / "changes.diff")
    return cross


def _crosscheck(
    ctx: Context,
    cross: Path,
    comment: Mapping[str, Any],
    reading: dict[str, Any],
    *,
    repo: str,
    holds: Visibility,
) -> dict[str, Any]:
    """Returns the implemented `reading` with the other model's verdict beside it, or an unclear
    reading holding both when that model does not confirm it. Raises when no checker answers."""
    disk.write(
        cross / "issues.json",
        [
            {
                "id": CROSSED,
                "path": comment["path"],
                "line": comment.get("line"),
                "comment": comment["body"],
                "evidence": reading["evidence"],
                "quote": reading["quote"],
            }
        ],
    )
    other = claims.crossed(
        ctx, cross, CROSSCHECK, {CROSSED}, repo=repo, holds=holds, untrusted=False
    )
    crossed = {k: other[CROSSED][k] for k in ("verdict", "reason", "by")}
    if crossed["verdict"] == "confirm":
        return reading | {"crossed": crossed}
    return {
        "verdict": "unclear",
        "reason": f"another model did not confirm it: {crossed['reason']}"[:QUOTE_LIMIT],
        "read": reading,
        "crossed": crossed,
    }


def _given(inputs: Path, comment: Mapping[str, Any], visibility: Visibility, withheld: int) -> None:
    if visibility is Visibility.PRIVATE:
        stage.hold_trusted(inputs, {"comments.json": comment}, {"comments": withheld})
    else:
        disk.write(inputs / "comments.json", comment)


def read_dropped(
    ctx: Context,
    repo: str,
    finding: Mapping[str, Any],
    then: str,
    final: str,
    visibility: Visibility,
) -> dict[str, Any]:
    """Reads the fate of a finding a judge dropped, as a comment made at `then` that was never
    posted, with `final` as the final head. Returns `unchanged` when its line is still there,
    `unclear` when its line is missing or too short to tell, else the outcome reader's verdict,
    which cannot be a rejection since nobody replied. As for a posted comment, an implemented one
    stands only when the second model confirms it."""
    path, line = finding["path"], finding["line"]
    content = contents(ctx.github, repo)
    before, after = content(path, then), content(path, final)
    said = line_of(before, line)
    if said is None:
        return {"verdict": "unclear", "reason": "the line is missing or too short to tell"}
    if still_in(said, after):
        return {"verdict": "unchanged", "reason": "the line is still in the final file"}
    inputs = ctx.store.workdir("drops") / "input"
    inputs.mkdir()
    added = _compared(inputs, path, before, after)
    comment = {
        "id": finding["id"],
        "path": path,
        "line": line,
        "body": publish.rendered(finding),
        "replies": [],
    }
    cross = _code_alone(ctx, inputs)
    _given(inputs, comment, visibility, 0)
    try:
        verdict = claims.stage(
            ctx,
            inputs,
            "followup-outcome",
            _outcome_validator(path, added, []),
            repo=repo,
            holds=visibility,
        )
        reading = {
            k: verdict[k] for k in ("verdict", "reason", "evidence", "quote") if verdict.get(k)
        }
        if verdict["verdict"] == "implemented":
            reading = _crosscheck(ctx, cross, comment, reading, repo=repo, holds=visibility)
        return reading
    finally:
        disk.remove_tree(inputs.parent)
        disk.remove_tree(cross.parent)


def readable(path: Any) -> bool:
    """Returns whether `path` is a nonempty relative path with no `..` part, so it cannot name a
    file outside the tree."""
    return bool(path) and not Path(path).is_absolute() and ".." not in Path(path).parts


def _due_reading(entry: Label, annotation: Mapping[str, Any] | None) -> bool:
    """Returns whether a closed comment whose line changed is due a reading: it is unread, or its
    failed reading may be tried again. A comment a person already read is never due."""
    settled = entry.get("settled")
    if not (
        isinstance(settled, dict)
        and settled.get("final")
        and settled.get("needs_reading")
        and (settled.get("signals") or {}).get("line_changed")
        and entry.get("comment_id")
        and readable(entry.get("path"))
        and not entry.get("deleted")
        and not entry.get("observed_grounds")
    ):
        return False
    current = acceptance.interpretation(entry, annotation) or {}
    if current.get("status") == Standing.CURRENT and current.get("human_reviewed") is True:
        return False
    return pending(settled.get("reader"))


def pending(reader: Mapping[str, Any] | None) -> bool:
    """Returns whether a reading is still to be made: there is none yet, or the last one failed and
    may be tried again now."""
    if reader is None:
        return True
    return (
        reader.get("verdict") == "failed"
        and reader["attempts"] < READ_ATTEMPTS
        and dt.datetime.fromisoformat(reader["after"]) <= dt.datetime.now(dt.UTC)
    )


def failed(earlier: Mapping[str, Any] | None, error: str) -> dict[str, Any]:
    """Returns a failed reading after the `earlier` one, tried again after a wait that doubles each
    time."""
    earlier = earlier or {}
    attempts = earlier.get("attempts", 0) + 1 if earlier.get("verdict") == "failed" else 1
    after = dt.datetime.now(dt.UTC) + READ_WAIT * 2 ** (attempts - 1)
    return {
        "verdict": "failed",
        "error": error[:500],
        "attempts": attempts,
        "after": after.isoformat(timespec="seconds"),
    }


def judge(
    ctx: Context,
    key: str,
    entry: Commented,
    visibility: Visibility,
    *,
    alter: Altered | None = None,
) -> dict[str, Any]:
    """Returns the reading of one comment, an implemented one with the second model's verdict
    beside it, and stores nothing. Raises what the reading's sessions raise."""
    repo, path = key.split("#", 1)[0], entry["path"]
    if path is None:
        raise errors.Error("the comment names no file")
    inputs = ctx.store.workdir("outcomes") / "input"
    inputs.mkdir()
    cross: Path | None = None
    try:
        added, replies = _outcome_inputs(ctx, key, entry, inputs, visibility, alter)
        cross = _code_alone(ctx, inputs)
        verdict = claims.stage(
            ctx,
            inputs,
            "followup-outcome",
            _outcome_validator(path, added, replies),
            repo=repo,
            holds=visibility,
        )
        reading = {
            k: verdict[k] for k in ("verdict", "reason", "evidence", "quote") if verdict.get(k)
        }
        if verdict["verdict"] == "rejected":
            reply = _replied(replies, verdict["quote"]) or {}
            reading |= {"reply": reply.get("id"), "by": reply.get("author")}
        if verdict["verdict"] == "implemented":
            comment = {"path": path, "line": entry.get("line"), "body": entry["comment"]["body"]}
            reading = _crosscheck(ctx, cross, comment, reading, repo=repo, holds=visibility)
        return reading
    finally:
        disk.remove_tree(inputs.parent)
        if cross is not None:
            disk.remove_tree(cross.parent)


def read_outcomes(ctx: Context, limit: int | None = None) -> dict[str, str]:
    """Reads the fate of comments whose line changed by the time their pull request closed.

    A model reads the code and the replies, and its verdict stands only on a quote from the final
    head or from a reply. An unclear reading leaves the comment for a person and is not made again.
    A failed reading is tried again a few times, each after a longer wait."""
    labels = ctx.store.document(LABELS)
    with ctx.store.lock("feedback"):
        annotations = acceptance.annotations(ctx.store)
        waiting = [
            (k, e)
            for k, e in sorted(labels.read({}).items())
            if _due_reading(e, annotations.get(k))
        ][:limit]
        hidden = visibilities(ctx)
        read: dict[str, str] = {}
        for key, entry in waiting:
            visibility = hidden(key.split("#", 1)[0], entry)
            try:
                reading = judge(ctx, key, entry, visibility)
            except errors.Fatal:
                raise
            except errors.OPERATIONAL as error:
                log.info(f"outcome not read: {key}: {error}")
                reading = failed(entry["settled"].get("reader"), str(error))
            except Exception as error:
                # A bug in one comment's reading must not stop the others'.
                log.crashed(f"outcome reading crashed: {key}", error)
                reading = failed(entry["settled"].get("reader"), f"{type(error).__name__}: {error}")
            with labels.mutate({}) as latest:
                now = latest.get(key, {})
                if (now.get("settled") or {}).get("mark") != entry["settled"]["mark"]:
                    continue
                settled = now["settled"] | {"reader": reading}
                if reading["verdict"] in OUTCOMES:
                    outcome, how = OUTCOMES[reading["verdict"]]
                    settled |= {
                        "outcome": outcome,
                        "how": how,
                        "needs_reading": False,
                        "outcome_source": SettledBy.READER,
                    }
                    observe(now, outcome)
                now["settled"] = settled
                now["source_hash"] = revised(now)
            read[key] = OUTCOMES.get(reading["verdict"], (reading["verdict"],))[0]
    return read
