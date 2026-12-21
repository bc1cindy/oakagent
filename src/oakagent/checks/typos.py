"""Writing mistakes in the prose and comments a pull request adds, kept in one review body."""

import json
import re
import shutil
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent import prompts, signature
from oakagent.basis import clock, diff, disk, errors, identity, log, process, stage
from oakagent.basis.github import Client
from oakagent.basis.markdown import code, inline
from oakagent.basis.privacy import Visibility
from oakagent.basis.sandbox import Network
from oakagent.checks import sweep
from oakagent.checks.service import Phase, Service, at
from oakagent.config import Config
from oakagent.review.context import Context
from oakagent.review.pipeline import Pipeline
from oakagent.snapshot import Snapshot

DOCUMENT = "typos"
ROOM = 60000
MARKER = "<!-- oakagent:typos -->"
PROSE = (".md", ".markdown", ".txt")
COMMENT = {
    ".rs": r"\s*(?://[/!]?)\s?(.*)",
    ".nix": r"\s*#\s?(.*)",
    ".sh": r"\s*#(?!!)\s?(.*)",
    ".toml": r"\s*#\s?(.*)",
    ".yml": r"\s*#\s?(.*)",
    ".yaml": r"\s*#\s?(.*)",
}
SPELLCHECKED = ("_typos.toml", "typos.toml", ".typos.toml")
CHECK_SECONDS = 120
UNQUOTED = (
    r"(?:^|;)\s*+(?:[-*]\s++)?(?:l\.?\s*(\d+)\s*[:\-\u2013]\s*+)?"
    r"([^\"“`;→]+?)(?<!\s)\s*(?:→|->|=>)"
)


def added(patch: str) -> Iterator[tuple[str, int, str]]:
    """Yields each line a patch adds, as (file, line number, text)."""
    for file in diff.files(patch):
        for line in file.lines():
            if file.new and line.old is None and line.new is not None:
                yield file.new, line.new, line.text.removesuffix("\r")


def fenced(body: str) -> set[int]:
    """Returns the line numbers inside a code block, its fences included."""
    inside, found = False, set()
    for number, row in enumerate(body.split("\n"), 1):
        if row.strip().startswith("```"):
            inside = not inside
            found.add(number)
        elif inside:
            found.add(number)
    return found


def offered(patch: str, head: Path, limit: int) -> list[dict[str, Any]]:
    """Returns the added lines worth reading: prose outside code blocks, and comments of at
    least three words."""
    rows: list[dict[str, Any]] = []
    blocks: dict[str, set[int]] = {}
    for path, number, line in added(patch):
        suffix = Path(path).suffix
        if lockfile(path) or not line.strip():
            continue
        if suffix in PROSE:
            if path not in blocks:
                file = head / path
                blocks[path] = fenced(file.read_text(errors="replace")) if file.is_file() else set()
            if number not in blocks[path]:
                rows.append({"file": path, "line": number, "text": line})
        elif suffix in COMMENT:
            match = re.fullmatch(COMMENT[suffix], line)
            if match and len(match.group(1).split()) >= 3:
                rows.append({"file": path, "line": number, "text": line})
    return rows[:limit]


# What `typos` exits with when it finds one.
FOUND = 2


def configured(head: Path) -> bool:
    """Returns whether the repository runs `typos`: a `typos` config file at the root, or a
    mention of `typos` in a file under `nix/` or `.github/workflows/`."""
    if any((head / name).is_file() for name in SPELLCHECKED):
        return True
    return any(
        "typos" in path.read_text(errors="replace")
        for folder in ("nix", ".github/workflows")
        if (head / folder).is_dir()
        for path in (head / folder).rglob("*")
        if path.is_file()
    )


def misspelled(ctx: Context, head: Path, files: Collection[str]) -> dict[tuple[str, int], set[str]]:
    """Returns the words the repository's own spelling check reports, by file and line, when the
    repository has such a check. The check reads the pull request's files and configuration, so
    it runs in the sandbox with no network."""
    if not configured(head):
        return {}
    binary = shutil.which("typos")
    if binary is None:
        log.info("typos is not on PATH; the repository's spelling check is skipped")
        return {}
    found: dict[tuple[str, int], set[str]] = {}
    tool = Path(binary).resolve()
    scratch = ctx.store.workdir("runtime")
    try:
        with ctx.agent.sandbox.session(
            [str(tool), "--format", "json", "--", *sorted(files)],
            work=scratch,
            readonly=[tool, head],
            network=Network.NONE,
            hidden=ctx.agent.hidden(),
            opened=[head],
        ) as wrapped:
            done = process.run(
                wrapped,
                cwd=head,
                env=process.tool_env(HOME=str(scratch), TMPDIR=str(scratch)),
                timeout=CHECK_SECONDS,
                deadline=ctx.deadline,
                limits=stage.limits(ctx.config.limits),
            )
    finally:
        disk.remove_tree(scratch)
    if done.code not in (0, FOUND):
        log.info(f"typos exited {done.code}: {done.err.strip()[-300:]}")
    for row in done.out.splitlines():
        try:
            item = json.loads(row)
        except (ValueError, RecursionError):
            continue
        if item.get("type") == "typo":
            key = (str(item["path"]).removeprefix("./"), item["line_num"])
            found.setdefault(key, set()).add(item["typo"])
    return found


