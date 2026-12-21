"""Markdown that someone else wrote, made safe to post as the bot."""

import bisect
import html
import re
from collections.abc import Iterator, Sequence

TICKS = re.compile(r"`+")
# A line that may open a fenced block, with the spaces, quote marks and list markers before the
# fence, and one that may close it.
FENCE = re.compile(r"([ \t>*+\-.)0-9]*+)(`{3,}+(?!.*`)|~{3,}+)")
CLOSER = re.compile(r"([ \t]*+)(`{3,}+|~{3,}+)[ \t]*$")
# The indents of a line that is a fence, not indented code.
INDENTS = ("", " ", "  ", "   ")
BLANK = re.compile(r"[ \t]*$")
# The row under a table's header. In a table a `|` ends its cell, even inside a code span.
DELIMITER = re.compile(r"(?=.*-)[-|: \t>*+.)0-9]+$")
# A bracket that opens no link is matched too, without group 2, as far as no link can begin: tried
# again at each bracket inside, a line of them would take time quadratic in its length.
LINK = re.compile(r"!?\[([^\]\n]*+)(?:\](?:\([^)\n]*+(\))?)?)?")
REFERENCE = re.compile(
    r"\b(https?://(?:www\.)?github)\.com/(?=[\w.-]+/[\w.-]+/(?:issues|pull|discussions)/\d)",
    re.IGNORECASE,
)
# GitHub links these schemes and the `www` prefix without brackets.
BARE = re.compile(r"(?<![A-Za-z])((?:https?|ftp)(?=://)|www(?=\.))", re.IGNORECASE)
MENTION = re.compile(r"@(?=[\w-])")
ISSUE = re.compile(r"#(?=\d)")
SHORT = re.compile(r"\b(GH-)(?=\d)", re.IGNORECASE)
# A TeX command, which GitHub runs between dollar signs, escaped or not.
COMMAND = re.compile(r"\\(?=[A-Za-z])")
# The languages of a fenced block that GitHub acts on: it draws the block, or offers it as a commit.
ACTIVE = re.compile(r"\s*(?:geojson|math|mermaid|stl|suggestion|topojson)\b", re.IGNORECASE)


def _closers(lines: Sequence[str]) -> dict[int, int]:
    """Returns the line that closes the fenced block each line opens, for the blocks sure to be
    one. A fence at the start of its line stands in no quote or list item. An indented one may
    stand in a list item, so every line down to its closer must be indented as far as it is, which
    keeps the block whole whether it does or not."""
    found: dict[int, int] = {}
    # The closers below the line read, nearest last, each longer than those after it: the ones a
    # block outside any item may have, then with those only an item gives. Kept as negated lengths,
    # which rise toward the nearest.
    outer: dict[str, tuple[list[int], list[int]]] = {"`": ([], []), "~": ([], [])}
    loose: dict[str, tuple[list[int], list[int]]] = {"`": ([], []), "~": ([], [])}
    # The nearest line below that is indented less than so many spaces.
    left = [len(lines)] * 4
    for at in reversed(range(len(lines))):
        line = lines[at]
        opens = FENCE.match(line)
        if opens and (indent := opens[1]) in INDENTS:
            widths, places = (loose if indent else outer)[opens[2][0]]
            nearest = bisect.bisect_right(widths, -len(opens[2])) - 1
            if nearest >= 0:
                close = places[nearest]
                before = CLOSER.match(lines[close])
                if not indent or (close < left[len(indent)] and before and before[1] in INDENTS):
                    found[at] = close
        if closes := CLOSER.match(line):
            for held, stands in ((outer, len(closes[1].expandtabs(4)) < 4), (loose, True)):
                if stands:
                    widths, places = held[closes[2][0]]
                    while widths and widths[-1] >= -len(closes[2]):
                        widths.pop()
                        places.pop()
                    widths.append(-len(closes[2]))
                    places.append(at)
        if not BLANK.match(line):
            spaces = len(line) - len(line.lstrip(" "))
            for indent in range(1, 4):
                if spaces < indent and not line.startswith("\t", spaces):
                    left[indent] = at
    return found


