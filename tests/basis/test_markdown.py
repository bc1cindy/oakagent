import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from oakagent.basis import markdown

ZW = "​"


def test_inert_leaves_a_fenced_block_as_written() -> None:
    said = "Call @carol:\n\n```rust\nlet v: Vec<u8> = [1][0];\n```\n\nnot <img src=x>."
    assert markdown.inert(said) == (
        f"Call @{ZW}carol:\n\n```rust\nlet v: Vec<u8> = [1][0];\n```\n\nnot &lt;img src=x>."
    )
    assert markdown.inert("~~~\n@a <b>\n~~~~") == "~~~\n@a <b>\n~~~~"


@pytest.mark.parametrize(
    "language",
    [
        *("suggestion", "mermaid", "math", "geojson", "topojson", "stl"),
        # GitHub reads each of these as one of the above.
        *("Mermaid", " mermaid", "mermaid x", "mermaid,x", "&#109;ermaid", "suggestion:-0+1"),
    ],
)
def test_inert_leaves_no_block_github_acts_on(language: str) -> None:
    marked = f"{ZW}{language.strip()}"
    assert markdown.inert(f"```{language}\na\n```") == f"```{marked}\na\n```"
    assert markdown.inert(f"so:\n\n  ~~~~{language}\n  a\n  ~~~~\nb") == (
        f"so:\n\n  ~~~~{marked}\n  a\n  ~~~~\nb"
    )
    assert f"```{ZW}" in markdown.inert(f"> ```{language}\n> a\n> ```")
    assert f"```{ZW}" in markdown.inert(f"- ```{language}\n  a\n  ```\n\nb")


@pytest.mark.parametrize("language", ["", " ", "rust", "rust,ignore", "c++", "c#", "diff", "text"])
def test_inert_keeps_the_language_of_a_block_github_only_shows(language: str) -> None:
    said = f"```{language}\na\n```"
    assert markdown.inert(said) == said


def test_inert_leaves_no_formula_a_command() -> None:
    assert markdown.inert("$\\href{//e.example}{x}$") == f"$\\{ZW}href{{//e.example}}{{x}}$"
    assert markdown.inert("see $`\\href{//e.example}{x}`$") == (
        f"see ${ZW}`\\href{{//e.example}}{{x}}`$"
    )
    assert markdown.inert("set $HOME and `$PATH`") == "set $HOME and `$PATH`"


def test_inert_treats_an_unclosed_or_mismatched_fence_as_text() -> None:
    assert markdown.inert("```\n@carol") == f"{ZW}```\n@{ZW}carol"
    assert markdown.inert("```\n@carol\n~~~") == f"{ZW}```\n@{ZW}carol\n{ZW}~~~"
    assert markdown.inert("````\n@carol\n```") == f"{ZW}````\n@{ZW}carol\n{ZW}```"


def test_inert_leaves_no_entity_to_decode() -> None:
    said = "&#x40;carol &commat;dave &num;12 https&colon;//t.example www&period;t.example"
    assert markdown.inert(said) == (
        "&amp;#x40;carol &amp;commat;dave &amp;num;12 https&amp;colon;//t.example "
        "www&amp;period;t.example"
    )
    assert markdown.inert("a & b, `&#x40;c`") == "a &amp; b, `&#x40;c`"


def test_inline_text_keeps_no_fence_or_backtick_that_pairs_outside_it() -> None:
    fence = "```\n@org/security\n[click](https://evil.example)\n```"
    assert markdown.inline(fence) == "``` @org/security [click](https://evil.example) ```"
    assert markdown.inline("a ` @team") == f"a \\` @{ZW}team"
    assert markdown.inline("`ok` and `@x` but ` @y") == f"`ok` and `@x` but \\` @{ZW}y"
    assert markdown.inline("\\` `@z`") == f"\\\\\\` \\`@{ZW}z\\`"


def test_a_code_span_outlasts_every_backtick_run_in_it() -> None:
    assert markdown.code("src/a.rs:3") == "`src/a.rs:3`"
    assert markdown.code("docs/a`@org/team`.md") == "``docs/a`@org/team`.md``"
    assert markdown.code("``x") == "``` ``x ```"
    assert markdown.code("a\n```\nb") == "````a ``` b````"


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("@carol and @acme/team", f"@{ZW}carol and @{ZW}acme/team"),
        ("#12, GH-3 and acme/widget#4", f"#{ZW}12, GH-{ZW}3 and acme/widget#{ZW}4"),
        (
            "https://github.com/acme/widget/pull/1",
            f"https{ZW}://github{ZW}.com/acme/widget/pull/1",
        ),
        ("[a [b] c](https://e.example)", f"\\[a \\[b] c](https{ZW}://e.example)"),
        ("[ref]: https://e.example", f"\\[ref]: https{ZW}://e.example"),
        ("[^1] and [x][ref]", "\\[^1] and \\[x]\\[ref]"),
        ("![i](https://e.example/a.png) [l](https://e.example)", "i l"),
        (
            "<https://e.example> <img src=x> </details>",
            f"&lt;https{ZW}://e.example> &lt;img src=x> &lt;/details>",
        ),
        ("WWW.e.example HTTP://e.example", f"WWW{ZW}.e.example HTTP{ZW}://e.example"),
        ("mailto:a@b.example", f"mailto:a@{ZW}b.example"),
        ("ftp://e.example FTP://e.example", f"ftp{ZW}://e.example FTP{ZW}://e.example"),
        ("&#64;carol &commat;dave", f"&amp;#{ZW}64;carol &amp;commat;dave"),
        ("    @carol, indented", f"    @{ZW}carol, indented"),
        ("> ```\n> @carol\n> ```", f"> ```\n> @{ZW}carol\n> ```"),
        ("~~~ `x\n@carol\n~~~", "~~~ `x\n@carol\n~~~"),
        ("~~~\n@carol\n", f"{ZW}~~~\n@{ZW}carol\n"),
        ("[`a`](https://e.example)", f"\\[`a`](https{ZW}://e.example)"),
    ],
)
def test_inert_disarms_whatever_markdown_would_act_on(said: str, shown: str) -> None:
    assert markdown.inert(said) == shown


