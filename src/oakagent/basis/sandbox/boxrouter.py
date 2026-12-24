"""One host port for every Capsem guest's way back to its own session's loopback services.

Capsem lets a guest reach the host's loopback only on a few fixed ports, the same for every VM
of every user. Sessions that run at once, from more than one user, therefore cannot each own a
port. This router owns one, `PORT`, and gives each session its own services behind it.

A session's host process registers over the control socket: it sends one JSON line,
`{"token": T, "services": {"name": port, ...}, "preface": {"name": S, ...}}`, and keeps the
connection open for as long as the session lives; closing it ends the registration. Only the uids
in `allowed` may register, and a token already registered is refused. The router sends a
service's preface, `S` and a newline, on each connection it opens to that service, before any byte
of the guest's. The preface reaches the router only over the control socket, so a service that
requires it takes only connections the router opened.

Capsem passes a guest's loopback traffic only as HTTP, and after a WebSocket upgrade as raw bytes
both ways (it refuses CONNECT and passes no other upgrade's data). So a guest connection opens with
a WebSocket handshake, `GET /box` with `Upgrade: websocket`, `X-Box-Token` and `X-Box-Service`
(`handshake` writes one), and after the router's `101` it is a plain TCP stream joined to the
loopback port the session registered for that service: no WebSocket frames. It is accepted only when
it comes from a Capsem process (`capsem_executables`) of the uid that registered the token: the
Capsem processes that hold the connection's socket must all have that uid. Other processes are not
searched, since listing the sockets of one that holds hundreds of thousands of them takes minutes,
so a program that shares the socket with Capsem goes unseen. A process of that uid can run Capsem's
executable itself, so the uid is what the check holds to. The router looks that up as soon as it
accepts, so a connection from any other program is closed before it is read, as is one whose lookup
outlasts `PEER_TIMEOUT`. Every VM of one user's Capsem connects through the same processes, so the
router cannot tell them apart: a VM that learns another session's token, which is on command lines
other users can read, reaches that session's services. A service that must know which VM it serves
checks that itself (`capsem` does, at `/hello`).

A connection from a process that is not Capsem, or past the cap of its uid, is closed unread;
any other refused one gets a `403` and is closed. At most `MAX_GUESTS` connections of one uid and
`PER_TOKEN` of one session are served at once, and each sends its whole head within
`HELLO_TIMEOUT` seconds. The router learns the token only from the head, so every VM of one
user shares the cap of its uid: a command in one session's VM that holds those places keeps the
user's other sessions from reaching their services.

A spliced connection ends when either side ends its stream: a guest that half-closes a proxy
connection gets no reply.

Run as `python -m oakagent.basis.sandbox.boxrouter --control PATH --allow UID ...`. Reading
other users' process tables needs CAP_SYS_PTRACE and CAP_DAC_READ_SEARCH when it does not run
as root.
"""

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import selectors
import socket
import struct
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

# Capsem lets a VM reach the host's loopback on a few fixed ports only; 80 is one of them.
PORT = 80
# The folder a system package puts Capsem's programs in.
CAPSEM_FOLDER = Path("/usr/bin")
MAX_LINE = 4096
MAX_HEAD = 8192
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_SERVICES = 32
HELLO_TIMEOUT = 10
# How long the search for the process behind a guest connection may take. The guest gives up
# after 30 seconds; a search past that only holds a thread.
PEER_TIMEOUT = 20
MAX_GUESTS = 256
PER_TOKEN = 128
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
SERVICE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


def _log(**event) -> None:
    print(json.dumps(event, sort_keys=True), flush=True)


def _until(sock: socket.socket, end: bytes, most: int, within: float | None) -> bytes:
    """Reads up to and including `end`, at most `most` bytes, without reading past it. With
    `within`, the whole read keeps to that many seconds, so a peer sending a byte at a time
    cannot hold the connection."""
    deadline = None if within is None else time.monotonic() + within
    data = b""
    while not data.endswith(end):
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("too slow")
            sock.settimeout(left)
        chunk = sock.recv(1)
        if not chunk or len(data) >= most:
            raise ValueError(f"nothing ended by {end!r}")
        data += chunk
    return data


