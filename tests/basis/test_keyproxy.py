import http.client
import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from oakagent.basis import egress, errors, keyproxy
from proxies import connect_proxy


def plain(host: str, port: int, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPConnection(host, port, timeout=timeout)


@contextmanager
def upstream(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with patch.object(keyproxy, "HTTPSConnection", plain):
            yield f"https://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def post(url: str, key: str, body: bytes = b"{}") -> http.client.HTTPResponse:
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    return urllib.request.urlopen(request, timeout=10)


class Quiet(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


def test_the_agent_key_opens_only_the_proxy_which_alone_sends_the_real_key():
    seen: list[tuple[str, str | None, bytes]] = []

    class Upstream(Quiet):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b"data: done\n")

    with upstream(Upstream) as origin, keyproxy.serve("sk-real", origin + "/api/gw/v1") as served:
        base, local = served
        assert "sk-real" not in base + local
        with post(base + "/chat/completions", local, b'{"x":1}') as response:
            assert response.read() == b"data: done\n"
        with pytest.raises(urllib.error.HTTPError):
            post(base + "/chat/completions", "sk-real", b'{"x":1}')
    assert seen == [("/api/gw/v1/chat/completions", "Bearer sk-real", b'{"x":1}')]


def test_the_anthropic_header_is_accepted_and_forwarded_in_kind():
    seen: list[tuple[str | None, str | None, str | None]] = []

    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(
                (
                    self.headers.get("x-api-key"),
                    self.headers.get("Authorization"),
                    self.headers.get("anthropic-version"),
                )
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    def send(url: str, key: str) -> http.client.HTTPResponse:
        request = urllib.request.Request(
            url,
            data=b"{}",
            method="POST",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        )
        return urllib.request.urlopen(request, timeout=10)

    with upstream(Upstream) as origin, keyproxy.serve("sk-real", origin + "/v1") as served:
        base, local = served
        with send(base + "/messages", local) as response:
            assert response.read() == b"ok" and "sk-real" not in str(response.headers)
        with pytest.raises(urllib.error.HTTPError) as refused:
            send(base + "/messages", "wrong")
        assert refused.value.code == 403
    assert seen == [("sk-real", None, "2023-06-01")]


def test_only_the_request_headers_a_runtime_needs_reach_the_provider():
    seen: list[dict[str, str]] = []

    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    sent = {
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "prompt-caching-2024-07-31",
        "User-Agent": "claude-cli/1.0",
        "X-Stainless-Lang": "js",
        "OpenAI-Organization": "org-other",
        "OpenAI-Project": "proj-other",
        "Accept-Encoding": "gzip",
        "X-Forwarded-For": "10.0.0.1",
    }
    with upstream(Upstream) as origin, keyproxy.serve("sk-real", origin + "/v1") as served:
        base, local = served
        request = urllib.request.Request(
            base + "/chat/completions",
            data=b"{}",
            method="POST",
            headers=sent | {"Authorization": f"Bearer {local}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.read() == b"ok"
    [headers] = seen
    assert {"anthropic-version", "anthropic-beta", "user-agent", "x-stainless-lang"} <= set(headers)
    assert not headers.keys() & {"openai-organization", "openai-project", "x-forwarded-for"}
    # The reply's encoding is not relayed, so it must come as is.
    assert headers.get("accept-encoding", "identity") == "identity"
    assert headers["authorization"] == "Bearer sk-real"


def test_each_relayed_piece_of_a_reply_is_reported():
    class Reply(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b"data: done\n")

    beats: list[int] = []
    with (
        upstream(Reply) as origin,
        keyproxy.serve("k", origin + "/v1", beat=lambda: beats.append(1)) as (base, local),
    ):
        assert beats == []
        with post(base + "/chat/completions", local) as response:
            response.read()
    assert beats


def test_an_upstream_stream_cut_midway_reaches_the_agent_as_a_cut_reply():
    class Cut(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"5\r\nhello\r\n")
            self.close_connection = True

    with (
        upstream(Cut) as origin,
        keyproxy.serve("k", origin + "/v1") as (base, local),
        post(base + "/chat/completions", local) as response,
        pytest.raises(http.client.IncompleteRead),
    ):
        response.read()


def echo() -> tuple[type[BaseHTTPRequestHandler], list[tuple[str, bytes]]]:
    seen: list[tuple[str, bytes]] = []

    class Echo(Quiet):
        def do_POST(self):
            seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    return Echo, seen


@pytest.mark.parametrize(
    ("method", "route"),
    [
        ("POST", "/messages/batches"),
        ("GET", "/files"),
        ("POST", "/files"),
        ("GET", "/messages"),
        ("POST", "/models"),
        ("POST", "/messages/../messages/batches"),
        ("POST", "/messages/%2e%2e/files"),
        ("POST", "//messages"),
        ("POST", "/chat/completions/"),
    ],
)
def test_only_the_routes_agents_use_reach_the_provider(method: str, route: str):
    handler, seen = echo()
    with upstream(handler) as origin, keyproxy.serve("sk-real", origin + "/v1") as (base, local):
        request = urllib.request.Request(
            base + route,
            data=b'{"model": "m"}' if method == "POST" else None,
            method=method,
            headers={"x-api-key": local},
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        assert refused.value.code == 403
        with post(base + "/messages?beta=true", local, b'{"model": "m"}') as response:
            assert response.read() == b"ok"
    assert seen == [("/v1/messages?beta=true", b'{"model":"m"}')]


@pytest.mark.parametrize("query", ["?beta=true&x=1", "?stream=true", "?beta=false", "?"])
def test_a_query_no_runtime_sends_is_refused(query: str):
    handler, seen = echo()
    with upstream(handler) as origin, keyproxy.serve("k", origin + "/v1") as (base, local):
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(base + "/messages" + query, local, b'{"model": "m"}')
        assert refused.value.code == 403
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"model": "dearer"}',
        b'{"max_tokens": 10}',
        b'{"model": "m", "n": 8}',
        b'{"model": "m", "models": ["dearer"]}',
        b"[]",
        b"not json",
        b'{"model": "m", "temperature": NaN}',
    ],
)
def test_a_body_naming_another_model_or_many_answers_is_refused(body: bytes):
    handler, seen = echo()
    with (
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1", models={"m"}.__contains__) as (base, local),
    ):
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(base + "/messages", local, body)
        assert refused.value.code == 403
    assert seen == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"model": "m", "tools": [{"type": "web_search_20250305", "name": "web_search"}]}',
        b'{"model": "m", "tools": [{"type": "web_fetch_20250910", "name": "web_fetch"}]}',
        b'{"model": "m", "tools": [{"type": "mcp", "server_url": "https://x.example"}]}',
        b'{"model": "m", "tools": [{"type": "web_search"}]}',
        b'{"model": "m", "mcp_servers": [{"type": "url", "url": "https://x.example"}]}',
        b'{"model": "m", "container": "c"}',
        b'{"model": "m", "web_search_options": {}}',
        b'{"model": "m", "tools": "web_search"}',
    ],
)
def test_a_body_asking_the_provider_to_reach_the_network_is_refused(body: bytes):
    handler, seen = echo()
    with (
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1", models={"m"}.__contains__) as (base, local),
    ):
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(base + "/messages", local, body)
        assert refused.value.code == 403
    assert seen == []


