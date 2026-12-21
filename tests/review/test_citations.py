from pathlib import Path
from typing import Any

import pytest

from oakagent.review import citations

SHA = "db2357870934b17cf193131d4b959f935a0eb65d"
SPEC = """# Sorting

If the global field `SORT_DETERMINISTIC` is set to `0x01`,
then `SORT_SEED` MUST be set and contain at least 128 bits of randomness.
"""
QUOTE = {
    "repo": "acme/docs",
    "path": "sorting.md",
    "line": 3,
    "end": 4,
    "text": "then `SORT_SEED` MUST be set",
}


@pytest.fixture
def known(tmp_path: Path) -> dict[str, Any]:
    docs = tmp_path / "context/acme-docs"
    docs.mkdir(parents=True)
    (docs / "sorting.md").write_text(SPEC)
    return {"acme/docs": {"tree": docs, "sha": SHA}}


def refusal(known: dict[str, Any], **change: Any) -> str | None:
    return citations.refusal({**QUOTE, **change}, known)


def test_words_across_wrapped_lines_are_found(known: dict[str, Any]) -> None:
    assert refusal(known) is None
    assert refusal(known, text="set to `0x01`,\n  then `SORT_SEED` MUST") is None


def test_words_that_are_not_at_their_lines_are_refused(known: dict[str, Any]) -> None:
    assert refusal(known, text="`SORT_SEED` MAY be set") == "the words are not at those lines"
    assert refusal(known, line=1, end=2) == "the words are not at those lines"
    assert refusal(known, line=4, end=6) == "the lines are past the end of the file"


def test_only_known_repositories_and_paths_inside_them(known: dict[str, Any]) -> None:
    assert "neither the reviewed repository" in str(refusal(known, repo="acme/private"))
    assert refusal(known, path="../secret.md") == "the path must be relative to the repository"
    assert refusal(known, path="a b](x).md") == "the path must be relative to the repository"
    assert refusal(known, path="missing.md") == "no such file in the snapshot"


def test_long_or_unsafe_citations_are_refused(known: dict[str, Any]) -> None:
    assert refusal(known, line=1, end=4) == "a citation spans at most 3 lines"
    (known["acme/docs"]["tree"] / "sorting.md").write_text("Ask @someone first.\n")
    assert (
        refusal(known, line=1, end=1, text="Ask @someone first.")
        == "the words would mention someone or break the comment's markup"
    )


def test_a_short_fragment_is_refused_unless_it_is_a_whole_line(known: dict[str, Any]) -> None:
    # "be set" alone could stand for "must not be set" as well.
    assert refusal(known, line=4, end=4, text="MUST be set") == (
        "a citation quotes at least 20 characters, or a whole line"
    )
    assert refusal(known, line=1, end=1, text="# Sorting") is None


def test_settle_keeps_checked_citations_with_their_commit(known: dict[str, Any]) -> None:
    finding = {"id": "a", "citations": [QUOTE, {**QUOTE, "text": "invented"}]}
    other: dict[str, Any] = {"id": "b"}
    citations.settle({"post": [finding, other]}, known)
    assert finding["citations"] == [{**QUOTE, "sha": SHA}]
    assert finding["citations_refused"] == ["the words are not at those lines"]
    assert other == {"id": "b"}


def test_at_most_two_citations(known: dict[str, Any]) -> None:
    finding: dict[str, Any] = {"citations": [QUOTE] * 3}
    citations.settle({"post": [finding]}, known)
    assert len(finding["citations"]) == 2
    assert finding["citations_refused"] == ["at most 2 citations"]


def test_only_public_context_repositories_are_sources(tmp_path: Path) -> None:
    context = [
        {"repo": "acme/docs", "sha": SHA, "private": False},
        {"repo": "acme/notes", "sha": SHA, "private": True},
        {"repo": "acme/older", "sha": SHA},
    ]
    found = citations.sources(tmp_path, "acme/widget", "c" * 40, context)
    assert found == {
        "acme/widget": {"tree": tmp_path / "repo", "sha": "c" * 40},
        "acme/docs": {"tree": tmp_path / "context/acme-docs", "sha": SHA},
    }


