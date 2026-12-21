"""A finding the bot already posted on the pull request is not posted again, whatever the stages
made of its comment: one near the same line, or on the same words of code, that shares 30% of its
word stems with that comment and 25% of its title's."""

import re
from collections.abc import Mapping
from typing import Any

from oakagent.basis import disk, identity, text
from oakagent.findings import Finding, Review
from oakagent.review import quotes, repro
from oakagent.review.run import Run

NEAR = 5
STEM = 5
SAID = 0.3
TITLED = 0.25
FOOTER = re.compile(r"<sub>.*?</sub>", re.S)
TITLE = re.compile(r"\*\*(.+?)\*\*")


def _stems(value: str) -> set[str]:
    return {word[:STEM] for word in text.words(value)}


def _shared(a: str, b: str) -> float:
    return text.jaccard(_stems(a), _stems(b))


def near(finding: Mapping[str, Any], comment: Mapping[str, Any]) -> bool:
    """Returns whether `comment` sits near `finding`: on the same file, at most `NEAR` lines away
    as GitHub numbers it at the head or when it was made, or on the line the finding quotes. The
    quoted line still matches after its number moves."""
    if comment.get("path") != finding["path"]:
        return False
    lines = (comment.get("line"), comment.get("original_line"))
    if any(isinstance(n, int) and abs(n - finding["line"]) <= NEAR for n in lines):
        return True
    rows = (comment.get("diff_hunk") or "").splitlines()
    quote = text.flat(finding.get("quote"))
    return (
        bool(rows)
        and len(quote.replace(" ", "")) >= quotes.MIN_QUOTE
        and quote in text.flat(rows[-1][1:])
    )


def same(finding: Mapping[str, Any], comment: Mapping[str, Any]) -> bool:
    """Returns whether `comment` says `finding` again: at least `SAID` of the body's word stems and
    `TITLED` of the title's are shared."""
    body = FOOTER.sub("", repro.without(comment.get("body")))
    title = TITLE.match(body.strip())
    said = f"{finding.get('title', '')}\n{finding['body']}"
    return (
        _shared(said, body) >= SAID
        and _shared(finding.get("title", ""), title.group(1) if title else "") >= TITLED
    )


def check(run: Run, current: Review, me: identity.Identity) -> Review:
    """Suppresses each finding the bot already posted, naming its comment, and keeps the rest.
    The `repeats.json` record lists the findings checked and the ones dropped."""
    inline = disk.read(run.root / "comments.json", {}).get("inline", [])
    own = [c for c in inline if identity.is_self(c, me)]
    # The bot's comments on the pull requests below this one, or sharing its commits, are on the
    # same code.
    own += disk.read(run.root / "stack-comments.json", [])
    keep: list[Finding] = []
    dropped: list[dict[str, Any]] = []
    for finding in current["post"]:
        said = next(
            (
                c
                for c in own
                if finding.get("scope") != "pr" and near(finding, c) and same(finding, c)
            ),
            None,
        )
        if said is None:
            keep.append(finding)
            continue
        at = f"{said['path']}:{said.get('line') or said.get('original_line')}"
        if said.get("pull"):
            at += f" on #{said['pull']}"
        dropped.append(
            {
                "id": finding["id"],
                "finding": finding["body"],
                "reason": f"repeats the bot's own comment {said['id']} at {at}",
                "repeats": said["id"],
                "pull": said.get("pull"),
            }
        )
    disk.write(
        run.root / "repeats.json",
        {"checked": [c["id"] for c in current["post"]], "dropped": dropped},
    )
    return {**current, "post": keep, "suppressed": [*current["suppressed"], *dropped]}
