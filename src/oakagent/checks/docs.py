"""The doc comments a pull request adds that a reader would ask to fix, kept in one review body.

The rules in `review.doc_comments` only point at candidates; a model reads each block beside the
item it documents and keeps each block a maintainer would change, with a rewrite. A contradiction
between a doc and its code is the review's finding, not this check's.
"""

import hashlib
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent import prompts, signature
from oakagent.basis import clock, disk, errors
from oakagent.basis.markdown import code, inline
from oakagent.basis.privacy import Visibility
from oakagent.basis.store import Document
from oakagent.basis.text import flat
from oakagent.checks import sweep, typos
from oakagent.checks.service import Phase, Service, at
from oakagent.config import Config
from oakagent.review import doc_comments
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

DOCUMENT = "docs"
MARKER = "<!-- oakagent:docs -->"
ROOM = 60000
DOC = re.compile(r"^\s*//[/!]")
BODY_LINES = 40


def blocks(patch: str, head: Path, limit: int) -> list[dict[str, Any]]:
    """Returns each Rust doc block that has a line the patch adds, with the item it documents and
    the start of that item's body, read from the checked-out head."""
    added: dict[str, set[int]] = {}
    for path, number, _ in typos.added(patch):
        if path.endswith(".rs"):
            added.setdefault(path, set()).add(number)
    hints: dict[tuple[str, str], list[str]] = {}
    for finding in doc_comments.analyze(patch):
        if finding.get("file"):
            hints.setdefault((finding["file"], finding["item"]), []).append(finding["rule"])
    found: list[dict[str, Any]] = []
    for path, numbers in sorted(added.items()):
        file = head / path
        if not file.is_file():
            continue
        lines = file.read_text(errors="replace").splitlines()
        for start, end in _spans(lines):
            if not numbers & set(range(start + 1, end + 1)):
                continue
            after = lines[end : end + BODY_LINES]
            item = next((t for t in after if t.strip() and not t.strip().startswith("#")), "")
            found.append(
                {
                    "file": path,
                    "line": start + 1,
                    "doc": "\n".join(lines[start:end]),
                    "code": "\n".join(after),
                    "hints": hints.get((path, item.strip()[:80]), []),
                }
            )
    return found[:limit]


def _spans(lines: list[str]) -> Iterator[tuple[int, int]]:
    """Yields each run of doc comment lines as a half-open range of indexes."""
    i = 0
    while i < len(lines):
        if DOC.match(lines[i]):
            start = i
            while i < len(lines) and DOC.match(lines[i]):
                i += 1
            yield start, i
        else:
            i += 1


def fingerprint(block: Mapping[str, Any]) -> str:
    """Returns a key that is the same for the same doc in the same file, whatever line it moved
    to, so one block in a stack of pull requests is pointed out once."""
    return hashlib.sha256(f"{block['file']}\n{block['doc']}".encode()).hexdigest()[:16]


def validate(value: Any, work: Path) -> Any:
    """Accepts the reader's answer only when each item has an integer line and a non-blank file,
    quote, problem and rewrite."""
    items = value.get("docs") if isinstance(value, dict) else None
    keys = ("file", "quote", "problem", "rewrite")
    if not isinstance(items, list) or any(
        not isinstance(i, dict)
        or type(i.get("line")) is not int
        or not all(isinstance(i.get(k), str) and i[k].strip() for k in keys)
        for i in items
    ):
        raise errors.ContractError("docs is a list of file, line, quote, problem and rewrite")
    return value


def refusal(item: Mapping[str, Any], by: Mapping[tuple[str, int], Mapping[str, Any]]) -> str | None:
    """Returns why a reported problem is not shown, or None when it is shown."""
    block = by.get((item["file"], item["line"]))
    if block is None:
        return "not the first line of a doc block this pull request adds"
    if flat(item["quote"]) not in flat(_prose(block["doc"])):
        return "the quote is not in that doc block"
    if flat(item["rewrite"]) == flat(item["quote"]):
        return "the rewrite changes nothing"
    return None


def _prose(doc: str) -> str:
    return "\n".join(re.sub(r"^\s*//[/!]\s?", "", line) for line in doc.splitlines())