def _line(sock: socket.socket, within: float | None = None) -> bytes:
    """Reads one line of at most MAX_LINE bytes, without reading past it."""
    return _until(sock, b"\n", MAX_LINE, within)[:-1]


def _head(sock: socket.socket, within: float | None = None) -> bytes:
    """Reads an HTTP request head, up to its blank line, without reading past it."""
    return _until(sock, b"\r\n\r\n", MAX_HEAD, within)


def parse_handshake(head: bytes) -> tuple[str, str, str]:
    """Returns the token, service and WebSocket key of a guest's opening request."""
    lines = head.decode("latin-1").split("\r\n")
    method, _, rest = lines[0].partition(" ")
    if method != "GET" or not rest.startswith("/box "):
        raise ValueError("not GET /box")
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, sep, value = line.partition(":")
        if not sep:
            raise ValueError("bad header")
        fields[name.strip().lower()] = value.strip()
    if fields.get("upgrade", "").lower() != "websocket":
        raise ValueError("not a WebSocket upgrade")
    token, service = fields.get("x-box-token", ""), fields.get("x-box-service", "")
    key = fields.get("sec-websocket-key", "")
    if not TOKEN.fullmatch(token) or not SERVICE.fullmatch(service) or not key:
        raise ValueError("bad token, service or key")
    return token, service, key


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def _address(ip: str, port: int) -> str:
    """`ip` and `port` as /proc/net/tcp writes an IPv4 address: little-endian hex."""
    packed = socket.inet_aton(ip)
    return f"{int.from_bytes(packed, 'little'):08X}:{port:04X}"


def inode_of(rows: list[str], local: tuple[str, int], remote: tuple[str, int]) -> str:
    """The inode of the open socket in `rows`, lines of /proc/net/tcp, from `local` to
    `remote`, or "". Both addresses must match, so a socket bound to another loopback address
    with the same port is not taken for it."""
    want = (_address(*local), _address(*remote))
    for row in rows:
        cols = row.split()
        if len(cols) > 9 and (cols[1], cols[2]) == want and cols[9] != "0":
            return cols[9]
    return ""


def capsem_executables(folders: Iterable[Path]) -> tuple[str, ...]:
    """The programs in `folders` that hold the socket of each connection a guest makes: Capsem's
    proxy and its service."""
    return tuple(str(f / name) for f in folders for name in ("capsem-service", "capsem-proxy"))


def executable(link: str) -> str:
    """The path of a process's executable as /proc/<pid>/exe names it, without the
    " (deleted)" the kernel adds once a package upgrade replaced the file."""
    return link.removesuffix(" (deleted)")


def uid_of(proc: Path) -> int:
    """The effective uid of the process `proc`, a /proc/<pid> folder. The owner of the folder
    is root for a process that is not dumpable, so the uid comes from its status."""
    with open(proc / "status") as f:
        for line in f:
            if line.startswith("Uid:"):
                return int(line.split()[2])
    raise OSError(f"no Uid in {proc}/status")


def peer(
    client: tuple[str, int], server: tuple[str, int], executables: tuple[str, ...], deadline: float
) -> tuple[frozenset[str], int] | None:
    """The executables and the uid of the processes running one of `executables` that hold
    the client end of the IPv4 connection from `client` to `server`, or None when none is
    found, their uids differ, or the search is still going at `deadline`, a `time.monotonic`
    time. Other processes are not searched: listing the sockets of one that holds hundreds of
    thousands of them takes minutes. A process whose folder in /proc this one cannot read is
    not counted, so the router's service gives it the capabilities to read every one."""
    try:
        rows = Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return None
    inode = inode_of(rows, client, server)
    if not inode:
        return None
    want = f"socket:[{inode}]"
    holders = set()
    for proc in Path("/proc").iterdir():
        if time.monotonic() >= deadline:
            return None
        if not proc.name.isdigit():
            continue
        try:
            exe = executable(os.readlink(proc / "exe"))
            if exe not in executables:
                continue
            for fd in (proc / "fd").iterdir():
                # Another thread of the process may close a descriptor once it is listed.
                with contextlib.suppress(OSError):
                    if os.readlink(fd) != want:
                        continue
                    holder = (exe, uid_of(proc))
                    # The pid may have gone to another process between the reads.
                    if executable(os.readlink(proc / "exe")) == exe and os.readlink(fd) == want:
                        holders.add(holder)
                    break
        except OSError:
            continue
    uids = {uid for _, uid in holders}
    if len(uids) != 1:
        return None
    return frozenset(exe for exe, _ in holders), uids.pop()