def lockfile(path: str) -> bool:
    """Returns whether `path` names a lockfile a tool writes, as `Cargo.lock`, `flake.lock`,
    `package-lock.json` or `pnpm-lock.yaml`; `clock.rs` is not one."""
    name = Path(path).name.lower()
    return name.endswith(".lock") or bool(re.search(r"[-.]lock\.(json|yaml|yml)$", name))


def words(value: str) -> list[str]:
    """Splits `value` into lowercase words, keeping apostrophes, so quotes compare whatever their
    case and punctuation."""
    return re.findall(r"[a-z0-9']+", value.lower())


def said(github: Client, repo: str, number: int, login: str) -> dict[str, Any]:
    """Returns the mistakes people already pointed out on this pull request: the words they
    quoted, and the lines they left a suggestion on. The harness's own comments and other bots
    are not people."""

    def person(c: Mapping[str, Any]) -> bool:
        user = c.get("user") or {}
        return user.get("type") != "Bot" and user.get("login") != login

    inline = [c for c in github.pages(f"/repos/{repo}/pulls/{number}/comments") if person(c)]
    texts = inline + [
        c
        for path in (
            f"/repos/{repo}/issues/{number}/comments",
            f"/repos/{repo}/pulls/{number}/reviews",
        )
        for c in github.pages(path)
        if person(c)
    ]
    quoted: list[tuple[str | None, list[str], int | None]] = []
    for comment in texts:
        author = identity.author(comment)
        for row in (comment.get("body") or "").splitlines():
            for match in re.finditer(r"\"([^\"]+)\"|“([^“”]+)”|`([^`]+)`", row):
                # In "wrong" -> "right" the mistake is the left side, so a quote right of an
                # arrow is skipped. One line may hold several such pairs.
                if row[: match.start()].rstrip().endswith(("→", "->", "=>")):
                    continue
                for part in re.split(r"…|\.\.\.", next(s for s in match.groups() if s)):
                    if words(part):
                        quoted.append((author, words(part), None))
            # In an unquoted `- L59: wrong → right` list, the mistake is left of the arrow.
            for line, left in re.findall(UNQUOTED, row, re.I):
                if 0 < len(words(left)) <= 12:
                    quoted.append((author, words(left), int(line) if line else None))
    suggested = {
        (c.get("path"), c.get("line") or c.get("original_line")): identity.author(c)
        for c in inline
        if "```suggestion" in (c.get("body") or "")
    }
    return {"quoted": quoted, "suggested": suggested}


def shared(a: list[str], b: list[str]) -> int:
    """Returns the length of the longest run of words the two lists share, in order."""
    best, row = 0, [0] * (len(b) + 1)
    for x in a:
        row = [0] + [row[j] + 1 if x == y else 0 for j, y in enumerate(b)]
        best = max(best, max(row))
    return best


def pointed(item: Mapping[str, Any], already: Mapping[str, Any]) -> str | None:
    """Returns who already pointed this mistake out, or None. A person pointed it out by
    suggesting a change on the same line, or by quoting the same words: three in a row in common,
    or the shorter side whole when it has two. A single quoted word is the same mistake only when
    it is all there is on both sides, or when it sits on the line the person named."""
    if (item["file"], item["line"]) in already["suggested"]:
        return already["suggested"][(item["file"], item["line"])]
    quote = words(item["quote"])
    for author, span, line in already["quoted"]:
        short = min(len(span), len(quote))
        same = span == quote or (short > 1 and shared(span, quote) >= min(3, short))
        if same or (line == item["line"] and len(span) == 1 and span[0] in quote):
            return author
    return None


def refusal(
    item: Mapping[str, Any],
    lines: Mapping[tuple[str, int], str],
    spelling: Mapping[tuple[str, int], Collection[str]],
) -> str | None:
    """Returns why a reported mistake is not shown, or None when it is shown."""
    line = lines.get((item["file"], item["line"]))
    if line is None:
        return "not a line this pull request adds"
    if item["quote"] not in line:
        return "the quote is not on that line"
    if item["fix"] == item["quote"]:
        return "the fix changes nothing"
    if re.search(r"`[^`]*" + re.escape(item["quote"]) + r"[^`]*`", line):
        return "inside code"
    if any(word in item["quote"] for word in spelling.get((item["file"], item["line"]), ())):
        return "the repository's spelling check reports it"
    return None