def image(source: dict) -> dict:
    return {"type": "image", "source": source}


INLINE = "data:image/png;base64,iVBORw0KGgo="


@pytest.mark.parametrize(
    "request_",
    [
        {
            "messages": [
                {
                    "role": "user",
                    "content": [image({"type": "url", "url": "https://x.example/a.png"})],
                }
            ]
        },
        {"messages": [{"role": "user", "content": [image({"type": "file", "file_id": "file_1"})]}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "document",
                            "source": {"type": "url", "url": "https://x.example/a.pdf"},
                        }
                    ],
                }
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t",
                            "content": [image({"type": "url", "url": "https://x.example"})],
                        }
                    ],
                }
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "search_result", "source": "https://x.example", "content": []}
                    ],
                }
            ]
        },
        {"messages": [{"role": "user", "content": [{"type": "container_upload", "file_id": "f"}]}]},
        {"system": [{"type": "web_search_tool_result", "content": []}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "https://x.example/a.png"}}
                    ],
                }
            ]
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": "https://x.example/a.png"}],
                }
            ]
        },
        {
            "messages": [
                {"role": "user", "content": [{"type": "file", "file": {"file_id": "file_1"}}]}
            ]
        },
        {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_image", "image_url": "https://x.example/a.png"}],
                }
            ]
        },
        {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "file_1"}]}]},
        {
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_file", "file_url": "https://x.example/a.pdf"}],
                }
            ]
        },
        {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_1"}]}]},
        {"input": [{"type": "item_reference", "id": "msg_1"}]},
        {
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "c",
                    "output": [{"type": "input_image", "image_url": "https://x.example"}],
                }
            ]
        },
        {"input": "hi", "previous_response_id": "resp_1"},
        {"input": "hi", "conversation": "conv_1"},
        {"prompt": {"id": "pmpt_1"}},
        {"messages": [], "plugins": [{"id": "web"}]},
        {"messages": "hi"},
        {"input": {"role": "user"}},
    ],
)
def test_a_body_asking_the_provider_to_fetch_or_recall_anything_is_refused(request_: dict):
    assert keyproxy.admitted(json.dumps({"model": "m"} | request_).encode(), None) is None


