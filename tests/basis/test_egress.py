import contextlib
import ipaddress
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import patch

import pytest

from oakagent.basis import egress, errors
from proxies import connect_proxy


def answers(*addresses: str):
    return lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", (a, port)) for a in addresses
    ]


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        (("93.184.216.34",), "93.184.216.34"),
        (("192.168.0.1",), None),
        (("10.0.0.5",), None),
        (("127.0.0.1",), None),
        (("100.64.0.1",), None),
        (("169.254.1.1",), None),
        (("169.254.169.254",), None),
        (("0.0.0.0",), None),
        (("168.63.129.16",), None),
        (("::ffff:168.63.129.16",), None),
        (("64:ff9b::a83f:8110",), None),
        (("224.0.0.1",), None),
        (("ff0e::1",), None),
        (("::1",), None),
        (("fd00:ec2::254",), None),
        (("::ffff:127.0.0.1",), None),
        (("::127.0.0.1",), None),
        (("64:ff9b::a00:5",), None),
        (("2002:a00:5::",), None),
        (("2001:0:4136:e378:8000:63bf:f5ff:fffe",), None),
        (("::ffff:0:a00:1",), None),
        (("fec0::1",), None),
        (("2606:4700::1111",), "2606:4700::1111"),
        (("64:ff9b::5db8:d822",), "64:ff9b::5db8:d822"),
        (("93.184.216.34", "10.0.0.5"), None),
        ((), None),
    ],
)
def test_only_names_whose_every_address_is_public_are_reached(
    found: tuple[str, ...], expected: str | None
):
    with patch.object(socket, "getaddrinfo", answers(*found)):
        assert (egress.addresses("host.example", 443) or [None])[0] == expected


def test_the_proxy_tunnels_a_public_address_and_refuses_the_rest():
    target = socket.socket()
    target.bind(("127.0.0.1", 0))
    target.listen()

    def echo():
        peer, _ = target.accept()
        peer.sendall(peer.recv(16))
        peer.close()

    threading.Thread(target=echo, daemon=True).start()

    def ask(url: str, line: str, vetted: str | None) -> tuple[socket.socket, bytes]:
        with patch.object(egress, "addresses", lambda host, port: vetted and [vetted]):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            client.sendall(line.encode() + b"\r\n\r\n")
            return client, client.recv(4096).split(b"\r\n")[0]

    try:
        port = target.getsockname()[1]
        with (
            patch.object(egress, "WEB", frozenset({port})),
            egress.proxy(egress.PublicHosts()) as url,
        ):
            client, head = ask(url, f"CONNECT public.example:{port} HTTP/1.1", "127.0.0.1")
            assert b"200" in head
            client.sendall(b"ping")
            assert client.recv(16) == b"ping"
            client.close()
            for line, vetted in (
                ("CONNECT router.local:80 HTTP/1.1", None),
                ("GET http://public.example/ HTTP/1.1", "127.0.0.1"),
            ):
                client, head = ask(url, line, vetted)
                assert b"403" in head
                client.close()
    finally:
        target.close()


def test_environment_points_every_client_at_the_proxy():
    env = egress.environment("http://127.0.0.1:9")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        assert env[name] == "http://127.0.0.1:9"
    assert env["CARGO_HTTP_PROXY"] == "http://127.0.0.1:9"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"


def taken(port: int) -> bool:
    """Returns whether something on this host takes connections on `port` of 127.0.0.1, where
    the refused-upstream cases expect nothing."""
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
        return True
    return False


@pytest.mark.parametrize(
    ("allowed", "target", "status"),
    [
        (None, "outside.example:{port}", b"403"),
        (None, "outside.example:22", b"403"),
        # Allowed through to the upstream, where nothing listens on 80 or 443 here.
        (None, "outside.example:443", b"502"),
        (None, "outside.example:80", b"502"),
        ((), "outside.example:{port}", b"403"),
        ((), "127.0.0.1:{port}", b"403"),
        (("registry.example:{port}",), "registry.example:{port}", b"200"),
        (("registry.example:{port}",), "Registry.Example.:{port}", b"200"),
        (("registry.example:{port}",), "outside.example:{port}", b"403"),
        (("registry.example:{port}",), "sub.registry.example:{port}", b"403"),
        (("registry.example:{port}",), "127.0.0.1:{port}", b"403"),
        (("registry.example:{port}",), "registry.example:22", b"403"),
        (("registry.example",), "registry.example:{port}", b"403"),
        (("registry.example",), "registry.example:22", b"403"),
        # Allowed through to the upstream, where nothing listens on 443 here.
        (("registry.example",), "registry.example:443", b"502"),
    ],
)
def test_an_allowlist_refuses_every_host_and_port_outside_it(
    allowed: tuple[str, ...] | None, target: str, status: bytes
):
    if status == b"502" and taken(int(target.rsplit(":", 1)[1])):
        pytest.skip(f"something on this host listens on {target.rsplit(':', 1)[1]}")
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen()
    port = upstream.getsockname()[1]

    def accept():
        with contextlib.suppress(OSError):
            upstream.accept()[0].close()

    threading.Thread(target=accept, daemon=True).start()
    reach = (
        egress.PublicHosts()
        if allowed is None
        else egress.hosts([a.format(port=port) for a in allowed])
    )
    try:
        with (
            patch.object(egress, "addresses", lambda host, port: ["127.0.0.1"]),
            egress.proxy(reach) as url,
        ):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            client.sendall(f"CONNECT {target.format(port=port)} HTTP/1.1\r\n\r\n".encode())
            assert status in client.recv(4096).split(b"\r\n")[0]
            client.close()
    finally:
        upstream.close()