def body(items: list[dict[str, Any]], *, config: Config) -> str:
    """Lists every item by file. Only the size a comment may have cuts the list short."""
    sign = signature.footer(config=config)
    parts, current, left = ["Doc comments in what this pull request adds:"], None, len(items)
    for item in items:
        head = [f"\n{code(item['file'])}"] if item["file"] != current else []
        row = [
            *head,
            f'- l.{item["line"]}: "{inline(item["quote"])}". {inline(item["problem"])}',
            f"  Suggested: {inline(item['rewrite'])}",
        ]
        if sum(map(len, parts + row)) + len(parts) + len(row) > ROOM:
            parts.append(f"\nand {left} more.")
            break
        parts, current, left = parts + row, item["file"], left - 1
    return "\n".join(parts) + f"\n\n{sign}\n{MARKER}"


def read(
    pipeline: Pipeline, offered: list[dict[str, Any]], *, holds: Visibility
) -> list[dict[str, Any]]:
    """Returns the problems a model reports in the `offered` doc blocks. The model sees only the
    blocks, not the repository."""
    ctx = pipeline.ctx
    work = ctx.store.workdir(DOCUMENT)
    inputs = work / "input"
    inputs.mkdir()
    disk.write(inputs / "blocks.json", offered)
    prompt = prompts.message("comment-docs", bot=ctx.config.identity.login)
    try:
        return ctx.agent.run(
            inputs,
            "comment-docs",
            prompt,
            validate,
            with_references=False,
            holds=holds,
            schema="comment-docs",
        )[0]["docs"]
    finally:
        disk.remove_tree(work)


def pointed(document: Document, key: str) -> set[str]:
    """Returns the fingerprints of the blocks this check already showed on other pull
    requests of the same repository. A fingerprint is a path and its text, which two
    repositories can share."""
    repo = key.rsplit("#", 1)[0]
    return {
        mark
        for other, entry in document.read({}).items()
        if other != key and other.rsplit("#", 1)[0] == repo and entry.get("published")
        for mark in entry.get("shown", [])
    }


def read_head(
    pipeline: Pipeline,
    snapshot: Snapshot,
    source: Path,
    previous: Mapping[str, Any],
    *,
    holds: Visibility,
) -> dict[str, Any]:
    """Reads the doc blocks the head adds and returns the entry to record: the items kept and the
    review body listing them, the ones refused with the reason, and `previous` moved into the
    history. Blocks already shown on another pull request are not offered again."""
    ctx = pipeline.ctx
    seen = pointed(ctx.store.document(DOCUMENT), snapshot.key)
    settings = ctx.config.docs
    patch = (source / "diff.patch").read_text(errors="replace")
    every = blocks(patch, source / "head", settings.max_blocks)
    offered = [b for b in every if fingerprint(b) not in seen]
    by = {(b["file"], b["line"]): b for b in offered}
    reported = read(pipeline, offered, holds=holds) if offered else []
    kept: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for item in reported:
        shown = {k: item[k] for k in ("file", "line", "quote", "problem", "rewrite")}
        if reason := refusal(item, by):
            refused.append(shown | {"reason": reason})
        elif len(kept) >= settings.max_items:
            refused.append(shown | {"reason": "past the most a pull request is shown"})
        else:
            kept.append(shown)
    earlier = (
        [{k: previous[k] for k in ("head", "at", "items") if k in previous}] if previous else []
    )
    return {
        "head": snapshot.head,
        "at": clock.now(),
        "offered": len(offered),
        "repeated": len(every) - len(offered),
        "items": kept,
        "refused": refused,
        "shown": sorted({fingerprint(by[(i["file"], i["line"])]) for i in kept}),
        "body": body(kept, config=ctx.config) if kept else None,
        "run": str(source),
        "history": previous.get("history", []) + earlier,
    }


def run(pipeline: Pipeline, queue: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Lists the doc comments of at most `per_tick` pull requests, as `sweep.listed` does."""
    return sweep.listed(
        pipeline, queue, pipeline.ctx.config.docs, DOCUMENT, "doc comments", MARKER, read_head
    )


def _line(key: str, entry: Mapping[str, Any]) -> str:
    sent = entry["body"] and entry.get("published") == entry["body"]
    state = "posted" if sent else "recorded"
    return f"doc comments {state}: {at(key, entry)} ({len(entry['items'])})"


SERVICE = Service("doc comments", Phase.AFTER, lambda pipeline, queue: run(pipeline, queue), _line)
