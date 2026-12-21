"""Text anyone may write is read in time linear in its length, and as the plain patterns read it."""

import re
import time
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from oakagent.basis import github, images, markdown
from oakagent.feedback import harvest
from oakagent.fix import gate
from oakagent.memory import decisions
from oakagent.review import doc_comments, grounds, reconcile

# The plain form of each pattern, quadratic in the length of a line or worse.
FENCE = re.compile(r"( {0,3})(`{3,}(?!.*`)|~{3,})")
NESTED = re.compile(r"[ \t>*+\-.)0-9]*(`{3,}(?!.*`)|~~~)")
SPAN = re.compile(r"(?<!`)(`+)(?!`)(.*?)(?<!`)\1(?!`)", re.S)
TICKS = re.compile(r"`+")
ROW = re.compile(r"[-|: \t>*+.)0-9]+")
LINK = re.compile(r"!?\[([^\]\n]*)\]\([^)\n]*\)")
CREDENTIAL = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{22,}|sk-ant-[\w-]{16,}|sk-[\w-]{32,}"
    r"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"
)
CITES = re.compile(r"\bC\d+\b|[\w./-]+:\d+")
PLACE = re.compile(r"([\w./-]+):\d+")
COMPOUND = re.compile(r"\w+(?:-\w+)+")
NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
LINKED = re.compile(r"\]\(([^)\s]+)\)")


def made(*parts: str) -> st.SearchStrategy[str]:
    return st.lists(st.sampled_from(parts), max_size=14).map("".join)


def first(pattern: re.Pattern[str], text: str) -> str | None:
    found = pattern.search(text)
    return found and found[1]


def closer(lines: list[str], at: int) -> int | None:
    """The line that closes the block line `at` opens, None when it may be no block of its own."""
    opens = FENCE.match(lines[at])
    if not opens:
        return None
    for below in range(at + 1, len(lines)):
        line = lines[below].expandtabs(4)
        closes = re.fullmatch(rf"( *){re.escape(opens[2])}{opens[2][0]}* *", line)
        if closes and opens[1]:
            within = lines[below].startswith(opens[1]) and re.match(r" {1,3}[`~]", lines[below])
            return below if within else None
        if closes and len(closes[1]) <= 3:
            return below
        if line.strip(" ") and not line.startswith(opens[1]):
            return None
    return None


def code(text: str) -> list[tuple[int, int]]:
    """Where `text` is code, read a line at a time and each fence to its end."""
    lines, found, held, at, start = text.split("\n"), [], False, 0, 0
    part: list[str] = []

    def spans(end: int) -> None:
        table = any(ROW.fullmatch(line) and "-" in line for line in part)
        said, base = "\n".join(part), end - len("\n".join(part)) - 1
        part.clear()
        after = 0
        while "\\`" not in said and (opens := TICKS.search(said, after)):
            span = SPAN.match(said, opens.start())
            if not span or "\n" in span[2] or (table and "|" in span[2]):
                return
            found.append((base + span.start(), base + span.end()))
            after = span.end()

    while at < len(lines):
        line = lines[at]
        held = held and line[:1] in ("", " ", "\t")
        inside = FENCE.match(line)
        close = closer(lines, at)
        if close is not None and not held:
            spans(start)
            size = len("\n".join(lines[at : close + 1]))
            found.append((start, start + size))
            at, start = close + 1, start + size + 1
            continue
        held = held or bool(NESTED.match(line) and not inside)
        if line.strip(" \t"):
            part.append(line)
        else:
            spans(start)
        at, start = at + 1, start + len(line) + 1
    spans(start)
    return found


@settings(max_examples=3000)
@given(
    made(
        *("`", "``", "```", "````", "~", "~~~", "~~~~", "\n", " ", "   ", "\t", "a", "@b", "\\"),
        *("- ", "> ", "1. ", "|", "|-|", "\n```\n", "\n  ```\n", "\n  a\n"),
    )
)
def test_code_is_found_where_the_plain_reading_finds_it(text: str) -> None:
    assert list(markdown._code(text)) == code(text)


@settings(max_examples=3000)
@given(made("[", "]", "(", ")", "](", "!", "\n", "a", "\\", "<", "@b", "`", "https://h.example"))
def test_every_link_the_plain_pattern_takes_out_is_taken_out(text: str) -> None:
    left = markdown.LINK.sub(lambda m: m[1] if m[2] else m[0], text)
    assert left == LINK.sub(r"\1", text)
    assert any(m[2] for m in markdown.LINK.finditer(text)) == bool(LINK.search(text))