# Text GitHub renders live though it looks like code.
@pytest.mark.parametrize(
    "said",
    [
        "- a\n  ```\n@carol\n  ```",
        "1. a\n\n   ```\n@carol\n   ```",
        "- ```\n  ```\n  @carol\n  ```",
        "~~~ `\n~~~\n@carol\n~~~",
        "~~~a\r~~~\n@carol\n~~~",
        "| a | b |\n|---|---|\n| `x | @carol` |",
        "a ` b\n`@carol` c",
        "```` `a` `@carol`",
        # Taking the link out leaves a fence, a list, a table or a longer run of backticks.
        "[~~~](x)\n~~~\n@carol\n~~~",
        "[- a](x)\n  ~~~\n@carol\n  ~~~",
        "a | b\n-|[-](x)\n`x | @carol`",
        "``[](x)`@carol`",
        "``a``[](x)`b` `@carol`",
    ],
)
def test_what_only_looks_like_code_is_disarmed(said: str) -> None:
    assert "@carol" not in markdown.inert(said)
    assert "@carol" not in markdown.led("@dave", markdown.inert(said))


def test_a_block_in_a_list_item_stays_code_and_a_fence_goes_on_its_own_line() -> None:
    said = "1. Use this:\n\n   ```py\n   @cache\n\n   x = a[0]\n   ```\n2. Done."
    assert markdown.inert(said) == said
    assert markdown.led("@dave", "```\n@cache\n```") == "@dave\n\n```\n@cache\n```"
    assert markdown.led("@dave", "Done.") == "@dave Done."


def test_what_follows_a_text_or_a_mark_before_it_changes_no_code_in_it() -> None:
    assert markdown.inert("- ```\n  a") == f"- {ZW}```\n  a"
    assert markdown.quoted("a\n\n\t```\n") == "> a\n>\n>     ```\n>"


def test_a_link_after_a_digit_is_disarmed() -> None:
    assert markdown.inert("12https://e.example") == f"12https{ZW}://e.example"


def test_inline_disarms_the_same_on_one_line() -> None:
    assert markdown.inline("~~~\n@carol\n~~~") == f"~~~ @{ZW}carol ~~~"
    assert markdown.inline("> ```\n> @x\n> ```") == "> ``` > @x > ```"
    assert markdown.inline("``a`") == "\\`\\`a\\`"
    assert markdown.inline("[a](https://e.example)\n#5") == f"a #{ZW}5"


def test_a_backslash_before_a_bracket_cannot_undo_its_escape() -> None:
    # Escaping `[` after the writer's own backslash made `\\[`: a backslash, then a bracket that
    # opens a link.
    said = "\\[a \\[b]](//e.example)"
    assert markdown.inert(said) == "\\[a \\[b]](//e.example)"
    assert markdown.inert("\\\\[x](//e.example)") == f"\\\\{ZW}x"
    assert markdown.inert("\\\\[b] [c]") == "\\\\\\[b] \\[c]"


# Text with no backtick or tilde has no code span or fence, so nothing in it is left as written.
# GitHub links a bare scheme or `www.` only where no letter comes right before it.
PLAIN = st.text(alphabet=st.sampled_from(list("@#[]()!<>&:/.\\ \nGHhtpsfwWa1-_")), max_size=40)
ACTIVE = re.compile(
    r"@[A-Za-z0-9]|#\d|GH-\d|(?<!\\)(?:\\\\)*\[|<[A-Za-z/!?]|(?<![A-Za-z])(?:(?:https?|ftp)://|www\.)",
    re.IGNORECASE,
)


@given(PLAIN)
def test_plain_text_keeps_nothing_markdown_acts_on(said: str) -> None:
    assert not ACTIVE.search(markdown.inert(said))
    shown = markdown.inline(said)
    assert not ACTIVE.search(shown) and "\n" not in shown


@pytest.mark.parametrize(
    "said",
    [
        "thanks @maintainer",
        "see #12",
        "GH-12",
        "[x](http://a)",
        "http://a.example",
        "www.a.example",
        # Nothing is code in a commit message.
        "the `@property` of `Closes #12`",
        "```\n@maintainer\n```",
    ],
)
def test_text_that_reaches_someone_or_somewhere_refers(said: str) -> None:
    assert markdown.refers(said)


@pytest.mark.parametrize("said", ["plain words", "a & b < c", "C# code"])
def test_text_that_reaches_no_one_and_nowhere_does_not_refer(said: str) -> None:
    assert not markdown.refers(said)