def body(items: list[dict[str, Any]], *, config: Config) -> str:
    """Lists every item by file. Only the size a comment may have cuts the list short."""
    sign = signature.footer(config=config)
    parts, current, left = ["Typos in what this pull request adds:"], None, len(items)
    for item in items:
        head = [f"\n{code(item['file'])}"] if item["file"] != current else []
        row = [*head, f'- l.{item["line"]} - "{inline(item["quote"])}" → "{inline(item["fix"])}"']
        if sum(map(len, parts + row)) + len(parts) + len(row) > ROOM:
            parts.append(f"\nand {left} more.")
            break
        parts, current, left = parts + row, item["file"], left - 1
    return "\n".join(parts) + f"\n\n{sign}\n{MARKER}"


def validate(value: Any, work: Path) -> Any:
    """Accepts the reader's answer only when each typo has a file, a line, and a quote and a fix
    on one line each."""
    items = value.get("typos") if isinstance(value, dict) else None
    if not isinstance(items, list) or any(
        not isinstance(i, dict)
        or type(i.get("line")) is not int
        or not all(isinstance(i.get(k), str) and i[k] for k in ("file", "quote", "fix"))
        or any(c in i[k] for k in ("quote", "fix") for c in "\r\n")
        for i in items
    ):
        raise errors.ContractError("typos is a list of file, line, quote and fix, each on one line")
    return value


def read(
    pipeline: Pipeline, lines: list[dict[str, Any]], *, holds: Visibility
) -> list[dict[str, Any]]:
    """Returns the typos a model reports in `lines`. The model sees only the lines, not the
    repository."""
    ctx = pipeline.ctx
    work = ctx.store.workdir(DOCUMENT)
    inputs = work / "input"
    inputs.mkdir()
    disk.write(inputs / "lines.json", lines)
    prompt = prompts.message("comment-typos", bot=ctx.config.identity.login)
    try:
        return ctx.agent.run(
            inputs,
            "comment-typos",
            prompt,
            validate,
            with_references=False,
            holds=holds,
            schema="comment-typos",
        )[0]["typos"]
    finally:
        disk.remove_tree(work)


def read_head(
    pipeline: Pipeline,
    snapshot: Snapshot,
    source: Path,
    previous: Mapping[str, Any],
    *,
    holds: Visibility,
) -> dict[str, Any]:
    """Reads the head's added lines for typos and returns the entry to record: the typos kept
    and the review body listing them, the ones refused with the reason, and `previous` moved
    into the history. Typos people already pointed out are refused."""
    ctx = pipeline.ctx
    lines = offered(
        (source / "diff.patch").read_text(errors="replace"),
        source / "head",
        ctx.config.typos.max_lines,
    )
    by = {(line["file"], line["line"]): line["text"] for line in lines}
    reported = read(pipeline, lines, holds=holds) if lines else []
    files = {line["file"] for line in lines}
    spelling = misspelled(ctx, source / "head", files) if reported else {}
    already = (
        said(ctx.github, snapshot.repo, snapshot.number, ctx.identity.login) if reported else None
    )
    kept: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    for item in reported:
        reason = refusal(item, by, spelling)
        author = pointed(item, already) if not reason and already else None
        if author:
            reason = f"already pointed out by {author}"
        shown = {k: item[k] for k in ("file", "line", "quote", "fix")}
        if reason:
            refused.append(shown | {"reason": reason})
        else:
            kept.append(shown)
    earlier = (
        [{k: previous[k] for k in ("head", "at", "items") if k in previous}] if previous else []
    )
    return {
        "head": snapshot.head,
        "at": clock.now(),
        "items": kept,
        "refused": refused,
        "body": body(kept, config=ctx.config) if kept else None,
        "run": str(source),
        "history": previous.get("history", []) + earlier,
    }


def run(pipeline: Pipeline, queue: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Lists the typos of at most `per_tick` pull requests, as `sweep.listed` does."""
    return sweep.listed(
        pipeline, queue, pipeline.ctx.config.typos, DOCUMENT, "typos", MARKER, read_head
    )


def _line(key: str, entry: Mapping[str, Any]) -> str:
    sent = entry["body"] and entry.get("published") == entry["body"]
    return f"typos {'posted' if sent else 'recorded'}: {at(key, entry)} ({len(entry['items'])})"


SERVICE = Service("typos", Phase.AFTER, lambda pipeline, queue: run(pipeline, queue), _line)
