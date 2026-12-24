"""Web pages a chat answer cites. The harness reads each one again, over https and through a proxy
that reaches public addresses only, and looks for the quote in its text."""

import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any

import oakagent
from oakagent.basis import egress
from oakagent.basis.text import flat

PAGE_BYTES = 2_000_000
PAGES = 10
SECONDS = 20
# Without brackets, quotes or spaces, so a URL that matches cannot end its own Markdown link.
URL = re.compile(r"https://[A-Za-z0-9.-]+(?::443)?(?:/[^\s<>\"'`()\[\]{}\\^|]*)?")
UNREAD = (OSError, ValueError, LookupError, urllib.error.URLError)


def cited(evidence: str) -> bool:
    """Returns whether `evidence` names a web page, and not a line of a tree."""
    return URL.fullmatch(evidence) is not None


def bare(evidence: str) -> str:
    """Returns the URL of a page cited with a line number, as a tree's file is, and anything else as
    it is."""
    return re.sub(r"(https://[^/]+/.*[^/]):\d+", r"\1", evidence) if cited(evidence) else evidence


def link(url: str) -> str:
    """Returns the address a reply links to. A link to `github.com` would leave a mention in the
    issue or pull request it names, so it goes through GitHub's redirect."""
    parts = urllib.parse.urlsplit(url)
    moved = parts._replace(netloc="redirect.github.com")
    return urllib.parse.urlunsplit(moved) if parts.hostname == "github.com" else url


class _Text(HTMLParser):
    HIDDEN = frozenset({"script", "style", "noscript", "template", "svg"})
    BREAKS = frozenset({"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "pre", "section"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def text(body: bytes, content_type: str) -> str:
    """Returns the visible text of an HTML page, and any other text as it is."""
    charset = re.search(r"charset=\"?([\w-]+)", content_type)
    decoded = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
    if "html" not in content_type:
        return decoded
    parser = _Text()
    parser.feed(decoded)
    parser.close()
    return "".join(parser.parts)


def holds(page: str | None, quote: str, least: int) -> bool:
    """Returns whether `quote`, at least `least` characters besides spaces, is on the page."""
    wanted = flat(quote)
    return page is not None and len(wanted.replace(" ", "")) >= least and wanted in flat(page)


class _Through(urllib.request.BaseHandler):
    """Sends every request to the proxy. `ProxyHandler` would let `no_proxy` skip it."""

    handler_order = 100

    def __init__(self, proxy: str) -> None:
        self.proxy = urllib.parse.urlsplit(proxy).netloc

    def https_open(self, req: urllib.request.Request) -> None:
        req.set_proxy(self.proxy, "http")

    http_open = https_open


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> urllib.request.Request | None:
        return (
            super().redirect_request(req, fp, code, msg, headers, newurl) if cited(newurl) else None
        )


def fetch(urls: Iterable[str]) -> dict[str, str]:
    """Returns the text of each page that can be read, of the first `PAGES` asked for."""
    wanted = list(dict.fromkeys(filter(cited, urls)))[:PAGES]
    found: dict[str, str] = {}
    if not wanted:
        return found
    with egress.proxy(egress.PublicHosts(), SECONDS) as proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _Through(proxy), _HttpsOnly
        )
        opener.addheaders = [("User-Agent", oakagent.USER_AGENT), ("Accept", "text/*")]
        for url in wanted:
            try:
                with opener.open(url, timeout=SECONDS) as response:
                    kind = response.headers.get("Content-Type", "")
                    found[url] = text(response.read(PAGE_BYTES), kind)
            except UNREAD:
                continue
    return found
