import base64
import json
import os
import secrets
import select
import shutil
import socket
import subprocess
import threading
import time

import pytest

from oakagent.basis.sandbox import boxrouter

# The router tells who holds a connection through /proc, which only Linux has.
SELF = os.readlink("/proc/self/exe")


@pytest.fixture
def echo():
    """A loopback server that sends back what it receives, standing in for a session's proxy."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                while data := conn.recv(4096):
                    conn.sendall(data)

    threading.Thread(target=serve, daemon=True).start()
    yield server.getsockname()[1]
    server.close()


def _router(tmp_path, *, allowed=None, executables=(SELF,), **kw):
    return boxrouter.Router(
        tmp_path / "ctl.sock",
        {os.getuid()} if allowed is None else allowed,
        port=0,
        executables=executables,
        **kw,
    )


def handshake(token: str, service: str, port: int) -> bytes:
    """The request a guest end sends to open a stream to `service` of its session."""
    key = base64.b64encode(secrets.token_bytes(16)).decode()
    return (
        f"GET /box HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: Upgrade\r\n"
        f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n"
        f"X-Box-Token: {token}\r\nX-Box-Service: {service}\r\n\r\n"
    ).encode()


def read_upgrade(sock: socket.socket) -> None:
    """Reads the router's answer to `handshake`; raises unless it is the 101."""
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("the box router closed the stream")
        head += chunk
    if not head.startswith(b"HTTP/1.1 101"):
        raise ConnectionRefusedError(head.split(b"\r\n", 1)[0].decode("latin-1")[:100])


def _guest(router, token: str, service: str) -> socket.socket:
    conn = socket.create_connection(("127.0.0.1", router.port), timeout=5)
    conn.sendall(handshake(token, service, router.port))
    return conn


def _opened(conn: socket.socket) -> bool:
    try:
        read_upgrade(conn)
        return True
    except (OSError, ValueError):
        return False


def _closed(conn: socket.socket) -> bool:
    return not _opened(conn)


def test_a_registered_session_reaches_its_service(tmp_path, echo):
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        conn = _guest(router, token, "egress")
        assert _opened(conn)
        conn.sendall(b"hello")
        assert conn.recv(5) == b"hello"
        conn.close()


def test_an_unknown_token_or_service_is_closed(tmp_path, echo):
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        assert _closed(_guest(router, "x" * 43, "egress"))
        assert _closed(_guest(router, token, "model"))
        raw = socket.create_connection(("127.0.0.1", router.port), timeout=5)
        raw.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert _closed(raw)


def test_the_registration_ends_with_its_connection(tmp_path, echo):
    with _router(tmp_path).serving() as router:
        with boxrouter.registered(router.control, {"egress": echo}) as token:
            assert len(router.registry) == 1
        for _ in range(100):
            if not len(router.registry):
                break
            threading.Event().wait(0.02)
        assert len(router.registry) == 0
        assert _closed(_guest(router, token, "egress"))


def test_a_connection_from_another_program_is_refused(tmp_path, echo):
    # As if the token had leaked: a process that is not Capsem's cannot use it.
    with (
        _router(tmp_path, executables=("/usr/bin/capsem-service",)).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        assert _closed(_guest(router, token, "egress"))


def test_a_uid_that_is_not_allowed_cannot_register(tmp_path, echo):
    with _router(tmp_path, allowed={os.getuid() + 1}).serving() as router:
        with (
            pytest.raises((RuntimeError, OSError, ValueError)),
            boxrouter.registered(router.control, {"egress": echo}),
        ):
            pass
        assert len(router.registry) == 0


def test_a_token_cannot_be_registered_twice(tmp_path, echo):
    with _router(tmp_path).serving() as router:
        token = "t" * 43
        first = socket.socket(socket.AF_UNIX)
        first.connect(str(router.control))
        first.sendall(json.dumps({"token": token, "services": {"egress": echo}}).encode() + b"\n")
        assert b'"ok"' in first.recv(100)
        second = socket.socket(socket.AF_UNIX)
        second.connect(str(router.control))
        second.sendall(json.dumps({"token": token, "services": {"x": echo}}).encode() + b"\n")
        assert b"already" in second.recv(100)
        first.close()
        second.close()


@pytest.mark.parametrize(
    "message",
    [
        {"token": "short", "services": {"egress": 80}},
        {"token": "t" * 43, "services": {}},
        {"token": "t" * 43, "services": {"Bad Name": 80}},
        {"token": "t" * 43, "services": {"egress": 0}},
        {"token": "t" * 43, "services": {"egress": True}},
        {"token": "t" * 43, "services": {"egress": boxrouter.PORT}},
        {"token": "t" * 43, "services": {"egress": 8080}, "preface": {"model": "s" * 43}},
        {"token": "t" * 43, "services": {"egress": 8080}, "preface": {"egress": "short"}},
        ["not", "an", "object"],
    ],
)
def test_bad_registrations_are_refused(message):
    with pytest.raises(ValueError):
        boxrouter.parse_registration(json.dumps(message).encode())


def test_the_upgrade_answer_is_a_websocket_accept():
    # RFC 6455's own example.
    assert boxrouter.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize(
    "head",
    [
        b"POST /box HTTP/1.1\r\nUpgrade: websocket\r\n\r\n",
        b"GET /box HTTP/1.1\r\nX-Box-Token: " + b"t" * 43 + b"\r\nX-Box-Service: a\r\n\r\n",
        b"GET /other HTTP/1.1\r\nUpgrade: websocket\r\n\r\n",
    ],
)
def test_bad_handshakes_are_refused(head):
    with pytest.raises(ValueError):
        boxrouter.parse_handshake(head)


def test_a_service_with_a_preface_reads_it_before_the_guest_s_bytes(tmp_path, echo):
    # The session's own service learns from the preface that the connection came through the
    # router: a local user who connects to its port directly cannot send it.
    secret = "s" * 43
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"control": echo}, {"control": secret}) as token,
    ):
        conn = _guest(router, token, "control")
        assert _opened(conn)
        conn.sendall(b"x")
        got = b""
        while len(got) < len(secret) + 2:
            got += conn.recv(100)
        assert got == secret.encode() + b"\nx"
        conn.close()