def _blocks(lines: Sequence[str]) -> tuple[list[tuple[int, int]], set[int]]:
    """Returns the first and last line of each fenced block sure to be one, and the lines whose
    fence may open a block that ends elsewhere, which `_settled` turns into text."""
    closers = _closers(lines)
    blocks: list[tuple[int, int]] = []
    doubtful: set[int] = set()
    # Whether a quote or list item may hold an open block. A line that starts at the margin ends it.
    held = False
    # The fences of the item the text ends in, which would hold what is posted after it. A blank
    # line ends a quote.
    last: list[int] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        if line and line[0] not in " \t":
            held = False
            last = []
        if opens := FENCE.match(line):
            if opens[1] not in INDENTS:
                held = True
                if ">" not in opens[1]:
                    last.append(at)
            elif at in closers and not held:
                blocks.append((at, closers[at]))
                at = closers[at]
            else:
                doubtful.add(at)
        at += 1
    return blocks, doubtful.union(last)


def _settled(text: str) -> str:
    """Returns `text` with each fence that may open a block ending elsewhere turned into text, so
    the only fenced blocks at the margin are the ones `_code` finds, and none is left open."""
    lines = text.split("\n")
    for at in _blocks(lines)[1]:
        lines[at] = re.sub(r"[`~]", "\u200b\\g<0>", lines[at], count=1)
    return "\n".join(lines)


def _code(text: str) -> Iterator[tuple[int, int]]:
    """Yields where each fenced block and each code span starts and ends, for those GitHub is sure
    to read as code in `_settled` text."""
    lines = text.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    at = 0
    for first, last in [*_blocks(lines)[0], (len(lines), len(lines))]:
        while at < first:
            end = at
            while end < first and not BLANK.match(lines[end]):
                end += 1
            if end > at:
                table = any(map(DELIMITER.match, lines[at:end]))
                yield from _spans(text, starts[at], starts[end] - 1, table)
            at = max(end, at + 1)
        if last < len(lines):
            yield starts[first], starts[last + 1] - 1
        at = last + 1


def _spans(text: str, start: int, end: int, table: bool = False) -> Iterator[tuple[int, int]]:
    """Yields the code spans of the lines between two blank ones, each closed by the next run of as
    many backticks. The lines may be one paragraph or several blocks, so none is yielded from the
    first that would cross a line on, nor from the first that a `table` would cut. None is yielded
    after a run that nothing closes either, since GitHub's parser then misses spans it should
    find."""
    if text.find("\\`", start, end) >= 0:
        # An escaped backtick opens no span, so where spans begin is left unguessed.
        return
    runs = TICKS.finditer(text, start, end)
    for opened in runs:
        closed = next((run for run in runs if run[0] == opened[0]), None)
        if closed is None:
            return
        inside = text[opened.end() : closed.start()]
        if "\n" in inside or (table and "|" in inside):
            return
        yield opened.start(), closed.end()


