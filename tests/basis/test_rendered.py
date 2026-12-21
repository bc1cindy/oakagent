"""What GitHub's own Markdown parser makes of the text the bot writes. It is read with `cmark-gfm`,
and skipped where that is not installed."""

import re
import shutil
import subprocess

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from oakagent.basis import images, markdown

CMARK = shutil.which("cmark-gfm")
pytestmark = pytest.mark.skipif(CMARK is None, reason="cmark-gfm is not installed")

FOOT = "\n\n<sub><code>oakagent</code></sub>\n<!-- oakagent:reply 0123 -->"
IMAGE = '<img src="//e.example/a">'
BLOCKS = (
    *("- ", "1. ", "10. ", "> ", " ", "  ", "   ", "    ", "\t", "# ", "\n", "\n\n", "\r", "\r\n"),
    *("`", "``", "```", "````", "~~~", "~~~~", "\n```\n", "\n  ```\n", "\n- ```\n", "\n   ~~~\n"),
    *("|", "|-|", "---|---", "\n|---|---|\n", "\\", "a", "\f", "\u00a0", "[", "](x)", "](x`)"),
    *("[a](x)", "[](x)", "[~~~](x)", "[- a](x)", "[-](x)", "[`](x)", "<b", "<div>", "</div>"),
)
WORDS = ("@v", "\n@v\n", "\n  @v\n", "`@v`", "#12", "https://a.example/b")
IMAGES = (
    *(IMAGE, f"\n{IMAGE}\n", f"\n  {IMAGE}\n", f"`{IMAGE}`", "![a](//e.example/a)"),
    *("`![a](//e.example/a)`", "https://a.example/b", "<!--", "-->", "<pre>", "</pre>", "<?", "?>"),
    *("<details>\n", "<a b='", "'", ">"),
)


def written(*parts: str) -> st.SearchStrategy[str]:
    return st.lists(st.sampled_from(parts), max_size=14).map("".join)


def live(text: str) -> str:
    """The page GitHub makes of `text`, without what it shows as code or leaves out."""
    assert CMARK
    options = ("--unsafe", "-e", "table", "-e", "autolink", "-e", "strikethrough")
    page = subprocess.run(
        [CMARK, *options], input=text.encode(), capture_output=True, check=True
    ).stdout.decode()
    page = re.sub(r"<!--.*?(?:-->|\Z)|<\?.*?(?:\?>|\Z)", " ", page, flags=re.S)
    return re.sub(r"<pre><code.*?</pre>|<code>.*?</code>", " ", page, flags=re.S)


@settings(max_examples=600, deadline=None)
@given(written(*BLOCKS, *WORDS), written(*BLOCKS, *WORDS))
def test_text_made_inert_reaches_no_one(first: str, second: str) -> None:
    one, two = markdown.inert(first), markdown.inert(second)
    line = f'- "{markdown.inline(first)}": {markdown.inline(second)}\n- `a`: `@v`'
    for body in (f"{one}\n\n{two}", markdown.led("Said:", one), markdown.quoted(one), line):
        assert not re.search(r"@v|#12|<a |<div", live(body + FOOT)), body


@settings(max_examples=1500, deadline=None)
@given(written(*BLOCKS, *IMAGES), st.sampled_from(["", FOOT]))
def test_an_image_from_elsewhere_is_never_let_through(said: str, foot: str) -> None:
    if images.outside(said + foot) is None:
        assert not re.search(r'<img [^>]*src="//e\.example', live(said + foot))
