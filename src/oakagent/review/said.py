"""The comments people wrote on a pull request after its review read the comments, and the
findings those comments already make. The curator weighed every comment the run read. A comment
written while the run went on is weighed here, just before the post, by the same rule: a defect
is reported once.

Only trusted people's comments are weighed, as by the curator: anyone may write on a public pull
request, and a comment that covers a finding drops it."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import prompts
from oakagent.basis import disk, errors, identity, text
from oakagent.basis.privacy import Visibility
from oakagent.findings import Finding
from oakagent.review.context import Context
from oakagent.review.pack import trusted_comment
from oakagent.review.run import Run

STAGE = "comment-said"
QUOTE_LIMIT = 500
# A cover quotes at least this many words, so a word common to any comment does not drop a finding.
QUOTE_WORDS = 3
KINDS = {
    "inline": "pulls/{}/comments",
    "conversation": "issues/{}/comments",
    "reviews": "pulls/{}/reviews",
}


def later(ctx: Context, run: Run) -> dict[str, list[dict[str, Any]]]:
    """Returns the people's comments, conversation messages and review bodies the run did not
    read, by kind. Returns nothing when the run kept no record of the comments it read."""
    seen = disk.read(run.root / "comments.json", None)
    if seen is None:
        return {}
    repo, number = run.snapshot.repo, run.snapshot.number
    found: dict[str, list[dict[str, Any]]] = {}
    for kind, path in KINDS.items():
        read = {c.get("id") for c in seen.get(kind, [])}
        new = [
            c
            for c in ctx.github.pages(f"/repos/{repo}/{path.format(number)}")
            if c.get("id") not in read
            and (c.get("body") or "").strip()
            and not identity.is_self(c, ctx.identity)
            and (c.get("user") or {}).get("type") != "Bot"
        ]
        if new:
            found[kind] = new
    return found


def _shown(item: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("id", "path", "line", "author_association", "created_at", "body")
    return {k: item[k] for k in keys if item.get(k) is not None} | {"author": identity.author(item)}


def validate(value: Any, work: Path) -> Any:
    """Checks the stage's reply: a list of items, each with an `id`, a `quote` and the `comment` it
    names. Raises `ContractError` for any other shape."""
    items = value.get("said") if isinstance(value, dict) else None
    if not isinstance(items, list) or any(
        not isinstance(i, dict)
        or not all(isinstance(i.get(k), str) and i[k].strip() for k in ("id", "quote"))
        or not isinstance(i.get("comment"), (int, str))
        for i in items
    ):
        raise errors.ContractError("said is a list of id, comment and quote")
    return value


def covered(
    ctx: Context,
    survivors: Sequence[Finding],
    spoken: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    holds: Visibility,
) -> dict[str, dict[str, Any]]:
    """Returns each finding a trusted person already said, by ID, with the comment and the words
    in it that say it. A cover that does not quote its comment word for word is discarded."""
    shown = {
        kind: [_shown(c) for c in items if trusted_comment(ctx, c)]
        for kind, items in spoken.items()
    }
    bodies = {str(c["id"]): c["body"] for items in shown.values() for c in items}
    if not bodies:
        return {}
    keys = ("id", "path", "line", "title", "body", "quote")
    work = ctx.store.workdir("said")
    inputs = work / "input"
    inputs.mkdir()
    shown_findings = [{k: v for k, v in f.items() if k in keys} for f in survivors]
    disk.write(inputs / "findings.json", shown_findings)
    disk.write(inputs / "comments-trusted.json", shown)
    prompt = prompts.message(STAGE, bot=ctx.config.identity.login)
    try:
        result = ctx.agent.run(
            inputs, STAGE, prompt, validate, with_references=False, holds=holds, schema=STAGE
        )
    finally:
        disk.remove_tree(work)
    ids = {f["id"] for f in survivors}
    covers: dict[str, dict[str, Any]] = {}
    for item in result[0]["said"]:
        comment, quote = str(item["comment"]), text.flat(item["quote"])
        if (
            item["id"] in ids
            and comment in bodies
            and len(quote.split()) >= QUOTE_WORDS
            and len(quote) <= QUOTE_LIMIT
            and quote in text.flat(bodies[comment])
        ):
            covers[item["id"]] = {"comment": comment, "quote": item["quote"]}
    return covers
