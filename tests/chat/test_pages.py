import contextlib
import urllib.request
from collections.abc import Iterator

import pytest

from oakagent.basis import egress
from oakagent.chat import pages


@pytest.mark.parametrize("url", ["https://en.wikipedia.org/wiki/Bitcoin", "https://bips.dev:443/"])
def test_an_https_url_is_a_page(url: str) -> None:
    assert pages.cited(url)


@pytest.mark.parametrize(
    "evidence",
    [
        "repo/src/plan.rs:1",
        "http://example.com/",
        "https://user@example.com/",
        "https://example.com:8443/",
        "https://example.com/a b",
        "https://example.com/x)[y](https://evil.example",
        "file:///etc/passwd",
    ],
)
def test_anything_else_is_no_page(evidence: str) -> None:
    assert not pages.cited(evidence)


def test_a_line_number_is_no_part_of_a_page() -> None:
    assert pages.bare("https://plans.example/a/spec.md:13") == "https://plans.example/a/spec.md"
    for same in ("https://plans.example:443/", "https://plans.example/a", "repo/src/plan.rs:1"):
        assert pages.bare(same) == same


def test_a_github_link_goes_through_the_redirect() -> None:
    assert pages.link("https://github.com/a/b/pull/1") == "https://redirect.github.com/a/b/pull/1"
    assert pages.link("https://bips.dev/77/") == "https://bips.dev/77/"


def test_the_text_of_a_page_drops_tags_scripts_and_styles() -> None:
    page = b"<html><style>p{}</style><p>Fees are <b>paid</b> &amp; kept.</p><script>x()</script>"
    assert pages.text(page, "text/html; charset=utf-8") == "\nFees are paid & kept."
    assert pages.text("café".encode("latin-1"), "text/plain; charset=latin-1") == "café"


def test_a_quote_holds_whitespace_aside_and_only_when_long_enough() -> None:
    assert pages.holds("Fees are\n  paid & kept.", "are paid &", 8)
    assert not pages.holds("Fees are paid.", "are paid", 8)
    assert not pages.holds(None, "anything at all", 8)
    assert not pages.holds("Fees are paid.", "Fees are kept", 8)


def test_a_redirect_never_leaves_https() -> None:
    handler = pages._HttpsOnly()
    asked = urllib.request.Request("https://a.example/")
    assert handler.redirect_request(asked, None, 302, "Found", {}, "http://a.example/") is None
    assert handler.redirect_request(asked, None, 302, "Found", {}, "https://b.example/") is not None


def test_nothing_is_fetched_without_a_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress, "proxy", lambda *a, **k: pytest.fail("proxy started"))
    assert pages.fetch(["repo/a.py:1", "https://127.0.0.1:8080/"]) == {}


def test_a_page_at_a_private_address_is_not_read() -> None:
    assert pages.fetch(["https://127.0.0.1/", "https://localhost/"]) == {}


def test_every_read_goes_through_a_proxy_to_public_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "*")
    reached = []

    @contextlib.contextmanager
    def proxy(reach: egress.Egress, timeout: float) -> Iterator[str]:
        reached.append(reach)
        yield "http://127.0.0.1:1"

    monkeypatch.setattr(egress, "proxy", proxy)
    assert pages.fetch(["https://example.com/"]) == {}
    assert reached == [egress.PublicHosts()]
