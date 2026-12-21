"""A loopback proxy that holds a provider key, so an agent with a shell in the sandbox never reads
the key. The agent can still spend the key through the proxy while it runs, within `serve`'s
limits."""

import dataclasses
import functools
import hmac
import itertools
import json
import re
import secrets
import socket
import threading
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from oakagent.basis import clock, config, disk, egress, errors

# The request headers a provider reads that the runtimes send: the body's type, the API version
# and betas, the client's names and its SDK's details, and OpenRouter's attribution. None names an
# account, organization or project to bill, as `OpenAI-Organization` would.
SENT = frozenset(
    {
        "content-type",
        "accept",
        "user-agent",
        "anthropic-version",
        "anthropic-beta",
        "x-app",
        "originator",
        "http-referer",
        "x-title",
    }
)
SDK = "x-stainless-"
# The routes the runtimes send to: Claude Code and OpenCode's Anthropic, OpenAI and compatible
# providers.
ROUTES = frozenset(
    {"/v1/messages", "/v1/messages/count_tokens", "/v1/chat/completions", "/v1/responses"}
)
# The queries the runtimes add to those routes: Claude Code asks for the beta Messages API. Any
# other is refused, since a query reaches the provider on the real key.
QUERIES = frozenset({"", "beta=true"})
# Codex reads each model's context window and tools from here, naming its own version.
CATALOG = re.compile(r"/v1/models(\?client_version=[0-9A-Za-z.-]{1,64})?", re.ASCII)
MAX_TOKENS = 128_000
# The Messages API's own limit on a request. A longer body would sit in oakagent's memory.
MAX_BODY = 32 * 1024 * 1024
# One session's runtime sends a few requests at once. Each connection may hold a body of
# `MAX_BODY` in this process's memory, outside the sandbox's limits, so they are kept few, and one
# that sends nothing for `IDLE_SECONDS` is closed.
CONNECTIONS = 32
IDLE_SECONDS = 300
OUTPUT_LIMITS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
# An agent's own tools are functions it runs in its sandbox. Any other tool type (web search and
# fetch, MCP connectors, code execution) runs at the provider, which reaches the network past the
# sandbox, and so do these fields.
AGENT_TOOLS = frozenset({"function", "custom"})
# Fields that have the provider fetch a URL, search the web or read state stored past this session.
PROVIDER_SIDE = (
    "mcp_servers",
    "container",
    "web_search_options",
    "plugins",
    "prompt",
    "previous_response_id",
    "conversation",
)
# The content the runtimes send: Anthropic's Messages, OpenAI's Chat Completions and Responses.
BLOCKS = frozenset(
    {
        "text",
        "image",
        "document",
        "tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
        "image_url",
        "input_audio",
        "file",
        "message",
        "input_text",
        "output_text",
        "refusal",
        "input_image",
        "input_file",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "reasoning",
        "summary_text",
        "reasoning_text",
    }
)
NESTED = ("content", "output", "summary")
# Inline sources only: a URL or an uploaded file would have the provider read it.
SOURCES = frozenset({"base64", "text"})
RELAYED = frozenset(
    {
        "content-type",
        "retry-after",
        "retry-after-ms",
        "x-should-retry",
        "request-id",
        "x-request-id",
    }
)
RATE_LIMITS = ("anthropic-ratelimit-", "x-ratelimit-")


def admitted(body: bytes, models: Callable[[str], bool] | None) -> bytes | None:
    """Returns the body to send, parsed and written again so that the provider reads what was
    checked, its output limit lowered to `MAX_TOKENS`. Returns `None` for a body that names a model
    `models` refuses, asks for more than one answer, asks the provider to run a tool, reach the
    network or read stored state, holds content of a kind no runtime sends, or is not a JSON
    object."""
    try:
        request = json.loads(body, parse_constant=_refuse)
        if (
            not isinstance(request, dict)
            or request.get("n", 1) != 1
            or _provider_side(request)
            or not _inline(request)
        ):
            return None
        model = request.get("model")
        # OpenRouter's `models` names fallbacks that `models` never vets.
        if models is not None and (
            "models" in request or not (isinstance(model, str) and models(model))
        ):
            return None
        over = {
            k: MAX_TOKENS
            for k in OUTPUT_LIMITS
            if k in request and not (type(request[k]) is int and request[k] <= MAX_TOKENS)
        }
        return json.dumps(request | over, separators=(",", ":")).encode()
    except (ValueError, RecursionError):
        # A body may parse and still nest deeper than the checks that walk it can follow, or
        # than it can be written again.
        return None


def _refuse(constant: str) -> object:
    raise ValueError(constant)


def _provider_side(request: dict) -> bool:
    return any(field in request for field in PROVIDER_SIDE) or not _agents_own(
        request.get("tools", [])
    )