def _row(local: str, remote: str, inode: str) -> str:
    return f"0: {local} {remote} 01 0:0 0:0 0 0 0 {inode} 1 0"


def test_the_socket_is_found_by_both_addresses_and_ports():
    # 127.0.0.1:5000 -> 127.0.0.1:80 and 127.0.0.2:5000 -> 127.0.0.1:80: only the first is the
    # guest's connection, and a closed socket (inode 0) never matches.
    rows = [
        _row("0200007F:1388", "0100007F:0050", "111"),
        _row("0100007F:1388", "0100007F:0050", "0"),
        _row("0100007F:1388", "0100007F:0050", "222"),
    ]
    assert boxrouter.inode_of(rows, ("127.0.0.1", 5000), ("127.0.0.1", 80)) == "222"
    assert boxrouter.inode_of(rows, ("127.0.0.3", 5000), ("127.0.0.1", 80)) == ""


def test_guest_connections_past_the_limit_are_closed(tmp_path):
    with _router(tmp_path, max_guests=1).serving() as router:
        held = socket.create_connection(("127.0.0.1", router.port), timeout=5)
        time.sleep(0.2)
        late = socket.create_connection(("127.0.0.1", router.port), timeout=5)
        assert late.recv(100) == b""
        held.close()
        late.close()


def test_a_head_sent_a_byte_at_a_time_is_cut_at_the_deadline(tmp_path):
    # Each byte comes well within the wait for one read; the head as a whole does not.
    with _router(tmp_path, head_timeout=0.3).serving() as router:
        conn = socket.create_connection(("127.0.0.1", router.port), timeout=5)
        began, closed = time.monotonic(), False
        for byte in b"GET /box HTTP/1.1\r\nX-Box-Token: " + b"t" * 43:
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                closed = True
                break
            time.sleep(0.05)
            if select.select([conn], [], [], 0)[0]:
                closed = True
                break
        assert closed and time.monotonic() - began < 2
        conn.close()


def test_a_connection_from_another_program_is_closed_before_it_sends_anything(tmp_path):
    # The router looks up who connected as soon as it accepts, so a process that is not a
    # Capsem service holds no place while it sends a head slowly or not at all.
    with _router(tmp_path, executables=("/usr/bin/capsem-service",)).serving() as router:
        conn = socket.create_connection(("127.0.0.1", router.port), timeout=2)
        assert select.select([conn], [], [], 1)[0]
        conn.close()


