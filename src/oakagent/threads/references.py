"""What a message means by another pull request or issue of its repository: `#N`, `owner/repo#N`,
or a link to one or to one of its comments. Each is read with its title and the threads the bot
spoke in there, cut to the words of the bot and trusted people."""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from oakagent.basis import errors, github, identity
from oakagent.review import repro

LIMIT = 3
CHARS = repro.LOG_CHARS
PATTERN = re.compile(
    r"https://github\.com/(?P<linked>[\w.-]+/[\w.-]+)/(?:issues|pull)/(?P<page>\d+)[^\s#)>\]]*"
    r"(?:#(?:issuecomment-(?P<comment>\d+)|(?:discussion_)?r(?P<inline>\d+)))?"
    r"|(?<![\w&/])(?P<named>[\w.-]{1,100}/[\w.-]{1,100})?#(?P<number>\d+)\b"
)


class Reference(NamedTuple):
    """A pull request or issue, and the conversation comment or review comment a link points at."""

    number: int
    comment: int | None = None
    inline: int | None = None


def found(texts: Iterable[str], repo: str, number: int) -> list[Reference]:
    """Returns the first `LIMIT` distinct references in `texts` to pull requests or issues of
    `repo` other than `number`. References to other repositories are left out."""
    refs: dict[Reference, None] = {}
    for text in texts:
        for match in PATTERN.finditer(text):
            if (match["linked"] or match["named"] or repo).lower() != repo.lower():
                continue
            comment, inline = (int(v) if v else None for v in match.group("comment", "inline"))
            ref = Reference(int(match["page"] or match["number"]), comment, inline)
            if ref.number != number:
                refs[ref] = None
            if len(refs) == LIMIT:
                return list(refs)
    return list(refs)


def gathered(
    client: github.Client,
    repo: str,
    refs: Sequence[Reference],
    bot: str,
    heard: Callable[[Mapping[str, Any]], bool],
) -> list[dict[str, Any]]:
    """Returns what each reference records, as `read` gives it. One that cannot be read, such as a
    number nothing has, or one that gives nothing `heard` keeps, is left out."""
    given = []
    for ref in refs:
        try:
            value = read(client, repo, ref, bot, heard)
        except errors.Error:
            continue
        if value["title"] or value["messages"]:
            given.append(value)
    return given


def read(
    client: github.Client,
    repo: str,
    ref: Reference,
    bot: str,
    heard: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any]:
    """Returns a reference's title and the messages `heard` keeps of its threads, the latest
    `CHARS` characters of them. A link to a comment gives that comment's thread: its review thread,
    or the conversation up to it. A bare number gives the threads the bot spoke in. The title is
    `None` unless `heard` keeps its author."""
    item = client.get(f"/repos/{repo}/issues/{ref.number}")
    pull = "pull_request" in item
    conversation = sorted(
        client.pages(f"/repos/{repo}/issues/{ref.number}/comments"),
        key=lambda c: c.get("created_at") or "",
    )
    inline = client.pages(f"/repos/{repo}/pulls/{ref.number}/comments") if pull else []

    def root(c: Mapping[str, Any]) -> Any:
        return c.get("in_reply_to_id") or c["id"]

    if ref.inline is not None:
        roots = {root(c) for c in inline if c["id"] == ref.inline}
        conversation = []
    elif ref.comment is not None:
        ids = [c["id"] for c in conversation]
        conversation = conversation[: ids.index(ref.comment) + 1] if ref.comment in ids else []
        roots = set()
    else:
        roots = {root(c) for c in inline if identity.author(c) == bot}
        if all(identity.author(c) != bot for c in conversation):
            conversation = []
    threads = [said(c, root(c)) for c in inline if root(c) in roots and heard(c)]
    threads += [said(c, None) for c in conversation if heard(c)]
    return {
        "ref": f"#{ref.number}",
        "number": ref.number,
        "kind": "pull request" if pull else "issue",
        "title": item.get("title") if heard(item) else None,
        "url": item.get("html_url"),
        "messages": latest(sorted(threads, key=lambda m: m["at"] or "")),
    }


def said(c: Mapping[str, Any], thread: Any) -> dict[str, Any]:
    """Returns a comment as a reference gives it: `thread` is the id of its review thread's first
    comment, or `None` in the conversation."""
    return {
        "id": str(c["id"]),
        "thread": thread,
        "path": c.get("path"),
        "author": identity.author(c),
        "body": c.get("body") or "",
        "at": c.get("created_at"),
    }


def latest(messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns the latest messages that fit in `CHARS` characters, the earliest of them cut at its
    start."""
    kept, room = [], CHARS
    for message in reversed(messages):
        if room <= 0:
            break
        kept.append(message | {"body": message["body"][-room:]})
        room -= len(kept[-1]["body"])
    return kept[::-1]