def test_an_empty_allowlist_reaches_no_host():
    assert egress.hosts([]) == egress.NoHosts()
    assert egress.hosts(["a.example", "b.example:8443"]).destinations == {
        ("a.example", 443),
        ("b.example", 8443),
    }


def test_an_unknown_egress_fails_rather_than_opens():
    with pytest.raises(AssertionError), egress.proxy(cast(Any, object())):
        pass


@pytest.mark.parametrize(
    "target",
    [
        "registry.example\x00.outside.example:443",
        "registry.example%00:443",
        "registry.example\r\nHost: outside.example:443",
        "registry.example@outside.example:443",
        "user@registry.example:443",
        "registry.example..:443",
        ".registry.example:443",
        "registry..example:443",
        "-registry.example:443",
        "registry.example:443:443",
        "registry.example",
        "registry.example:",
        ":443",
        "registry.example:0",
        "registry.example:65536",
        "registry.example:+443",
        "registry.example:\u0664\u0664\u0663",
        "registry.exampl\u212a:443",
        "r\u0435gistry.example:443",
        "127.1:443",
        "2130706433:443",
        "0x7f000001:443",
        "0177.0.0.1:443",
        "[fe80::1%25eth0]:443",
        "[::1:443",
        "a" * 64 + ".example:443",
    ],
)
@pytest.mark.parametrize("reach", [egress.PublicHosts(), egress.hosts(["registry.example"])])
def test_a_target_that_is_not_one_host_name_and_port_is_refused_unresolved(
    target: str, reach: egress.Egress
):
    asked: list[str] = []
    with (
        patch.object(egress, "addresses", lambda host, port: asked.append(host) or ["127.0.0.1"]),
        egress.proxy(reach) as url,
    ):
        client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
        client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        head = client.recv(4096).split(b"\r\n")[0]
        client.close()
    assert b"200" not in head and asked == []


@pytest.mark.parametrize(
    "target", ["127.0.0.1:443", "[::1]:443", "[::ffff:127.0.0.1]:443", "169.254.169.254:80"]
)
def test_an_inner_address_is_refused_even_when_named_literally(target: str):
    with egress.proxy(egress.PublicHosts()) as url:
        client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
        client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        assert b"403" in client.recv(4096).split(b"\r\n")[0]
        client.close()


def test_an_allowlist_matches_whole_names_however_they_are_spelled():
    allowed = egress.hosts(["Registry.Example.", "mirror.example:8443"]).destinations
    assert allowed == {("registry.example", 443), ("mirror.example", 8443)}
    assert egress.target("REGISTRY.example.:443") == ("registry.example", 443)
    assert egress.target("[2606:4700::1111]:443") == ("2606:4700::1111", 443)
    assert egress.target("93.184.216.34:443") == ("93.184.216.34", 443)
    for outside in ("evilregistry.example", "registry.example.outside.example", "example"):
        assert egress.target(f"{outside}:443") not in allowed


def test_an_allowlist_built_empty_reaches_no_host():
    for reach in (egress.hosts([]), egress.Hosts(())):
        with (
            patch.object(egress, "addresses", lambda host, port: ["127.0.0.1"]),
            egress.proxy(reach) as url,
        ):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            client.sendall(b"CONNECT registry.example:443 HTTP/1.1\r\n\r\n")
            assert b"403" in client.recv(4096).split(b"\r\n")[0]
            client.close()