def test_the_content_the_runtimes_send_passes():
    anthropic = {
        "model": "m",
        "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "t", "signature": "x"},
                    {"type": "redacted_thinking", "data": "x"},
                    {
                        "type": "tool_use",
                        "id": "t",
                        "name": "read",
                        "input": {"url": "a", "type": "x"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t",
                        "content": [
                            {"type": "text", "text": "x"},
                            image({"type": "base64", "media_type": "image/png", "data": "iVBO"}),
                        ],
                    },
                    {"type": "document", "source": {"type": "base64", "data": "JVBE"}},
                ],
            },
        ],
    }
    chat = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "s"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "x"},
                    {"type": "image_url", "image_url": {"url": INLINE}},
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
                ],
            },
            {"role": "tool", "tool_call_id": "c", "content": "out"},
        ],
    }
    responses = {
        "model": "m",
        "instructions": "s",
        "input": [
            {"role": "developer", "content": "s"},
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "x"},
                    {"type": "input_image", "image_url": INLINE},
                    {
                        "type": "input_file",
                        "filename": "a.pdf",
                        "file_data": "data:application/pdf;base64,JVBE",
                    },
                ],
            },
            {
                "type": "reasoning",
                "id": "r",
                "encrypted_content": "x",
                "summary": [{"type": "summary_text", "text": "t"}],
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "x"}],
            },
            {"type": "function_call", "call_id": "c", "name": "bash", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c", "output": "out"},
        ],
        "store": False,
    }
    for request in (anthropic, chat, responses):
        assert json.loads(keyproxy.admitted(json.dumps(request).encode(), None) or b"") == request


def test_the_provider_reads_the_body_that_was_checked():
    block = b'{"type": "image", "source": {"type": "url", "type": "base64", "data": "iVBO"}}'
    body = b'{"model": "m", "messages": [{"role": "user", "content": [%s]}]}' % block
    sent = keyproxy.admitted(body, None) or b""
    assert sent.count(b'"type"') == 2 and b"url" not in sent


def test_only_the_reply_headers_an_agent_needs_reach_it():
    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(429)
            for name, value in [
                ("Content-Type", "application/json"),
                ("Retry-After", "3"),
                ("request-id", "req_1"),
                ("anthropic-ratelimit-requests-remaining", "0"),
                ("anthropic-organization-id", "org-secret"),
                ("openai-organization", "org-secret"),
                ("openai-project", "proj-secret"),
                ("Set-Cookie", "session=secret"),
                ("Content-Length", "2"),
            ]:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(b"no")

    with upstream(Upstream) as origin, keyproxy.serve("k", origin + "/v1") as (base, local):
        with pytest.raises(urllib.error.HTTPError) as refused:
            post(base + "/messages", local)
        headers = {k.lower() for k in refused.value.headers}
    assert "secret" not in str(refused.value.headers)
    assert {"content-type", "retry-after", "request-id"} <= headers
    assert "anthropic-ratelimit-requests-remaining" in headers


def test_the_agent_s_own_function_tools_pass():
    tools = [
        {"name": "read", "input_schema": {"type": "object"}},
        {"type": "custom", "name": "grep", "input_schema": {"type": "object"}},
        {"type": "function", "function": {"name": "bash", "parameters": {}}},
    ]
    assert keyproxy.admitted(json.dumps({"model": "m", "tools": tools}).encode(), None)


@pytest.mark.parametrize("listed", ["request", "item"])
def test_tools_grouped_under_a_namespace_are_judged_one_by_one(listed: str):
    def sent(*tools: object) -> bytes | None:
        group = [{"type": "namespace", "name": "mcp__files", "tools": list(tools)}]
        item = {"input": [{"type": "additional_tools", "role": "developer", "tools": group}]}
        body = {"model": "m"} | (item if listed == "item" else {"tools": group})
        return keyproxy.admitted(json.dumps(body).encode(), None)

    read = {"type": "function", "name": "read_file"}
    assert sent(read)
    assert not sent(read, {"type": "web_search"})
    assert not sent({"type": "namespace", "name": "n", "tools": [{"type": "mcp"}]})