@settings(max_examples=2000)
@given(made("eyJ", "a", "b" * 7, "-", ".", " ", "_", "c" * 10, "é", "sk-", "ghp_", "d" * 36))
def test_the_same_text_carries_a_credential(text: str) -> None:
    assert bool(github.CREDENTIAL.search(text)) == bool(CREDENTIAL.search(text))


@settings(max_examples=2000)
@given(made("<!--", "-->", "<!-->", "<!--->", "-", ">", "<!", " ", "\n", "a"))
def test_the_same_comments_show_something(text: str) -> None:
    assert harvest._visible(text) == bool(re.sub(r"<!--.*?-->", "", text, flags=re.S).strip())


@settings(max_examples=2000)
@given(made("a", "C1", ":", ":1", "/", ".", "-", " ", "é", "_", "2", ",", "\n"))
def test_the_same_places_and_compounds_are_read(text: str) -> None:
    assert bool(gate.CITES.search(text)) == bool(CITES.search(text))
    assert first(gate.PLACE, text) == first(PLACE, text)
    assert reconcile.COMPOUND.findall(text) == COMPOUND.findall(text)


@settings(max_examples=2000)
@given(
    made("<", ">", ">;", ' rel="next"', ' rel="prev"', "a", ", ", "](", "]", "(", ")", " ", "\n")
)
def test_the_same_links_are_followed(text: str) -> None:
    assert first(github.NEXT, text) == first(NEXT, text)
    assert first(decisions.LINKED, text) == first(LINKED, text)


LONG = 65_000


def documented(text: str) -> str:
    """A patch that adds `text` as one doc comment, under a type it may name."""
    rows = ["pub struct A;", *(f"/// {line}" for line in text.split("\n")), "pub fn a() {}"]
    return added(rows)


def added(rows: list[str]) -> str:
    head = f"diff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -0,0 +1,{len(rows)} @@\n"
    return head + "".join(f"+{row}\n" for row in rows)


READERS: dict[str, Callable[[str], Any]] = {
    "inert": markdown.inert,
    "inline": markdown.inline,
    "refers": markdown.refers,
    "outside": images.outside,
    "credential": github.CREDENTIAL.search,
    "visible": harvest._visible,
    "cites": gate.CITES.search,
    "place": gate.PLACE.search,
    "compound": reconcile.COMPOUND.findall,
    "next": github.NEXT.search,
    "linked": decisions.LINKED.search,
    "doc comment": lambda text: doc_comments.analyze(documented(text + ":")),
    "documented item": lambda text: doc_comments.analyze(added(["/// Runs.", text])),
    "rust": lambda text: grounds.code(text.split("\n")),
}
# Every length of a run of backticks once, so that none closes another.
RUNS = " ".join("`" * n for n in range(1, 361))
REPEATED = (
    *(
        "[",
        "![",
        "[a](",
        "](",
        "[]",
        "`",
        "``` ",
        "~",
        "~~~\n",
        "~~~a\n",
        "```a\n",
        "~~~~a\n~~~ b\n",
        "  ```a\n",
        "- ```\n",
        "](`",
        "src=x ",
        "`a`",
    ),
    *(
        "\n",
        " ",
        "\\",
        "\\[",
        "eyJ",
        "eyJ" + "a" * 10 + ".",
        "-----BEGIN ",
        "<!--",
        "<!-- a",
        "-->",
    ),
    *(
        "a",
        "a-",
        "a/",
        "C0",
        "C0:",
        "<",
        "<a",
        ">;",
        ">; ",
        "@a",
        "https://github.com/",
        "a.",
        "A ",
        "; What ",
        "fn a<",
        "// a\n",
        RUNS,
    ),
)


@pytest.mark.parametrize("reader", READERS)
def test_the_longest_text_github_takes_is_read_at_once(reader: str) -> None:
    for word in REPEATED:
        for text in (word * (LONG // len(word)), "x " + word * (LONG // len(word)) + "\0"):
            began = time.process_time()
            READERS[reader](text)
            # Linear work takes a hundredth of this, and the plain patterns took seconds.
            assert time.process_time() - began < 1, repr(word)


def test_a_file_of_documented_functions_is_read_at_once() -> None:
    patch = added([row for n in range(8000) for row in (f"/// Runs {n}.", f"pub fn f_{n}() {{}}")])
    began = time.process_time()
    assert doc_comments.analyze(patch) == []
    assert time.process_time() - began < 2


def test_a_long_file_of_comments_is_read_at_once() -> None:
    began = time.process_time()
    assert len(grounds.code(["// " + "c" * 20] * 80_000)) == 80_000
    assert time.process_time() - began < 2