def _lines(text: str) -> str:
    """Returns `text` with every line ended as GitHub reads it, by a line feed."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def prose(text: str) -> str:
    """Returns `text` without its code."""
    text = _lines(text)
    parts, at = [], 0
    for start, end in _code(text):
        parts.append(text[at:start])
        at = end
    return "".join([*parts, text[at:]])


def _unlinked(text: str) -> str:
    """Returns `text` with each link outside code replaced by its words."""
    parts, at = [], 0
    for start, end in [*_code(text), (len(text), len(text))]:
        parts += [LINK.sub(lambda m: m[1] if m[2] else m[0], text[at:start]), text[start:end]]
        at = end
    return "".join(parts)


def _shown(line: str) -> str:
    """Returns a line that may open a fenced block with a language GitHub acts on marked, so GitHub
    only shows the block. Any other line is returned as it is."""
    opens = FENCE.match(line)
    # GitHub reads the language with its entities decoded.
    if opens and ACTIVE.match(html.unescape(line[opens.end() :])):
        return f"{opens[0]}\u200b{line[opens.end() :].lstrip()}"
    return line


def _plain(text: str) -> str:
    # A quote or a list item may hold a block, whose text is not taken as code.
    text = "\n".join(map(_shown, text.split("\n")))
    # An entity shows as written, so it spells no mention, reference or link.
    text = MENTION.sub("@\u200b", text.replace("&", "&amp;"))
    text = ISSUE.sub("#\u200b", text)
    text = SHORT.sub("\\1\u200b", text)
    text = REFERENCE.sub("\\1\u200b.com/", text)
    text = BARE.sub("\\1\u200b", text)
    text = COMMAND.sub("\\\\\u200b", text)
    text = re.sub(r"<(?=[A-Za-z/!?])", "&lt;", text)
    # Escaped brackets open no link: inline, by reference, or around a code span. A bracket after
    # an odd run of backslashes is escaped already; one more would escape the last backslash.
    return re.sub(r"(?<!\\)((?:\\\\)*)\[", r"\1\\[", text)


def inert(text: str) -> str:
    """Returns writer text that can notify no one, reference no other issue, keep no link, load no
    image or tag, and offer no commit, diagram or formula that links. Code is otherwise left as
    written, and what may be read as code or not is taken as text. It leaves no fenced block open,
    and is to be posted from the start of a line; see `led`."""
    # Taking a link out may join what stands around it into a fence or a code span.
    text = _settled(_unlinked(_lines(text)))
    parts, at = [], 0
    for start, end in _code(text):
        parts.append(_plain(text[at:start]))
        # GitHub reads a code span between dollar signs as a formula.
        if text.endswith("$", at, start):
            parts.append("\u200b")
        first, line, rest = text[start:end].partition("\n")
        parts += [_shown(first) if line else first, line, rest]
        at = end
    return "".join([*parts, _plain(text[at:])])


def led(words: str, text: str) -> str:
    """Returns `inert` text after `words`, on their line unless it starts with a fence, which opens
    a block only at the start of a line."""
    return words + ("\n\n" if re.match(r"\s*(?:```|~~~)", text) else " ") + text


def quoted(text: str) -> str:
    """Returns `inert` text as a quote. Each line is quoted as it stands, for `inert` read the text
    in these very lines, but for its tabs, which the mark before them would make narrower."""
    return "\n".join(f"> {line.expandtabs(4)}" if line else ">" for line in text.split("\n"))


def refers(text: str) -> bool:
    """Returns whether writer text mentions an account, refers to an issue or links anywhere. Text
    that cannot be rewritten, such as a commit message, is refused on this instead. Nothing in a
    commit message is code to GitHub, so a mention in backticks counts too."""
    return any(p.search(text) for p in (MENTION, ISSUE, SHORT, REFERENCE, BARE)) or any(
        m[2] for m in LINK.finditer(text)
    )


def inline(text: str) -> str:
    """Returns `inert` text to set inside a line. The result is on one line and has no backtick
    left that could pair with one outside it, so every code span it keeps closes within it."""
    text = " ".join(text.split())
    if "\\" in text:
        text = LINK.sub(lambda m: m[1] if m[2] else m[0], text)
        return _plain(re.sub(r"[\\`]", r"\\\g<0>", text))
    text = _unlinked(text)
    parts, at = [], 0
    for start, end in _spans(text, 0, len(text)):
        parts += [_plain(text[at:start]).replace("`", "\\`"), text[start:end]]
        at = end
    return "".join([*parts, _plain(text[at:]).replace("`", "\\`")])


def code(text: str) -> str:
    """Returns `text` as one code span on one line. Its fence is longer than any run of backticks in
    `text`."""
    text = re.sub(r"[\r\n]+", " ", text)
    ticks = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"