@pytest.mark.parametrize(
    "body",
    [
        {"tools": [{"type": "namespace", "name": "n"}]},
        {"input": [{"type": "additional_tools"}]},
        {"input": [{"role": "user", "content": [{"type": "additional_tools", "tools": []}]}]},
    ],
)
def test_a_group_that_lists_no_tools_is_refused(body: dict):
    assert not keyproxy.admitted(json.dumps({"model": "m"} | body).encode(), None)


def test_the_catalog_is_read_and_the_account_named_only_by_the_proxy():
    seen: list[tuple[str, str, str | None, str | None]] = []

    class Upstream(Quiet):
        def answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            names = ("Authorization", "ChatGPT-Account-ID")
            seen.append((self.command, self.path, *(self.headers.get(n) for n in names)))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        do_GET = do_POST = answer

    def ask(base: str, key: str, route: str, body: bytes | None = None) -> int:
        headers = {"Authorization": f"Bearer {key}", "chatgpt-account-id": "acct-other"}
        request = urllib.request.Request(base + route, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    account = {"ChatGPT-Account-ID": "acct-1"}
    listed = "/models?client_version=0.157.1"
    with (
        upstream(Upstream) as origin,
        keyproxy.serve("real", origin + "/codex", headers=account, catalog=True) as (base, local),
        keyproxy.serve("real", origin + "/codex") as (other, held),
    ):
        assert ask(base, local, listed) == 200
        assert ask(base, local, "/responses", b'{"model": "m"}') == 200
        assert ask(base, "wrong", listed) == 403
        assert ask(base, local, listed + "&x=1") == 403
        assert ask(base, local, "/models/m") == 403
        assert ask(other, held, listed) == 403
    assert seen == [
        ("GET", "/codex" + listed, "Bearer real", "acct-1"),
        ("POST", "/codex/responses", "Bearer real", "acct-1"),
    ]


@pytest.mark.parametrize("length", [str(keyproxy.MAX_BODY + 1), "many", "-1", "\u00b2"])
def test_a_body_too_long_to_hold_is_refused_before_it_is_read(length: str):
    handler, seen = echo()
    with (
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1") as (base, local),
    ):
        host, port = base.removeprefix("http://").split("/")[0].split(":")
        connection = http.client.HTTPConnection(host, int(port), timeout=10)
        connection.putrequest("POST", "/v1/messages")
        connection.putheader("Authorization", f"Bearer {local}")
        connection.putheader("Content-Length", length)
        connection.endheaders()
        assert connection.getresponse().status == 413
        connection.close()
    assert seen == []


def test_a_query_the_provider_cannot_be_sent_is_answered_not_dropped():
    handler, seen = echo()
    with (
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1") as (base, local),
    ):
        host, port = base.removeprefix("http://").split("/")[0].split(":")
        with socket.create_connection((host, int(port)), timeout=10) as client:
            head = f"POST /v1/messages?a\x7f HTTP/1.1\r\nAuthorization: Bearer {local}\r\n"
            client.sendall(head.encode() + b"Content-Length: 2\r\n\r\n{}")
            assert client.recv(12) == b"HTTP/1.1 403"
    assert seen == []


def test_an_output_limit_above_the_cap_is_lowered_to_it():
    handler, seen = echo()
    asked = {
        "model": "m",
        "max_tokens": 10**7,
        "max_output_tokens": "x",
        "max_completion_tokens": 9,
    }
    with (
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1") as (base, local),
        post(base + "/responses", local, json.dumps(asked).encode()) as response,
    ):
        response.read()
    [(_, body)] = seen
    cap = keyproxy.MAX_TOKENS
    assert json.loads(body) == asked | {"max_tokens": cap, "max_output_tokens": cap}


def test_requests_past_the_cap_never_reach_the_provider_and_each_session_counts_its_own():
    seen: list[str] = []

    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    capped: list[str] = []
    with upstream(Upstream) as origin:
        for _ in range(2):
            with keyproxy.serve(
                "k", origin + "/v1", requests=2, capped=lambda: capped.append("over")
            ) as (base, local):
                for _ in range(2):
                    with post(base + "/chat/completions", local) as response:
                        assert response.read() == b"ok"
                with pytest.raises(urllib.error.HTTPError) as refused:
                    post(base + "/chat/completions", local)
                assert refused.value.code == 402
    assert len(seen) == 4 and capped == ["over", "over"]


@pytest.mark.parametrize("loopback", ["127.0.0.1", "localhost"])
def test_a_loopback_upstream_may_be_plain_http(loopback: str):
    seen: list[str | None] = []

    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://{loopback}:{server.server_address[1]}/v1"
    try:
        with (
            keyproxy.serve("sk-real", origin) as (base, local),
            post(base + "/chat/completions", local) as response,
        ):
            assert response.read() == b"ok"
    finally:
        server.shutdown()
        server.server_close()
    assert seen == ["Bearer sk-real"]


@pytest.mark.parametrize("origin", ["http://api.example/v1", "https:///v1", "api.example/v1"])
def test_an_upstream_that_is_not_https_is_refused(origin: str):
    with pytest.raises(errors.ConfigError, match="https"), keyproxy.serve("k", origin):
        pass


def test_a_connection_held_open_spends_no_key_once_the_proxy_closes(tmp_path: Path):
    seen: list[str] = []

    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    audit = tmp_path / "audit.jsonl"

    def ask(client: http.client.HTTPConnection, local: str) -> bytes:
        headers = {"Authorization": f"Bearer {local}", "Content-Type": "application/json"}
        client.request("POST", "/v1/chat/completions", body=b"{}", headers=headers)
        return client.getresponse().read()

    with upstream(Upstream) as origin:
        with keyproxy.serve("sk-real", origin + "/v1", audit=audit) as (base, local):
            port = int(base.rsplit(":", 1)[1].split("/")[0])
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            assert ask(client, local) == b"ok"
        with pytest.raises((OSError, http.client.HTTPException)):
            ask(client, local)
        client.close()
    assert seen == ["/v1/chat/completions"]
    [record] = [json.loads(line) for line in audit.read_text().splitlines()]
    assert record["relayed"] == 1


def test_a_session_s_requests_are_counted_in_its_audit(tmp_path: Path):
    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    audit = tmp_path / "egress.jsonl"
    with (
        upstream(Upstream) as origin,
        keyproxy.serve("k", origin + "/v1", requests=1, audit=audit) as (base, local),
    ):
        with post(base + "/chat/completions", local) as response:
            response.read()
        for key in (local, "wrong"):
            with pytest.raises(urllib.error.HTTPError):
                post(base + "/chat/completions", key)
    [record] = [json.loads(line) for line in audit.read_text().splitlines()]
    assert record["kind"] == "key" and record["at"]
    assert (record["relayed"], record["over_limit"], record["refused"]) == (1, 1, 1)


def test_behind_an_egress_proxy_the_provider_is_reached_through_it(
    monkeypatch: pytest.MonkeyPatch,
):
    class Upstream(Quiet):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    with upstream(Upstream) as origin, connect_proxy() as (outer, seen):
        monkeypatch.setenv(egress.UPSTREAM_ENV, outer)
        with (
            keyproxy.serve("sk-real", origin + "/v1") as (base, local),
            post(base + "/chat/completions", local) as response,
        ):
            assert response.read() == b"ok"
    assert seen == [f"CONNECT {origin.removeprefix('https://')} HTTP/1.1"]


def test_a_request_nested_past_the_recursion_limit_is_refused():
    assert keyproxy.admitted(b"[" * 100_000, None) is None


def test_content_nested_past_the_recursion_limit_is_refused():
    # Few enough levels for the JSON to parse, and too many for the checks that walk it.
    depth = 400
    opened, closed = '{"type":"tool_result","content":[' * depth, "]}" * depth
    body = '{"model":"m","messages":[{"role":"user","content":[' + opened + closed + "]}]}"
    assert keyproxy.admitted(body.encode(), None) is None


@pytest.mark.parametrize(
    "request_",
    [
        {"tools": [{"type": ["function"]}]},
        {"tools": [{"type": {"function": 1}}]},
        {"messages": [{"content": [image({"type": ["base64"]})]}]},
        {"messages": [{"content": [image({"type": {"base64": 1}})]}]},
    ],
)
def test_a_type_that_is_no_text_is_refused(request_: dict):
    assert keyproxy.admitted(json.dumps({"model": "m"} | request_).encode(), None) is None


def test_a_session_holds_few_connections_and_an_idle_one_is_closed():
    handler, _ = echo()
    with (
        patch.object(keyproxy, "CONNECTIONS", 2),
        patch.object(keyproxy, "IDLE_SECONDS", 0.2),
        upstream(handler) as origin,
        keyproxy.serve("k", origin + "/v1") as (base, _local),
    ):
        host, port = base.removeprefix("http://").split("/")[0].split(":")
        held = [socket.create_connection((host, int(port)), timeout=5) for _ in range(3)]
        # The third is closed on arrival; the two held are closed once idle.
        assert [client.recv(1) for client in reversed(held)] == [b"", b"", b""]
        for client in held:
            client.close()
