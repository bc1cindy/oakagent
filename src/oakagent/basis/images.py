"""Images a GitHub comment body makes GitHub fetch, read the way GitHub renders it. Where the
reading is in doubt, the text is checked as if it rendered: code is skipped only when it is
certainly code."""

import html
import re
import urllib.parse
from collections.abc import Iterator

from oakagent.basis.markdown import BLANK, DELIMITER

GITHUB_HOSTS = ("github.com", "githubusercontent.com")
LINES = re.compile(r"\r\n|\r|\n")
FENCE = re.compile(r"( {0,3})(`{3,}|~{3,})(.*)")
# A fence that opens a block inside a quote or a list item.
NESTED = re.compile(r"[ \t>*+\-.)0-9]*(?:```|~~~)")
# Each raw HTML block start is paired with the marker that ends it; `None` means a blank line ends
# it.
RAW = (
    (
        re.compile(r" {0,3}<(?:script|pre|style|textarea)", re.I),
        re.compile(r"</(?:script|pre|style|textarea)>", re.I),
    ),
    (re.compile(r" {0,3}<!--"), re.compile(r"-->")),
    (re.compile(r" {0,3}<\?"), re.compile(r"\?>")),
    (re.compile(r" {0,3}<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(r" {0,3}<!"), re.compile(r">")),
    (re.compile(r" {0,3}<"), None),
)
# An HTML block may start inside a quote or a list item, where its lines take no code spans.
RAW_ANYWHERE = re.compile(r"^[ \t>*+\-.)0-9]*<", re.M)
# The HTML blocks that a blank line does not end.
RAW_ON = re.compile(r"^[ \t>*+\-.)0-9]*<(?:script|pre|style|textarea|[!?])", re.M | re.I)
TAG = re.compile(r"<[A-Za-z/!?]")
TICKS = re.compile(r"`+")
# An address is looked at, not taken, since the next one may start inside what reads as this one. A
# longer one than `ADDRESS` is not read.
ADDRESS = 512
PLACE = rf"(?=<([^>]{{0,{ADDRESS}}})|(\S{{0,{ADDRESS}}}))"
DESTINATION = re.compile(rf"\]\(\s*+{PLACE}")
DEFINITION = re.compile(rf"\]:\s*+{PLACE}")
ATTRIBUTE = re.compile(
    r"\b(src|srcset|poster|background)\s*+=\s*+"
    rf"(?=\"([^\"]{{0,{ADDRESS}}})|'([^']{{0,{ADDRESS}}})|([^\s\"'=<>`]{{1,{ADDRESS}}}))",
    re.I,
)
# The end of a link whose address holds nothing that could change where it ends.
LINKED = re.compile(r"\]\([^()<>\"'`\\]*\)")
BARE = re.compile(r"://|www\.", re.I)
ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")
UNREADABLE = "an image it cannot read"


def _unfenced(text: str) -> str:
    """Returns `text` without its fenced code blocks, or whole when a fence is ambiguous."""
    kept: list[str] = []
    held: list[str] = []
    fence = indent = ""
    ends: re.Pattern[str] | None = None
    raw = nested = False
    lines = LINES.split(text)
    text = "\n".join(lines)
    for line in lines:
        if fence:
            held.append(line)
            closes = re.fullmatch(rf"([ \t]*){fence}{fence[0]}*[ \t]*", line)
            # An indented fence may stand in a list item, which a line indented less leaves.
            if indent and (
                (closes and not re.fullmatch(" {1,3}", closes[1]))
                or not (line.startswith(indent) or BLANK.match(line))
            ):
                return text
            if closes and re.fullmatch(" {0,3}", closes[1]):
                fence, held = "", []
            continue
        looks = FENCE.match(line)
        if raw:
            if looks:
                return text
            raw = not ends.search(line) if ends else not BLANK.match(line)
            kept.append(line)
            continue
        if looks:
            indent, run, info = looks.groups()
            if (indent and nested) or (run[0] == "`" and "`" in info):
                return text
            fence, held = run, [line]
            continue
        nested = nested or bool(NESTED.match(line))
        for start, end in RAW:
            if found := start.match(line):
                ends, raw = end, not (end and end.search(line, found.end()))
                break
        kept.append(line)
    return "\n".join(kept + held)


def _tag(text: str, start: int) -> int:
    """Returns where the raw HTML at `start` ends, never earlier than GitHub would end it."""
    for opening, closing in (("<!--", "-->"), ("<?", "?>"), ("<![CDATA[", "]]>")):
        if text.startswith(opening, start):
            end = text.find(closing, start + len(opening))
            return len(text) if end < 0 else end + len(closing)
    quote = ""
    for at in range(start + 1, len(text)):
        if quote:
            quote = "" if text[at] == quote else quote
        elif text[at] in "\"'":
            quote = text[at]
        elif text[at] == ">":
            return at + 1
    return len(text)


def _uncoded(text: str) -> str:
    """Returns `text` without its code spans. The lines between two blank ones are read apart, as
    no span crosses a blank line, and stay whole when a span in them could be read two ways."""
    raw = RAW_ON.search(text)
    end = raw.start() if raw else len(text)
    kept: list[str] = []
    lines: list[str] = []
    for line in [*text[:end].split("\n"), ""]:
        if BLANK.match(line):
            kept.append(_spanless("\n".join(lines)))
            lines = []
        else:
            lines.append(line)
    return "\n\n".join([*kept, text[end:]])


def _spanless(text: str) -> str:
    """Returns the lines `text`, none of them blank, without their code spans, or whole when a
    span could be read two ways."""
    if RAW_ANYWHERE.search(text):
        return text
    table = any(map(DELIMITER.match, text.split("\n")))
    last = text.rfind("`")
    kept: list[str] = []
    at = 0
    # Whether a bare link may still go on here: it takes a backtick into its address.
    bare = False
    while at < len(text):
        char = text[at]
        bare = (bare and char not in " \t\n<") or bool(BARE.match(text, at))
        if char == "\\":
            kept.append(text[at : at + 2])
            at += 2
        elif char == "<" and TAG.match(text, at):
            end = _tag(text, at)
            if text.find("`", at, end) >= 0:
                return text
            kept.append(text[at:end])
            at = end
        elif run := TICKS.match(text, at):
            if bare:
                return text
            after = run.end()
            closing = re.compile(rf"(?<!`){run.group()}(?!`)").search(text, after)
            if closing is None:
                # GitHub's parser misses spans after a run that nothing closes.
                return text
            # A span over lines may cross blocks, and a table cell ends at a pipe.
            inside = text[after : closing.start()]
            if "\n" in inside or (table and "|" in inside):
                return text
            at = closing.end()
        elif text.startswith("](", at) and at < last and not LINKED.match(text, at):
            # A link's address may hold the backtick that would open a span.
            return text
        else:
            kept.append(char)
            at += 1
    return "".join(kept)


def _foreign(address: str) -> str | None:
    """Returns the reason the image at `address` must not be written, or `None` when it may be.
    A backslash escapes the next character in a markdown destination and stands as written in an
    HTML attribute, so the address is judged both ways and refused when either reading is."""
    if len(address) >= ADDRESS:
        return UNREADABLE
    address = html.unescape(address)
    for reading in dict.fromkeys((address, ESCAPED.sub(r"\1", address))):
        if reason := _judged(reading):
            return reason
    return None


def _judged(address: str) -> str | None:
    address = re.sub(r"[\t\n\r]", "", address).strip("".join(map(chr, range(33))))
    address = address.replace("\\", "/")
    try:
        parts = urllib.parse.urlsplit(address)
        host = parts.hostname
    except ValueError:
        return UNREADABLE
    if host is None:
        return UNREADABLE if parts.scheme in ("http", "https") or parts.netloc else None
    if "%" in parts.netloc:
        # Parsers disagree on where an escaped host ends.
        return UNREADABLE
    if any(host == h or host.endswith("." + h) for h in GITHUB_HOSTS):
        return None
    return f"an image from {host}"


def _addresses(text: str) -> Iterator[str]:
    blocks = _unfenced(text)
    prose = _uncoded(blocks)
    # Every image, inline or by reference, is spelled `![`; once one is there, every
    # destination and definition is checked, since telling which one it uses takes a parser.
    if "![" in prose:
        for pattern in (DESTINATION, DEFINITION):
            for found in pattern.finditer(blocks):
                yield found.group(1) if found.group(1) is not None else found.group(2)
    # An attribute stands in a tag, which only a `<` before it opens.
    tag = TAG.search(prose)
    for found in ATTRIBUTE.finditer(prose, tag.start()) if tag else ():
        value = next(v for v in found.groups()[1:] if v is not None)
        if found.group(1).lower() == "srcset":
            yield value if len(value) >= ADDRESS else ""
            yield from (part.split()[0] for part in value.split(",") if part.split())
        else:
            yield value


def outside(text: str) -> str | None:
    """Returns the reason an image in `text` keeps `text` from being written, or `None` when none
    does."""
    for address in _addresses(text):
        if reason := _foreign(address):
            return reason
    return None