def test_every_connect_is_audited_with_its_verdict(tmp_path: Path):
    audit = tmp_path / "egress.jsonl"
    with (
        patch.object(
            egress,
            "addresses",
            lambda host, port: None if host == "inner.example" else ["127.0.0.1"],
        ),
        egress.proxy(egress.hosts(["registry.example", "inner.example"]), audit=audit) as url,
    ):
        for target in (
            "registry.example:443",
            "outside.example:443",
            "inner.example:443",
            "bad\x00:443",
        ):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            client.recv(4096)
            client.close()
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    assert all(r["kind"] == "connect" and r["at"] for r in records)
    assert [(r["target"], r["allowed"]) for r in records] == [
        ("registry.example:443", True),
        ("outside.example:443", False),
        ("inner.example:443", False),
        ("bad\x00:443", False),
    ]
    assert records[1]["reason"] == "only the allowlisted hosts are reachable"


def test_an_audit_keeps_targets_short_and_its_lines_few(tmp_path: Path):
    audit = tmp_path / "egress.jsonl"
    with patch.object(egress, "AUDIT_LINES", 3), egress.proxy(egress.NoHosts(), audit=audit) as url:
        for number in (0, 0, 1, 1, 2, 3, 4):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            client.sendall(f"CONNECT h{number}{'a' * 1000}.example:443 HTTP/1.1\r\n\r\n".encode())
            client.recv(4096)
            client.close()
    records = [json.loads(line) for line in audit.read_text().splitlines()]
    # A target asked for twice is one line, so repeating one pushes no other out.
    assert [r["target"][:2] for r in records[:3]] == ["h0", "h1", "h2"]
    assert len(records) == 4 and records[-1] == {"kind": "truncated", "after": 3}
    assert all(len(r["target"]) <= egress.AUDIT_TARGET for r in records[:3])


def connect(url: str, target: str) -> tuple[socket.socket, bytes]:
    client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
    client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
    return client, client.recv(4096).split(b"\r\n")[0]


def unresolved(host: str, port: int) -> str:
    raise AssertionError("the outer proxy checks addresses")


def test_behind_another_egress_proxy_a_connect_goes_through_it_unresolved(
    monkeypatch: pytest.MonkeyPatch,
):
    echo = socket.create_server(("127.0.0.1", 0))

    def serve():
        peer, _ = echo.accept()
        peer.sendall(peer.recv(16))
        peer.close()

    threading.Thread(target=serve, daemon=True).start()
    with connect_proxy(to=echo.getsockname()) as (outer, seen):
        monkeypatch.setenv(egress.UPSTREAM_ENV, outer)
        with (
            patch.object(egress, "addresses", unresolved),
            egress.proxy(egress.PublicHosts()) as url,
        ):
            client, head = connect(url, "Outside.Example:443")
            assert b"200" in head
            client.sendall(b"ping")
            assert client.recv(16) == b"ping"
            client.close()
            client, head = connect(url, "outside.example:22")
            assert b"403" in head
            client.close()
    echo.close()
    assert seen == ["CONNECT outside.example:443 HTTP/1.1"]


def test_a_refusal_of_the_outer_proxy_reaches_the_agent_as_a_bad_gateway(
    monkeypatch: pytest.MonkeyPatch,
):
    with connect_proxy(status=403) as (outer, seen):
        monkeypatch.setenv(egress.UPSTREAM_ENV, outer)
        with (
            patch.object(egress, "addresses", unresolved),
            egress.proxy(egress.hosts(["registry.example"])) as url,
        ):
            client, head = connect(url, "registry.example:443")
            assert b"502" in head
            client.close()
            client, head = connect(url, "[2606:4700::1111]:443")
            assert b"403" in head
            client.close()
    assert seen == ["CONNECT registry.example:443 HTTP/1.1"]


