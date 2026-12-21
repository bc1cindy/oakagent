"""Architecture decision records, read as the repository's standing decisions."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from oakagent.basis import errors, okf, repository, text

LINKED = re.compile(r"(?<![^)\s])(?:(?!\]\()[^)\s])*+\]\(([^)\s]++)\)")
HEADING = re.compile(r"^(#{1,6})[ \t]++(|.*?[^ \t])[ \t]*+#*+[ \t]*+$")
NUMBERED = re.compile(r"^(?:ADR[- ]?)?\d+[ \t]*[:.\-][ \t]*", re.I)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
BULLET = re.compile(r"^\s*[-*+]\s+status\s*:", re.I)
DECORATION = re.compile(r"^(?:[-*+]\s+)?[*_]*(?:status\s*:)?[*_\s]*", re.I)
STATUSES = {
    "accepted": "stable",
    "approved": "stable",
    "adopted": "stable",
    "proposed": "draft",
    "draft": "draft",
    "superseded": "deprecated",
    "deprecated": "deprecated",
    "rejected": None,
}


@dataclass(frozen=True)
class Record:
    """One decision record. `status` is the concept status (`stable`, `draft` or `deprecated`), None
    for a rejected record, and `first` and `last` are the lines its decision text spans."""

    path: str
    number: int | None
    title: str
    status: str | None
    decision: str
    first: int
    last: int
    successor: str | None


@dataclass(frozen=True)
class Found:
    """The records read from a repository, rejected ones left out, and a warning for each file that
    does not parse as a record."""

    records: tuple[Record, ...]
    warnings: tuple[dict[str, str], ...]


def is_record(path: str) -> bool:
    """Returns whether a file under a decisions folder holds a record. Index files, templates and
    the `0000-` record are not decisions."""
    name = PurePosixPath(path).name.lower()
    return name not in {"readme.md", "index.md", "template.md"} and not name.startswith("0000-")


def parse(path: str, text: str) -> Record:
    """Parses a record's title, concept status and decision text. A status in the front matter wins
    over one in the body."""
    lines = text.removeprefix("﻿").replace("\r", "").split("\n")
    start = 0
    said = None
    if lines[0].rstrip() == "---":
        _, body = okf.parts("\n".join(lines))
        start = len(lines) - len(body.split("\n"))
        said = okf.frontmatter("\n".join(lines)).get("status")
    headings = [
        (i, len(m[1]), m[2])
        for i, line in enumerate(lines)
        if i >= start and (m := HEADING.match(line))
    ]
    if said is None:
        under = _span(lines, headings, {"status"})
        said = lines[under[0] - 1] if under else None
    if said is None:
        end = next((i for i, level, _ in headings if level > 1), len(lines))
        said = next((line for line in lines[start:end] if BULLET.match(line)), None)
    word = re.match(r"\w+", DECORATION.sub("", str(said or "").strip()).lower())
    if not word or word[0] not in STATUSES:
        raise errors.ContractError("no recognised status")
    status = STATUSES[word[0]]
    link = LINKED.search(str(said))
    successor = link[1] if word[0] == "superseded" and link else None
    span = _span(lines, headings, {"decision", "decision outcome"})
    if span is None:
        raise errors.ContractError("no decision section")
    first, last = span
    title = next((NUMBERED.sub("", t) for _, level, t in headings if level == 1), "")
    number = re.match(r"\d+", PurePosixPath(path).name)
    return Record(
        path,
        int(number[0]) if number else None,
        title,
        status,
        "\n".join(lines[first - 1 : last]),
        first,
        last,
        successor,
    )


def _span(
    lines: list[str], headings: list[tuple[int, int, str]], names: set[str]
) -> tuple[int, int] | None:
    """Returns the 1-based inclusive lines under the first heading named in `names`, with blank
    edges trimmed."""
    for n, (i, level, title) in enumerate(headings):
        if title.lower() not in names:
            continue
        end = next((j for j, lv, _ in headings[n + 1 :] if lv <= level), len(lines))
        body = [k for k in range(i + 1, end) if lines[k].strip()]
        return (body[0] + 1, body[-1] + 1) if body else None
    return None


def discover(git: repository.Repository, sha: str, patterns: Sequence[str]) -> Found:
    """Returns the parsed records at `sha` that match `patterns`, leaving out rejected ones."""
    records, warnings = [], []
    for path in git.git("ls-tree", "-r", "-z", "--name-only", sha).split("\0"):
        if not (path and is_record(path) and any(_matches(path, p) for p in patterns)):
            continue
        try:
            record = parse(path, git.blob(sha, path))
        except errors.ContractError as error:
            warnings.append({"document": path, "error": str(error)})
            continue
        if record.status:
            records.append(record)
    records.sort(key=lambda r: (r.number is None, r.number or 0, r.path))
    return Found(tuple(records), tuple(warnings))


def _matches(path: str, pattern: str) -> bool:
    """Returns whether `path` matches `pattern`. Each pattern segment matches one path segment, so
    `*` never crosses a `/`."""
    parts, wanted = path.split("/"), pattern.split("/")
    return len(parts) == len(wanted) and all(map(fnmatchcase, parts, wanted))


def in_force(found: Found) -> list[Record]:
    """Returns the accepted records, the only ones a review is held to."""
    return [r for r in found.records if r.status == "stable"]


def source_url(record: Record, web: str, sha: str) -> str:
    """Returns the link to the record's decision lines at `sha`, so the link keeps pointing at the
    text reviewed."""
    return f"{web}/blob/{sha}/{record.path}#L{record.first}-L{record.last}"


def concept(record: Record, web: str, sha: str, at: str) -> str:
    """Returns the record as a lenient OKF `decision` concept whose guidance cites its lines at
    `sha`."""
    url = source_url(record, web, sha)
    sentence = re.split(r"(?<=[.!?])\s", " ".join(record.decision.split()), maxsplit=1)[0]
    front = [
        "type: decision",
        f"title: {json.dumps(record.title)}",
        f"description: {json.dumps(sentence)}",
        f"status: {record.status}",
        f"generated:\n  by: process:oakagent\n  at: {at}",
        f"sources:\n  - resource: {url}",
    ]
    items = [f"- {item} [^1]" for item in _items(record.decision)]
    return (
        "---\n"
        + "\n".join(front)
        + "\n---\n# Guidance\n\n"
        + "\n".join(items)
        + f"\n\n[^1]: {url}\n"
    )


def digest(records: Sequence[Record]) -> str:
    """Returns a digest of the records' paths, statuses and decision texts. A change to any of them
    changes the digest, and the decisions check runs again."""
    return text.digest([(r.path, r.status, r.decision) for r in records])


def sentences(decision: str) -> list[str]:
    """Returns the decision text's sentences, each on one line. The end of a paragraph or list item
    ends a sentence too."""
    return [
        " ".join(s.split())
        for item in _items(decision)
        for s in re.split(r"(?<=[.!?])\s+", item)
        if s.strip()
    ]


def _items(decision: str) -> list[str]:
    """Returns the paragraphs and list items, each joined onto one line."""
    items: list[list[str]] = []
    fresh = True
    for line in decision.split("\n"):
        if not line.strip():
            fresh = True
        elif fresh or ITEM.match(line):
            items.append([ITEM.sub("", line).strip()])
            fresh = False
        else:
            items[-1].append(line.strip())
    return [" ".join(item) for item in items]