def test_block_quotes_and_links_the_exact_commit() -> None:
    candidate = {"id": "a", "path": "a.rs", "line": 1, "citations": [{**QUOTE, "sha": SHA}]}
    shown = citations.blocks([{"id": "a", "path": "a.rs", "line": 1}], [candidate])
    assert shown["a"] == (
        "\n\n> then `SORT_SEED` MUST be set\n>\n> — "
        f"[acme/docs@db23578 · sorting.md#L3-L4](https://github.com/acme/docs/blob/{SHA}/sorting.md#L3-L4)"
    )


def test_cited_words_link_nowhere() -> None:
    cited = {**QUOTE, "sha": SHA, "text": "see [the spec](https://example.org) and #12"}
    candidate = {"id": "a", "path": "a.rs", "line": 1, "citations": [cited]}
    shown = citations.blocks([{"id": "a", "path": "a.rs", "line": 1}], [candidate])
    assert "](https://example.org)" not in shown["a"] and "#12" not in shown["a"]


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("# Each body line starts with markers", "\\# Each body line starts with markers"),
        ("## twice", "\\## twice"),
        ("- an item", "\\- an item"),
        ("> quoted", "\\> quoted"),
        ("---", "\\---"),
        ("1. first", "1\\. first"),
        ("#12 stays a number", "#12 stays a number"),
    ],
)
def test_a_cited_line_never_renders_as_a_block_of_its_own(text: str, shown: str) -> None:
    quoted = citations.block([{**QUOTE, "sha": SHA, "text": text}])
    assert quoted.startswith("\n\n> " + shown.replace("#12", "#\u200b12") + "\n")


def test_a_moved_finding_or_a_leaking_citation_shows_nothing() -> None:
    candidate = {"id": "a", "path": "a.rs", "line": 1, "citations": [{**QUOTE, "sha": SHA}]}
    moved = [{"id": "a", "path": "a.rs", "line": 2}]
    assert citations.blocks(moved, [candidate]) == {}
    same = [{"id": "a", "path": "a.rs", "line": 1}]
    assert citations.blocks(same, [candidate], lambda words: True) == {}


def test_a_citation_of_the_anchored_lines_is_not_repeated() -> None:
    cited = {
        "repo": "acme/widget",
        "sha": SHA,
        "path": "a.rs",
        "line": 20,
        "end": 21,
        "text": "doc",
    }
    elsewhere = {**cited, "line": 40, "end": 40}
    candidate = {"id": "a", "path": "a.rs", "line": 20, "citations": [cited]}
    final: Any = [{"id": "a", "path": "a.rs", "line": 20}]
    assert citations.blocks(final, [candidate], repo="acme/widget") == {}
    both = {**candidate, "citations": [cited, elsewhere]}
    assert "#L40" in citations.blocks(final, [both], repo="acme/widget")["a"]
    assert "#L20-L21" in citations.blocks(final, [candidate], repo="acme/other")["a"]


def test_a_comment_compares_without_its_citations_but_with_its_own_quotation() -> None:
    cited = citations.block([{**QUOTE, "sha": SHA}])
    sign = "\n\n<sub><code>oak · abc1234</code></sub>"
    finding = "**T**\n\nThe spec says:\n\n> the seed is optional\n\nbut `sort` requires it."
    assert citations.without(finding + cited) == finding
    assert citations.without(finding + cited + cited + sign) == finding + sign
    assert citations.without(finding) == finding
    assert citations.without(finding + sign) == finding + sign


def test_a_citation_links_to_the_enterprise_host_and_is_stripped_from_it() -> None:
    candidate = {"id": "a", "path": "a.rs", "line": 1, "citations": [{**QUOTE, "sha": SHA}]}
    found = [{"id": "a", "path": "a.rs", "line": 1}]
    shown = citations.blocks(found, [candidate], web="https://git.example.com")["a"]
    assert f"](https://git.example.com/acme/docs/blob/{SHA}/sorting.md#L3-L4)" in shown
    assert citations.without("said" + shown) == "said"