def test_refused_connections_free_their_place(tmp_path, echo):
    with (
        _router(tmp_path, max_guests=2).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        for _ in range(5):
            assert _closed(_guest(router, "x" * 43, "egress"))
        conn = _guest(router, token, "egress")
        assert _opened(conn)
        conn.close()


def test_one_session_cannot_take_every_place(tmp_path, echo):
    with (
        _router(tmp_path, per_token=2).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as greedy,
        boxrouter.registered(router.control, {"egress": echo}) as other,
    ):
        held = [_guest(router, greedy, "egress") for _ in range(2)]
        assert all(_opened(conn) for conn in held)
        assert _closed(_guest(router, greedy, "egress"))
        conn = _guest(router, other, "egress")
        assert _opened(conn)
        for c in (*held, conn):
            c.close()


def test_an_upgraded_capsem_still_counts_as_capsem():
    assert boxrouter.executable(SELF + " (deleted)") == SELF


def test_a_token_opens_nothing_for_a_capsem_of_another_uid(tmp_path, echo):
    # Another user's Capsem can read the token on a command line; its uid is not the one that
    # registered the token.
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        mine, theirs = socket.socketpair()
        mine.settimeout(5)
        mine.sendall(handshake(token, "egress", router.port))
        router._guest(theirs, os.getuid() + 1)
        assert _closed(mine)


def test_only_capsem_programs_are_searched_for_the_connection(tmp_path, echo):
    # Listing every process's sockets takes minutes once a process holds hundreds of thousands
    # of them; only the accepted executables are searched, so another holder goes unseen.
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        conn = socket.socket()
        conn.settimeout(5)
        holder = subprocess.Popen(["sleep", "30"], pass_fds=[conn.fileno()])
        try:
            conn.connect(("127.0.0.1", router.port))
            conn.sendall(handshake(token, "egress", router.port))
            assert _opened(conn)
        finally:
            holder.kill()
            holder.wait()
            conn.close()


def test_a_search_past_its_deadline_finds_no_holder():
    server = socket.create_server(("127.0.0.1", 0))
    with server, socket.create_connection(server.getsockname()) as conn:
        ends = conn.getsockname()[:2], server.getsockname()[:2]
        assert boxrouter.peer(*ends, (SELF,), time.monotonic() + 30) == (
            frozenset({SELF}),
            os.geteuid(),
        )
        assert boxrouter.peer(*ends, (SELF,), time.monotonic() - 1) is None


def test_a_descriptor_closed_during_the_search_does_not_hide_its_process(monkeypatch):
    # Another thread of the process that holds the socket can close a descriptor between the
    # listing of its descriptors and the read of one.
    server = socket.create_server(("127.0.0.1", 0))
    readlink, gone = os.readlink, []

    def closing(path):
        target = readlink(path)
        if "/fd/" in str(path) and not target.startswith("socket:") and not gone:
            gone.append(path)
            raise FileNotFoundError(path)
        return target

    monkeypatch.setattr(boxrouter.os, "readlink", closing)
    with server, socket.create_connection(server.getsockname()) as conn:
        ends = conn.getsockname()[:2], server.getsockname()[:2]
        assert boxrouter.peer(*ends, (SELF,), time.monotonic() + 30) is not None
        assert gone


def test_a_connection_two_capsem_programs_hold_is_accepted(tmp_path, echo):
    # Capsem's proxy and its service both hold each connection a guest makes.
    sleep = os.path.realpath(shutil.which("sleep") or "/bin/sleep")
    with (
        _router(tmp_path, executables=(SELF, sleep)).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        conn = socket.socket()
        conn.settimeout(5)
        holder = subprocess.Popen(["sleep", "30"], pass_fds=[conn.fileno()])
        try:
            conn.connect(("127.0.0.1", router.port))
            conn.sendall(handshake(token, "egress", router.port))
            assert _opened(conn)
        finally:
            holder.kill()
            holder.wait()
            conn.close()


def test_capsem_s_proxy_counts_as_capsem():
    assert "/usr/bin/capsem-proxy" in boxrouter.capsem_executables([boxrouter.CAPSEM_FOLDER])


def test_a_registration_of_every_service_it_allows_fits_a_line(tmp_path, echo):
    services = {"control": echo, **{f"p{port}": port for port in range(40000, 40031)}}
    assert len(services) == boxrouter.MAX_SERVICES
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, services, {"control": "p" * 43}),
    ):
        pass


def test_the_uid_of_a_process_is_its_effective_uid(tmp_path):
    # The owner of /proc/<pid> is root for a process that is not dumpable.
    (tmp_path / "status").write_text("Name:\tx\nUid:\t1000\t1001\t1001\t1001\n")
    assert boxrouter.uid_of(tmp_path) == 1001


def test_a_registration_is_gone_once_its_context_ends(tmp_path, echo):
    # The session frees the control port right after; the router must not route to it.
    with _router(tmp_path).serving() as router:
        with boxrouter.registered(router.control, {"egress": echo}) as token:
            assert router.registry.find(token, "egress") is not None
        assert router.registry.find(token, "egress") is None


def test_a_session_that_ends_while_its_connection_opens_gets_nothing(tmp_path, echo):
    # The registration can end between the lookup and the connection to the service.
    with (
        _router(tmp_path).serving() as router,
        boxrouter.registered(router.control, {"egress": echo}) as token,
    ):
        found = router.registry.find
        calls = []

        def ends(*args):
            calls.append(args)
            return found(*args) if len(calls) == 1 else None

        router.registry.find = ends
        assert _closed(_guest(router, token, "egress"))
        assert len(calls) == 2