class Registry:
    """The live registrations: token -> (uid, {service: port}, {service: preface})."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[int, dict[str, int], dict[str, str]]] = {}

    def add(
        self,
        token: str,
        uid: int,
        services: Mapping[str, int],
        preface: Mapping[str, str] | None = None,
    ) -> bool:
        with self._lock:
            if token in self._sessions:
                return False
            self._sessions[token] = (uid, dict(services), dict(preface or {}))
            return True

    def remove(self, token: str) -> None:
        with self._lock:
            self._sessions.pop(token, None)

    def find(self, token: str, service: str) -> tuple[int, int, str] | None:
        """The (uid, port, preface) of `service` for `token`, comparing tokens in constant
        time. The preface is "" for a service registered without one."""
        with self._lock:
            items = list(self._sessions.items())
        found = None
        for known, (uid, services, preface) in items:
            if secrets.compare_digest(known, token) and service in services:
                found = (uid, services[service], preface.get(service, ""))
        return found

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


def parse_registration(raw: bytes, own: int = PORT) -> tuple[str, dict[str, int], dict[str, str]]:
    """Checks one registration line and returns its token, services and prefaces."""
    msg = json.loads(raw)
    if not isinstance(msg, dict):
        raise ValueError("send a JSON object")
    token, services = msg.get("token"), msg.get("services")
    preface = msg.get("preface", {})
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("token must be 32-128 URL-safe characters")
    if not isinstance(services, dict) or not 0 < len(services) <= MAX_SERVICES:
        raise ValueError(f"services must map 1-{MAX_SERVICES} names to ports")
    for name, port in services.items():
        if (
            not SERVICE.fullmatch(name)
            or not isinstance(port, int)
            or isinstance(port, bool)
            or not 0 < port < 65536
            or port == own
        ):
            raise ValueError(f"bad service {name!r}")
    if not isinstance(preface, dict) or not all(
        name in services and isinstance(value, str) and TOKEN.fullmatch(value)
        for name, value in preface.items()
    ):
        raise ValueError("each preface names a service and is 32-128 URL-safe characters")
    return token, services, preface


def _splice(a: socket.socket, b: socket.socket) -> None:
    """Copies both ways until either side ends its stream, an hour passes with no data, or a
    side takes no data for an hour, then closes both: a half-closed stream is not kept
    open."""
    pair = {a: b, b: a}
    for sock in pair:
        sock.settimeout(3600)
    with selectors.DefaultSelector() as selector:
        try:
            for sock in pair:
                selector.register(sock, selectors.EVENT_READ)
            while True:
                ready = selector.select(3600)
                if not ready:
                    return
                for key, _ in ready:
                    sock = key.fileobj
                    assert isinstance(sock, socket.socket)
                    data = sock.recv(65536)
                    if not data:
                        return
                    pair[sock].sendall(data)
        except OSError:
            return
        finally:
            for sock in (a, b):
                with contextlib.suppress(OSError):
                    sock.close()


class Router:
    """The guest port and the control socket, served on threads."""

    def __init__(
        self,
        control: Path,
        allowed: set[int],
        port: int = PORT,
        executables: tuple[str, ...] = capsem_executables([CAPSEM_FOLDER]),
        host: str = "127.0.0.1",
        max_guests: int = MAX_GUESTS,
        head_timeout: float = HELLO_TIMEOUT,
        per_token: int = PER_TOKEN,
    ):
        self.control, self.allowed, self.port = control, allowed, port
        self.executables, self.host = executables, host
        self.head_timeout = head_timeout
        self.max_guests, self.per_token = max_guests, per_token
        self.registry = Registry()
        self._counts: dict[object, int] = {}
        self._counting = threading.Lock()
        self._stop = threading.Event()

    def _take(self, key: object, most: int) -> bool:
        """Takes one of `most` places counted under `key`; False when none is left."""
        with self._counting:
            if self._counts.get(key, 0) >= most:
                return False
            self._counts[key] = self._counts.get(key, 0) + 1
            return True

    def _give(self, key: object) -> None:
        with self._counting:
            self._counts[key] -= 1
            if not self._counts[key]:
                del self._counts[key]

    # Control socket ---------------------------------------------------------------------------

    def _control_client(self, conn: socket.socket) -> None:
        token = None
        try:
            creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            _, uid, _ = struct.unpack("3i", creds)
            if uid not in self.allowed:
                _log(event="register-refused", uid=uid, reason="uid not allowed")
                return
            token, services, preface = parse_registration(_line(conn, HELLO_TIMEOUT), self.port)
            if not self.registry.add(token, uid, services, preface):
                token = None
                conn.sendall(b'{"error":"token already registered"}\n')
                return
            conn.sendall(b'{"ok":true}\n')
            _log(event="register", uid=uid, services=sorted(services), sessions=len(self.registry))
            conn.settimeout(None)
            while conn.recv(4096):
                pass
        except (OSError, ValueError) as e:
            with contextlib.suppress(OSError):
                conn.sendall(json.dumps({"error": str(e)[:200]}).encode() + b"\n")
        finally:
            if token:
                self.registry.remove(token)
                _log(event="unregister", sessions=len(self.registry))
            with contextlib.suppress(OSError):
                conn.close()

    # Guest port -------------------------------------------------------------------------------

    def _guest_client(self, conn: socket.socket, address) -> None:
        try:
            who = peer(
                address[:2],
                conn.getsockname()[:2],
                self.executables,
                time.monotonic() + PEER_TIMEOUT,
            )
        except OSError:
            who = None
        if who is None:
            _log(event="guest-refused", reason="not a Capsem process")
            with contextlib.suppress(OSError):
                conn.close()
            return
        if not self._take(("uid", who[1]), self.max_guests):
            _log(event="guest-refused", reason=f"uid {who[1]} holds {self.max_guests} connections")
            with contextlib.suppress(OSError):
                conn.close()
            return
        try:
            self._guest(conn, who[1])
        finally:
            self._give(("uid", who[1]))

    def _guest(self, conn: socket.socket, uid: int) -> None:
        reason = "bad handshake"
        upstream = None
        counted = None
        try:
            token, service, key = parse_handshake(_head(conn, self.head_timeout))
            found = self.registry.find(token, service)
            if found is None:
                reason = "unknown token or service"
                raise ValueError(reason)
            owner, target, preface = found
            if owner != uid:
                reason = f"not a Capsem process of uid {owner}: uid {uid}"
                raise ValueError(reason)
            if not self._take(("token", token), self.per_token):
                reason = f"the session holds {self.per_token} connections"
                raise ValueError(reason)
            counted = ("token", token)
            upstream = socket.create_connection(("127.0.0.1", target), timeout=10)
            # The session may have ended, and freed the port, since the lookup.
            if self.registry.find(token, service) != found:
                reason = "the session ended"
                raise ValueError(reason)
            if preface:
                upstream.sendall(preface.encode() + b"\n")
            upstream.settimeout(None)
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: "
                + accept_key(key).encode()
                + b"\r\n\r\n"
            )
            conn.settimeout(None)
        except (OSError, ValueError, UnicodeDecodeError):
            _log(event="guest-refused", reason=reason[:200])
            if upstream is not None:
                with contextlib.suppress(OSError):
                    upstream.close()
            with contextlib.suppress(OSError):
                conn.sendall(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            with contextlib.suppress(OSError):
                conn.close()
            if counted is not None:
                self._give(counted)
            return
        try:
            _splice(conn, upstream)
        finally:
            self._give(counted)

    # Serving ----------------------------------------------------------------------------------

    def _accept(self, server: socket.socket, handle) -> None:
        while not self._stop.is_set():
            try:
                conn, address = server.accept()
            except OSError:
                if self._stop.is_set():
                    return
                # Out of file descriptors, say: wait instead of spinning.
                time.sleep(0.05)
                continue
            try:
                threading.Thread(target=handle, args=(conn, address), daemon=True).start()
            except RuntimeError:
                with contextlib.suppress(OSError):
                    conn.close()

    @contextlib.contextmanager
    def serving(self) -> Iterator["Router"]:
        """Listens on the control socket and the guest port while the context is open."""
        ctl = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # The socket is made in a folder of the router's own and moved into place, so the chmod
        # cannot follow a link another user put at the path.
        private = Path(tempfile.mkdtemp(dir=self.control.parent, prefix=".boxrouter-"))
        try:
            ctl.bind(str(private / "ctl.sock"))
            # Who may register is decided per connection by SO_PEERCRED, not by file mode.
            os.chmod(private / "ctl.sock", 0o666)
            os.replace(private / "ctl.sock", self.control)
        finally:
            with contextlib.suppress(OSError):
                os.rmdir(private)
        ctl.listen(64)
        guest = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        guest.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        guest.bind((self.host, self.port))
        self.port = guest.getsockname()[1]
        guest.listen(256)
        threads = [
            threading.Thread(
                target=self._accept, args=(ctl, lambda c, a: self._control_client(c)), daemon=True
            ),
            threading.Thread(target=self._accept, args=(guest, self._guest_client), daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            yield self
        finally:
            self._stop.set()
            for s in (ctl, guest):
                with contextlib.suppress(OSError):
                    s.close()
            with contextlib.suppress(FileNotFoundError):
                self.control.unlink()


@contextlib.contextmanager
def registered(
    control: Path, services: Mapping[str, int], preface: Mapping[str, str] | None = None
) -> Iterator[str]:
    """Registers `services` under a fresh token for as long as the context is open and yields
    the token a guest sends in its `X-Box-Token` header. The router sends `preface[name]` first
    on each connection it opens to service `name`. On exit it waits, up to `HELLO_TIMEOUT`
    seconds, for the router to close the socket, which it does once it has removed the token,
    so no new connection is routed to the services after the context ends."""
    token = secrets.token_urlsafe(32)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(HELLO_TIMEOUT)
        conn.connect(str(control))
        message = {"token": token, "services": dict(services), "preface": dict(preface or {})}
        conn.sendall(json.dumps(message).encode() + b"\n")
        answer = json.loads(_line(conn) or b"{}")
        if not answer.get("ok"):
            raise RuntimeError(f"box router refused the session: {answer.get('error')}")
        conn.settimeout(None)
        yield token
    finally:
        with contextlib.suppress(OSError):
            conn.settimeout(HELLO_TIMEOUT)
            conn.shutdown(socket.SHUT_WR)
            while conn.recv(4096):
                pass
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="boxrouter")
    ap.add_argument("--control", type=Path, required=True)
    ap.add_argument(
        "--allow",
        type=int,
        action="append",
        required=True,
        help="a uid that may register sessions (repeat)",
    )
    ap.add_argument(
        "--capsem",
        type=Path,
        action="append",
        help=f"a folder of Capsem's programs, {CAPSEM_FOLDER} by default (repeat)",
    )
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args(argv)
    executables = capsem_executables(args.capsem or [CAPSEM_FOLDER])
    router = Router(args.control, set(args.allow), args.port, executables)
    with router.serving():
        _log(
            event="listening",
            port=router.port,
            control=str(args.control),
            allowed=sorted(args.allow),
        )
        threading.Event().wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