def _agents_own(tools: object) -> bool:
    """Returns whether `tools` lists only the agent's own tools, alone or grouped under a
    `namespace`, as Codex sends those of an MCP server it runs."""
    return isinstance(tools, list) and all(
        isinstance(tool, dict)
        and isinstance(kind := tool.get("type", "custom"), str)
        and (kind in AGENT_TOOLS or (kind == "namespace" and _agents_own(tool.get("tools"))))
        for tool in tools
    )


def _inline(request: dict) -> bool:
    messages, items = request.get("messages", []), request.get("input", [])
    return (
        isinstance(messages, list)
        and all(isinstance(m, dict) and _content(m.get("content")) for m in messages)
        and _content(request.get("system"))
        and (isinstance(items, str) or (isinstance(items, list) and all(map(_item, items))))
    )


def _item(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    kind = item.get("type", "message")
    # Codex lists its tools here, not in the request's own `tools`, for the models that take it.
    return _agents_own(item.get("tools")) if kind == "additional_tools" else _block(item, kind)


def _content(value: object) -> bool:
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, list) and all(
        isinstance(block, dict) and _block(block, block.get("type")) for block in value
    )


def _block(block: dict, kind: object) -> bool:
    return (
        isinstance(kind, str)
        and kind in BLOCKS
        and not _remote(block)
        and all(_content(block[field]) for field in NESTED if field in block)
    )


def _remote(block: dict) -> bool:
    if "source" in block:
        source = block["source"]
        if not isinstance(source, dict):
            return True
        if not (isinstance(kind := source.get("type"), str) and kind in SOURCES):
            return True
    image = block.get("image_url")
    if isinstance(image, str) and not image.startswith("data:"):
        return True
    for part in (block, image, block.get("file")):
        if not isinstance(part, dict):
            continue
        if "file_id" in part or "file_url" in part:
            return True
        url = part.get("url")
        if url is not None and not (isinstance(url, str) and url.startswith("data:")):
            return True
    return False


def forwarded(name: str) -> bool:
    """Returns whether an agent's request header reaches the provider."""
    name = name.lower()
    return name in SENT or name.startswith(SDK)


def relayed(name: str) -> bool:
    """Returns whether a provider's reply header reaches the agent: its type, its request id and
    when to retry, but no account, organization or project it names."""
    name = name.lower()
    return name in RELAYED or name.startswith(RATE_LIMITS)


def _cut(connection: socket.socket) -> None:
    """Ends both directions of `connection`, which its handler's thread then closes."""
    with suppress(OSError):
        connection.shutdown(socket.SHUT_RDWR)


def _routed(path: str) -> bool:
    """Returns whether `path` is one of `ROUTES`, with a query of `QUERIES` or none."""
    route, mark, query = path.partition("?")
    return route in ROUTES and query in QUERIES and bool(query) == bool(mark)


def connect(target: SplitResult, timeout: float, via: tuple[str, int] | None) -> HTTPConnection:
    """Returns a connection to the host of `target`, through the proxy `via` of this machine if it
    has one."""
    secure = target.scheme == "https"
    host = target.hostname or ""
    port = target.port or (443 if secure else 80)
    kind = HTTPSConnection if secure else HTTPConnection
    connection = kind(*(via or (host, port)), timeout=timeout)
    if via:
        connection.set_tunnel(host, port)
    return connection


@dataclasses.dataclass
class _Session:
    """What the connections of one proxy share: the key they spend, where, and the limits."""

    key: str
    headers: Mapping[str, str]
    catalog: bool
    target: SplitResult
    timeout: float
    requests: int | None
    models: Callable[[str], bool] | None
    beat: Callable[[], None] | None
    capped: Callable[[], None] | None
    expected: bytes
    via: tuple[str, int] | None = dataclasses.field(default_factory=egress.upstream)
    sent: Iterator[int] = dataclasses.field(default_factory=lambda: itertools.count(1))
    counted: Counter[str] = dataclasses.field(default_factory=Counter)
    # Held to count a request to relay and to close, so none is relayed past the audit's counts.
    gate: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    closed: threading.Event = dataclasses.field(default_factory=threading.Event)
    held: set[socket.socket] = dataclasses.field(default_factory=set)