@pytest.mark.parametrize(
    "value",
    ["https://egress:3128", "http://user:secret@egress:3128", "egress:3128", "http://egress/x"],
)
def test_the_outer_proxy_must_be_named_as_plain_http(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setenv(egress.UPSTREAM_ENV, value)
    with pytest.raises(errors.ConfigError, match=egress.UPSTREAM_ENV):
        egress.upstream()
    monkeypatch.setenv(egress.UPSTREAM_ENV, "http://egress:3128")
    assert egress.upstream() == ("egress", 3128)
    monkeypatch.delenv(egress.UPSTREAM_ENV)
    assert egress.upstream() is None


def test_the_proxy_serves_on_the_address_it_is_given():
    with egress.proxy(egress.NoHosts(), bind=("127.0.0.1", 0)) as url:
        assert url.startswith("http://127.0.0.1:")
        client, head = connect(url, "outside.example:443")
        assert b"403" in head
        client.close()


def ask_proxy(url: str, line: str) -> bytes:
    client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
    try:
        client.sendall(line.encode() + b"\r\n\r\n")
        return client.recv(4096).split(b"\r\n")[0]
    finally:
        client.close()


def test_a_resolver_that_fails_is_asked_again_and_then_answered_as_a_gateway_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    asked: list[str] = []

    real = socket.getaddrinfo

    def failing(host: str, *args: Any, **kw: Any) -> Any:
        if host != "registry.example":
            return real(host, *args, **kw)
        asked.append(host)
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

    monkeypatch.setattr(egress, "LOOKUP_RETRIES", (0.01, 0.01))
    audit = tmp_path / "audit.jsonl"
    with (
        patch.object(socket, "getaddrinfo", failing),
        egress.proxy(egress.PublicHosts(), audit=audit) as url,
    ):
        assert b"504" in ask_proxy(url, "CONNECT registry.example:443 HTTP/1.1")
    assert asked == ["registry.example"] * 3
    [record] = [json.loads(line) for line in audit.read_text().splitlines()]
    assert (record["allowed"], record["reason"]) == (False, "the resolver failed")
    with pytest.raises(egress.Unresolved), patch.object(socket, "getaddrinfo", failing):
        egress.addresses("registry.example", 443)


def test_a_burst_to_one_host_resolves_it_once_and_tries_each_address():
    target = socket.socket()
    target.bind(("127.0.0.1", 0))
    target.listen()
    port = target.getsockname()[1]
    looked: list[str] = []
    tried: list[str] = []
    real = socket.create_connection

    def lookup(host: str, port: int) -> list[str]:
        looked.append(host)
        return ["192.0.2.1", "127.0.0.1"]

    def create(address: tuple[str, int], timeout: float = 30) -> socket.socket:
        if address[1] == port:
            tried.append(address[0])
        if address[0] == "192.0.2.1":
            raise ConnectionRefusedError
        return real(address, timeout=timeout)

    with (
        patch.object(egress, "WEB", frozenset({port})),
        patch.object(egress, "addresses", lookup),
        egress.proxy(egress.PublicHosts()) as url,
        patch.object(egress.socket, "create_connection", create),
    ):
        for _ in range(2):
            assert b"200" in ask_proxy(url, f"CONNECT many.example:{port} HTTP/1.1")
    target.close()
    assert looked == ["many.example"]
    assert tried == ["192.0.2.1", "127.0.0.1"] * 2
    assert egress._Server.request_queue_size >= 128


@contextlib.contextmanager
def tunnel_to(serve: Any):
    """A tunnel through the proxy to a server that runs `serve` on its one connection."""
    target = socket.create_server(("127.0.0.1", 0))

    def accept() -> None:
        peer, _ = target.accept()
        with peer, contextlib.suppress(OSError):
            serve(peer)

    threading.Thread(target=accept, daemon=True).start()
    port = target.getsockname()[1]
    try:
        with (
            patch.object(egress, "WEB", frozenset({port})),
            patch.object(egress, "addresses", lambda host, port: ["127.0.0.1"]),
            egress.proxy(egress.PublicHosts()) as url,
        ):
            client, head = connect(url, f"far.example:{port}")
            assert b"200" in head
            with client:
                yield client
    finally:
        target.close()


def test_a_tunnel_carries_the_reply_to_a_client_that_ended_its_sending():
    def count(peer: socket.socket) -> None:
        got = 0
        while data := peer.recv(65536):
            got += len(data)
        peer.sendall(b"got %d" % got)

    with tunnel_to(count) as client:
        client.sendall(b"x" * 100)
        client.shutdown(socket.SHUT_WR)
        assert client.recv(64) == b"got 100"
        assert client.recv(64) == b""


def test_a_tunnel_goes_on_while_one_end_sends_more_than_it_reads():
    size = 24 * 2**20

    def twice(peer: socket.socket) -> None:
        while data := peer.recv(65536):
            peer.sendall(data + data)
        peer.shutdown(socket.SHUT_WR)

    with tunnel_to(twice) as client:

        def send() -> None:
            with contextlib.suppress(OSError):
                client.sendall(b"x" * size)
                client.shutdown(socket.SHUT_WR)

        threading.Thread(target=send, daemon=True).start()
        got = 0
        while data := client.recv(2**20):
            got += len(data)
        assert got == 2 * size


def test_a_tunnel_holds_up_past_descriptor_1024():
    from oakagent.basis import process

    if process.more_files(2048) < 1200:
        pytest.skip("this machine allows too few open files")
    held = [os.dup(0) for _ in range(1100)]
    target = socket.create_server(("127.0.0.1", 0))

    def echo():
        peer, _ = target.accept()
        peer.sendall(peer.recv(16))
        peer.close()

    threading.Thread(target=echo, daemon=True).start()
    port = target.getsockname()[1]
    try:
        with (
            patch.object(egress, "WEB", frozenset({port})),
            patch.object(egress, "addresses", lambda host, port: ["127.0.0.1"]),
            egress.proxy(egress.PublicHosts()) as url,
        ):
            client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
            assert client.fileno() > 1024
            client.sendall(f"CONNECT far.example:{port} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in client.recv(4096)
            client.sendall(b"ping")
            assert client.recv(16) == b"ping"
            client.close()
    finally:
        target.close()
        for fd in held:
            os.close(fd)


def test_a_proxy_holds_only_so_many_tunnels_and_answers_the_rest_503(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(egress, "TUNNELS", 1)
    target = socket.create_server(("127.0.0.1", 0))
    port = target.getsockname()[1]
    with (
        patch.object(egress, "WEB", frozenset({port})),
        patch.object(egress, "addresses", lambda host, port: ["127.0.0.1"]),
        egress.proxy(egress.PublicHosts()) as url,
    ):
        first = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
        first.sendall(f"CONNECT one.example:{port} HTTP/1.1\r\n\r\n".encode())
        assert b"200" in first.recv(4096)
        assert b"503" in ask_proxy(url, f"CONNECT two.example:{port} HTTP/1.1")
        first.close()
    target.close()


def test_a_burst_to_one_host_waits_for_one_lookup_and_old_ones_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
):
    asked: list[str] = []
    now = [0.0]

    def slow(host: str, port: int) -> list[str]:
        asked.append(host)
        time.sleep(0.2)
        return ["192.0.2.1"]

    monkeypatch.setattr(egress, "addresses", slow)
    monkeypatch.setattr(egress.time, "monotonic", lambda: now[0])

    class Tunnel(egress._Tunnel):
        lock = threading.Lock()
        looked: ClassVar[dict] = {}
        gates: ClassVar[dict] = {}

    burst = [threading.Thread(target=Tunnel.lookup, args=("a.example", 443)) for _ in range(5)]
    for thread in burst:
        thread.start()
    for thread in burst:
        thread.join()
    assert asked == ["a.example"]
    now[0] = egress.LOOKUP_SECONDS + 1
    Tunnel.lookup("b.example", 443)
    assert set(Tunnel.looked) == {("b.example", 443)}
    assert set(Tunnel.gates) == {("b.example", 443)}


def test_a_standalone_proxy_listens_on_loopback_unless_told_otherwise():
    assert egress.standalone([]) == ("127.0.0.1", 3128)
    assert egress.standalone(["0.0.0.0:8080"]) == ("0.0.0.0", 8080)


def test_a_proxy_closes_connections_past_its_cap(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(egress.QuietServer, "connections", 2)
    server = egress.QuietServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = server.server_address[:2]
    try:
        held = [socket.create_connection(address, timeout=5) for _ in range(2)]
        time.sleep(0.2)
        with socket.create_connection(address, timeout=5) as refused:
            assert refused.recv(1) == b""
        held.pop().close()
        time.sleep(0.2)
        with (
            socket.create_connection(address, timeout=0.5) as admitted,
            pytest.raises(TimeoutError),
        ):
            admitted.recv(1)
        for connection in held:
            connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_a_client_that_sends_no_request_is_dropped(monkeypatch: pytest.MonkeyPatch):
    with egress.proxy(egress.NoHosts()) as url:
        monkeypatch.setattr(egress._Tunnel, "timeout", 0.2)
        client = socket.create_connection(("127.0.0.1", int(url.rsplit(":", 1)[1])), timeout=5)
        client.sendall(b"CONNECT a.example:443 HTTP/1.1\r\n")
        assert client.recv(4096) == b""
        client.close()


def test_this_machines_own_address_is_refused(monkeypatch: pytest.MonkeyPatch):
    assert egress._own(ipaddress.ip_address("127.0.0.1"))
    assert not egress._own(ipaddress.ip_address("192.0.2.1"))
    mine = ipaddress.ip_address("93.184.216.34")
    monkeypatch.setattr(egress, "_own", lambda address: address == mine)
    with patch.object(socket, "getaddrinfo", answers("93.184.216.35")):
        assert egress.addresses("example.com", 443) == ["93.184.216.35"]
    with patch.object(socket, "getaddrinfo", answers("93.184.216.35", str(mine))):
        assert egress.addresses("example.com", 443) is None
