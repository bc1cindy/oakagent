"""Unified diffs read the way git reads them: a hunk holds as many lines as its header counts, so
a line inside it that starts with `+++` or `---` is an added or removed line, not a header."""

import enum
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
UNREADABLE = "the patch is not one git reads as it is shown"
ADDING = "the patch may only add lines"
# The escapes git writes in a quoted path, besides a byte's three octal digits.
ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
QUOTED = re.compile(r'\\(?:([0-3][0-7]{2})|(.))|([^"\\])')


class Unreadable(ValueError):
    """A patch git would not read the way it is shown."""


class Kind(enum.Enum):
    """A hunk line's role, valued by its prefix character in the patch."""

    ADDED = "+"
    REMOVED = "-"
    CONTEXT = " "


@dataclass(frozen=True)
class Line:
    """A hunk line with its number on each side it is on."""

    old: int | None
    new: int | None
    text: str

    @property
    def kind(self) -> Kind:
        """`ADDED` when the line has no old number, `REMOVED` when it has no new one."""
        if self.old is None:
            return Kind.ADDED
        return Kind.REMOVED if self.new is None else Kind.CONTEXT


@dataclass
class File:
    """One file's part of a patch. Its names before and after are `None` for `/dev/null`. It is
    `binary` when git shows none of its lines and the change leaves it in the tree, and `garbled`
    when a name is not one git writes."""

    text: str = ""
    old: str | None = None
    new: str | None = None
    named: str | None = None
    renamed: str | None = None
    headed: bool = False
    garbled: bool = False
    binary: bool = False
    hunks: list[list[Line]] = field(default_factory=list)

    @property
    def path(self) -> str | None:
        """The name after the change, else before it, else the `diff --git` name, so a deleted
        file and a binary file without `---`/`+++` headers still have one."""
        return self.new or self.old or self.named

    @property
    def names(self) -> set[str]:
        """Every name the file goes by in the patch, including its name before a rename."""
        return {name for name in (self.path, self.old, self.renamed) if name}

    def lines(self) -> Iterator[Line]:
        """Yields the lines of every hunk in patch order."""
        for hunk in self.hunks:
            yield from hunk


def unquote(name: str) -> str | None:
    """Returns a path as git writes it in a patch. Git wraps a path holding a `"`, a `\\` or a
    control character in quotes and escapes those characters, whatever `core.quotePath` says.
    Returns None when the quoting is not git's or the bytes are no UTF-8."""
    if not name.startswith('"'):
        return name
    if len(name) < 2 or not name.endswith('"'):
        return None
    out, at, inner = bytearray(), 0, name[1:-1]
    while found := QUOTED.match(inner, at):
        octal, escaped, plain = found.groups()
        if escaped is not None and escaped not in ESCAPES:
            return None
        out += (
            bytes([int(octal, 8)])
            if octal
            else bytes([ESCAPES[escaped]])
            if escaped is not None
            else plain.encode()
        )
        at = found.end()
    try:
        return out.decode() if at == len(inner) else None
    except UnicodeDecodeError:
        return None


def _path(current: File, raw: str, *, prefixed: bool = True) -> str:
    """Returns a header's path, unquoted and, when `prefixed`, without git's first component. A
    path git would not have written that way marks `current` garbled and is returned as shown."""
    name = unquote(raw)
    if name is None:
        current.garbled = True
        return raw
    return name.split("/", 1)[-1] if prefixed else name


def _name(current: File, header: str) -> str | None:
    """Returns the path of a `---` or `+++` header. Git ends a path holding a space with a tab, so
    the path stops at the first tab."""
    # A name may end in spaces, which are part of it: only the line's own end is cut.
    raw = header[4:].split("\t")[0].rstrip("\r\n")
    return None if raw == "/dev/null" else _path(current, raw)


def _named(current: File, row: str) -> str:
    """Returns the name after a change that a `diff --git` row gives. A path holding ` b/` makes
    the row ambiguous unless both names are the same."""
    rest = row.removeprefix("diff --git ")
    if rest.endswith('"'):
        return _path(current, rest[rest.rfind(' "b/') + 1 :])
    half = len(rest) // 2
    if rest[half : half + 1] == " " and rest[2:half] == rest[half + 3 :]:
        return rest[2:half]
    return rest.rpartition(" b/")[2]


def _header(current: File, row: str, *, strict: bool) -> tuple[int, int, int, int] | None:
    """Records a header row on `current`. A hunk header returns where each side starts and how
    many lines it spans: old start, new start, old length, new length."""
    if row.startswith("diff --git "):
        current.named = _named(current, row)
    elif row.startswith("--- "):
        current.old = _name(current, row)
    elif row.startswith("+++ "):
        current.new, current.headed = _name(current, row), True
    elif row.startswith("rename from "):
        current.renamed = _path(current, row.removeprefix("rename from "), prefixed=False)
    elif row.startswith("Binary files ") and row.endswith(" differ"):
        current.binary = not row.endswith(" and /dev/null differ")
    elif match := HUNK.match(row):
        if strict and not current.headed:
            raise Unreadable(UNREADABLE)
        left, right = (1 if n is None else int(n) for n in match.group(2, 4))
        return int(match.group(1)), int(match.group(3)), left, right
    elif strict and (
        row.startswith(("+", " ")) or (row.startswith("-") and not row.startswith("---"))
    ):
        raise Unreadable(UNREADABLE)
    return None


def files(patch: str, *, strict: bool = False, adding: bool = False) -> Iterator[File]:
    """Yields each file of a patch in order. With `strict`, anything git would read otherwise raises
    `Unreadable`. With `adding`, a removed line raises it too."""
    ends = patch.endswith("\n")
    rows = patch.split("\n")[: -1 if ends else None]
    current = File()
    hunk: list[Line] = []
    start = old = new = left = right = 0

    def close(stop: int) -> File:
        current.text = "\n".join(rows[start:stop]) + ("\n" if stop < len(rows) or ends else "")
        return current

    for i, row in enumerate(rows):
        if left or right:
            marker, text = row[:1], row[1:]
            if marker == "-" and adding:
                raise Unreadable(ADDING)
            if marker == "+" and right:
                hunk.append(Line(None, new, text))
                new, right = new + 1, right - 1
                continue
            if marker == "-" and left:
                hunk.append(Line(old, None, text))
                old, left = old + 1, left - 1
                continue
            if marker in (" ", "") and left and right:
                hunk.append(Line(old, new, text))
                old, new, left, right = old + 1, new + 1, left - 1, right - 1
                continue
            if marker == "\\":
                continue
            if strict:
                raise Unreadable(UNREADABLE)
            left = right = 0
        if row.startswith("diff --git ") or (row.startswith(("--- ", "+++ ")) and current.hunks):
            if current.path or current.hunks:
                yield close(i)
            current, start = File(), i
        if counts := _header(current, row, strict=strict):
            old, new, left, right = counts
            hunk = []
            current.hunks.append(hunk)
    if strict and (left or right):
        raise Unreadable(UNREADABLE)
    if current.path or current.hunks:
        yield close(len(rows))