class _Forward(BaseHTTPRequestHandler):
    """Relays the requests of one connection within its session's limits."""

    protocol_version = "HTTP/1.1"

    def __init__(self, session: _Session, *args: Any) -> None:
        self.session = session
        super().__init__(*args)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(IDLE_SECONDS)
        with self.session.gate:
            self.session.held.add(self.connection)
            if self.session.closed.is_set():
                _cut(self.connection)

    def finish(self) -> None:
        with self.session.gate:
            self.session.held.discard(self.connection)
        super().finish()

    def refuse(self, code: int, *said: str) -> None:
        self.session.counted["refused"] += 1
        self.send_error(code, *said)

    def admitted(self) -> bytes | None:
        """Returns the body to relay, or None once the request was answered with its refusal."""
        session = self.session
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        offered = self.headers.get("x-api-key", bearer).encode()
        if not hmac.compare_digest(offered, session.expected):
            return self.refuse(403)
        if session.catalog and self.command == "GET" and CATALOG.fullmatch(self.path):
            return b""
        if self.command != "POST" or not _routed(self.path):
            return self.refuse(403)
        length = self.headers.get("Content-Length") or "0"
        # `isdigit` alone admits digits `int` refuses, such as a superscript.
        size = int(length) if length.isascii() and length.isdigit() else -1
        if not 0 <= size <= MAX_BODY:
            self.close_connection = True
            return self.refuse(413, "request too long", f"at most {MAX_BODY} bytes")
        body = admitted(self.rfile.read(size), session.models)
        if body is None:
            return self.refuse(403, "request refused", "a body this session may not send")
        most = session.requests
        if most is not None and next(session.sent) > most:
            session.counted["over_limit"] += 1
            if session.capped:
                session.capped()
            # The status is not 429, since agents retry a 429 without end and the stage would
            # only time out.
            self.send_error(402, "request limit reached", f"at most {most} per session")
            return None
        return body

    def relay(self) -> None:
        session = self.session
        if session.closed.is_set():
            self.close_connection = True
            return
        body = self.admitted()
        if body is None:
            return
        with session.gate:
            if session.closed.is_set():
                self.close_connection = True
                return
            session.counted["relayed"] += 1
        headers = {k: v for k, v in self.headers.items() if forwarded(k)}
        if self.headers.get("x-api-key") is not None:
            headers["x-api-key"] = session.key
        else:
            headers["Authorization"] = f"Bearer {session.key}"
        headers |= session.headers
        connection = connect(session.target, session.timeout, session.via)
        try:
            try:
                path = session.target.path + self.path[len("/v1") :]
                connection.request(self.command, path, body=body or None, headers=headers)
                response = connection.getresponse()
            except (OSError, HTTPException):
                # No answer came, or none that is HTTP.
                self.send_error(502)
                return
            self.stream(response)
        except (OSError, HTTPException):
            # Either side dropped the connection mid-stream. The agent sees a cut reply, as it
            # would without the proxy.
            self.close_connection = True
        finally:
            connection.close()

    def stream(self, response: HTTPResponse) -> None:
        """Forwards a reply piece by piece as it arrives."""
        self.send_response(response.status)
        for name, value in response.getheaders():
            if relayed(name):
                self.send_header(name, value)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        while chunk := response.read1(65536):
            if self.session.beat:
                self.session.beat()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")

    do_GET = do_POST = relay


@contextmanager
def serve(
    key: str,
    upstream: str,
    timeout: float = 3600,
    *,
    headers: Mapping[str, str] | None = None,
    catalog: bool = False,
    requests: int | None = None,
    models: Callable[[str], bool] | None = None,
    beat: Callable[[], None] | None = None,
    capped: Callable[[], None] | None = None,
    audit: Path | None = None,
) -> Iterator[tuple[str, str]]:
    """Yields `(base_url, local_key)` for a loopback proxy that adds the provider key upstream.

    The local key opens only this proxy, and only while it runs. While it runs, whoever holds the
    local key spends the provider key, within the limits below. On exit every connection still
    open is cut, and a request read after that is dropped. Only a POST to one of `ROUTES`
    naming a model `models` admits reaches the provider, and at most `requests` of them. With
    `catalog`, so does a GET of the provider's list of models. `headers` go upstream with the key:
    the agent sees neither them nor what it sent under their names. A body
    over `MAX_BODY` bytes is refused before it is read. `capped`
    is called for each request refused past that limit. `beat` is called for each relayed piece of
    a reply, the one sign of a model still answering. On exit, the counts of requests relayed,
    refused and over the limit are appended to `audit`.
    """
    problem = config.upstream_problem(upstream)
    if problem:
        raise errors.ConfigError(f"the provider upstream {problem}: {upstream}")
    local = "local-" + secrets.token_urlsafe(24)
    session = _Session(
        key,
        headers or {},
        catalog,
        urlsplit(upstream),
        timeout,
        requests,
        models,
        beat,
        capped,
        local.encode(),
    )
    handler = functools.partial(_Forward, session)
    server = egress.QuietServer(("127.0.0.1", 0), handler, connections=CONNECTIONS)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/v1", local
    finally:
        server.shutdown()
        server.server_close()
        # A client may hold a connection open past this point, and its thread the provider key.
        with session.gate:
            session.closed.set()
            for connection in session.held:
                _cut(connection)
        if audit is not None:
            counts = {k: session.counted[k] for k in ("relayed", "over_limit", "refused")}
            disk.append(audit, {"at": clock.now(), "kind": "key"} | counts)
