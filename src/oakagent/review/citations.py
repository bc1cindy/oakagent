"""The wording a finding rests on: words copied from a file of the reviewed commit or of a public
context repository, checked against the snapshot the sample read and shown as a quotation linked
to that exact commit. Nothing here judges whether the finding holds; a citation only shows why it
was made. Not to be confused with a finding's `quote`, the code at its anchor (see `quotes`)."""

import re
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent.basis import text
from oakagent.basis.markdown import inline
from oakagent.findings import Finding

CITATIONS = 2
LINES = 3
CHARS = 400
# Fewer words than this can be cut from a sentence that says the opposite, as "be set" from "must
# not be set"; a shorter citation stands only as a whole line.
SHORTEST = 20
# A citation is public text in a comment: it must not notify anyone or end the comment's markup.
UNSAFE = re.compile(r"(?<![\w.`])@[A-Za-z0-9]|<!--|</?details|```")
# A path that reads the same in a link's text and in its URL.
PATH = re.compile(r"[A-Za-z0-9._+/-]+")


def sources(inputs: Path, repo: str, sha: str, context: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Returns the trees a sample read, by repository: the reviewed commit under `repo/` and each
    public context repository under `context/`. A private context repository informs a review, but
    its words are never shown in one. An entry that does not say it is public is taken as
    private."""
    found = {repo: {"tree": inputs / "repo", "sha": sha}}
    for entry in context:
        if entry.get("private") is False:
            tree = inputs / "context" / entry["repo"].replace("/", "-")
            found[entry["repo"]] = {"tree": tree, "sha": entry["sha"]}
    return found


def refusal(citation: Any, known: Mapping[str, Any]) -> str | None:
    """Returns the reason this citation cannot be shown, or None when its words stand at its
    lines."""
    if not isinstance(citation, dict):
        return "a citation is an object"
    repo, path, words = citation.get("repo"), citation.get("path"), citation.get("text")
    line = citation.get("line")
    end = citation.get("end", line)
    if not isinstance(repo, str) or repo not in known:
        return f"{repo!r} is neither the reviewed repository nor a public context repository"
    if (
        not isinstance(path, str)
        or not PATH.fullmatch(path)
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
    ):
        return "the path must be relative to the repository"
    if type(line) is not int or type(end) is not int or not 1 <= line <= end:
        return "line and end must be positive line numbers, end not before line"
    if end - line + 1 > LINES:
        return f"a citation spans at most {LINES} lines"
    if not isinstance(words, str) or not text.flat(words):
        return "a citation needs its words"
    if len(text.flat(words)) > CHARS:
        return f"a citation is at most {CHARS} characters"
    if UNSAFE.search(words):
        return "the words would mention someone or break the comment's markup"
    tree = known[repo]["tree"]
    file = (tree / path).resolve()
    if not file.is_relative_to(tree.resolve()) or not file.is_file():
        return "no such file in the snapshot"
    lines = text.git_lines(file.read_bytes())
    if end > len(lines):
        return "the lines are past the end of the file"
    cited = lines[line - 1 : end]
    if text.flat(words) not in text.flat(" ".join(cited)):
        return "the words are not at those lines"
    if len(text.flat(words)) < SHORTEST and text.flat(words) not in map(text.flat, cited):
        return f"a citation quotes at least {SHORTEST} characters, or a whole line"
    return None


def settle(result: dict[str, Any], known: Mapping[str, Any]) -> dict[str, Any]:
    """Keeps each finding's citations whose words stand where they say, and records why the
    others went. `known` maps a repository to the `tree` the sample read and its `sha`. A citation
    that does not match is dropped, but its finding is kept."""
    for finding in result["post"]:
        if "citations" not in finding:
            continue
        given = finding.pop("citations")
        given = given if isinstance(given, list) else [given]
        kept, refused = [], []
        for citation in given:
            reason = (
                refusal(citation, known)
                if len(kept) < CITATIONS
                else f"at most {CITATIONS} citations"
            )
            if reason:
                refused.append(reason)
                continue
            kept.append(
                {
                    "repo": citation["repo"],
                    "sha": known[citation["repo"]]["sha"],
                    "path": citation["path"],
                    "line": citation["line"],
                    "end": citation.get("end", citation["line"]),
                    "text": text.flat(citation["text"]),
                }
            )
        if kept:
            finding["citations"] = kept
        if refused:
            finding["citations_refused"] = refused
    return result


def reference(citation: Mapping[str, Any], web: str = "https://github.com") -> str:
    """Returns the Markdown link to the cited lines at the cited commit on the GitHub at `web`,
    labeled with the short commit and the path."""
    start, end = citation["line"], citation["end"]
    lines = f"L{start}" + (f"-L{end}" if end != start else "")
    repo, sha, path = citation["repo"], citation["sha"], citation["path"]
    url = f"{web}/{repo}/blob/{sha}/{path}#{lines}"
    return f"[{repo}@{sha[:7]} · {path}#{lines}]({url})"


# A quoted line that starts like a heading, list item, quote or rule would render as one inside the
# blockquote: a code comment's `# text` became a large heading.
BLOCK_START = re.compile(r"(?:#{1,6}|[-+*>]|[-=_]{3,}|\*{3,})(?=\s|$)|>")
ORDERED_START = re.compile(r"(\d{1,9})([.)])(?=\s|$)")


def _text(text: str) -> str:
    """Escapes `text` so a blockquote line renders it as plain words, never as its own block."""
    text = inline(text)
    if BLOCK_START.match(text):
        return "\\" + text
    return ORDERED_START.sub(r"\1\\\2", text, count=1)


def block(citations: list[Mapping[str, Any]], web: str = "https://github.com") -> str:
    """Returns the citations as blockquotes to append to a comment. `SHOWN` matches this exact form,
    so `without` can strip it again."""
    return "".join(f"\n\n> {_text(c['text'])}\n>\n> — {reference(c, web)}" for c in citations)


# The citations `block` appends to a comment, at its end or just before its signature. A
# quotation in the finding's own words does not match, since no link to a commit follows it.
SHOWN = re.compile(
    r"(?:\n\n> [^\n]*\n>\n> — \[[^\]\n]*\]\(https://[^\s/)]+/[^\s/)]+/[^\s/)]+/blob/[^\s)]+\))+"
    r"(?=(?:\n\n<sub>.*</sub>)?\s*\Z)",
    re.S,
)


def without(body: str) -> str:
    """Strips the citations `block` appended to the comment."""
    return SHOWN.sub("", body)


def anchored(citation: Mapping[str, Any], finding: Mapping[str, Any], repo: str | None) -> bool:
    """Returns whether the inline comment already sits on the cited lines, which GitHub shows
    above it."""
    return (citation["repo"], citation["path"]) == (repo, finding.get("path")) and citation[
        "line"
    ] <= finding.get("line", 0) <= citation["end"]


def blocks(
    final: list[Finding],
    candidates: list[dict[str, Any]],
    leaks: Callable[[str], bool] = lambda words: False,
    repo: str | None = None,
    web: str = "https://github.com",
) -> dict[str, str]:
    """Returns the citations to show under each final finding, by ID. A finding the reconciling
    stages moved to another anchor is no longer the claim its citations were copied for, so it
    gets none. A citation of the lines the comment is anchored on would repeat them, so it is
    left out. A citation that carries private corpus text is never shown."""
    cited = {c["id"]: c for c in candidates if isinstance(c.get("citations"), list) and c.get("id")}
    shown = {}
    for finding in final:
        origin = cited.get(finding["id"])
        if origin and (origin.get("path"), origin.get("line")) == (
            finding.get("path"),
            finding.get("line"),
        ):
            kept = [
                c
                for c in origin["citations"]
                if not leaks(c["text"]) and not anchored(c, finding, repo)
            ]
            if kept:
                shown[finding["id"]] = block(kept, web)
    return shown
