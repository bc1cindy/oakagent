"""Digests and similarity of review text."""

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any


def digest(value: Any) -> str:
    """Returns the SHA-256 of `value` as JSON with sorted keys, in hex, so key order never
    changes it."""
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def norm(text: str) -> str:
    """Returns `text` with whitespace collapsed and case folded, for comparing prose."""
    return " ".join(text.split()).casefold()


def jaccard(x: set[str], y: set[str]) -> float:
    """Returns the size of the intersection over the size of the union, 0 for two empty
    sets."""
    return len(x & y) / len(x | y) if x | y else 0


def words(text: str) -> set[str]:
    """Returns the distinct words of three or more characters, after `norm`."""
    return set(re.findall(r"\w{3,}", norm(text)))


def identifiers(text: str) -> set[str]:
    """Returns the backticked spans and the dotted, `::` or snake_case names in `text`, case
    kept."""
    return set(re.findall(r"`[^`]+`|\b\w+(?:(?:::|\.|_)\w+)+\b", text))


def similar(a: str, b: str) -> bool:
    """Returns whether `a` and `b` state one claim. Rephrasings of one claim share its identifiers,
    so when either names one, shared prose alone is not enough."""
    prose = [words(text) for text in (a, b)]
    names = [identifiers(text) for text in (a, b)]
    if any(names):
        return jaccard(*names) >= 0.5 and jaccard(*prose) >= 0.5
    return jaccard(*prose) >= 0.6


def git_lines(data: bytes) -> list[str]:
    """Returns the lines of a file as git numbers them. It splits at each newline only, so a form
    feed, a lone carriage return or a Unicode line separator stays inside its line."""
    lines = data.decode("utf-8", "replace").split("\n")
    return lines[:-1] if lines and lines[-1] == "" else lines


def flat(value: str | None) -> str:
    """Returns `value` with whitespace collapsed, case kept; `None` becomes the empty string."""
    return " ".join((value or "").split())


def opens(lines: Sequence[str], quote: str) -> bool:
    """Returns whether `quote` starts on the first of `lines` and runs on only over the lines it
    wraps onto, whitespace aside."""
    wanted = flat(quote)
    if not lines or not wanted:
        return False
    first, joined = flat(lines[0]), ""
    for line in lines:
        joined = flat(f"{joined} {line}")
        if len(joined) >= len(first) + len(wanted):
            break
    return 0 <= joined.find(wanted) < len(first)
