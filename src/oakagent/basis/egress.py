"""A loopback proxy for CONNECT tunnels, which the sandbox leaves as an agent's only way out.

It reaches public addresses on ports 80 and 443 and nothing else, or only the hosts and ports of
an allowlist. It vets only the CONNECT target: the bytes an agent sends through an admitted tunnel
leave unread, so a host it reaches can receive anything the agent read."""

import contextlib
import dataclasses
import ipaddress
import re
import selectors
import socket
import sys
import threading
import time
from collections.abc import Collection, Iterator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, assert_never, cast
from urllib.parse import urlsplit

from oakagent.basis import clock, disk, envfile, errors

LOOPBACK = "localhost,127.0.0.1,::1"
# An audit keeps the first `AUDIT_TARGET` characters of each target, and its first `AUDIT_LINES`
# lines. A target asked for again adds no line, so repeating one cannot push another out.
AUDIT_TARGET = 256
AUDIT_LINES = 2000
# A session that reaches every public host reaches it only on these ports.
WEB = frozenset({80, 443})
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
NAME = re.compile(rf"{LABEL}(?:\.{LABEL})*")
PORT = re.compile(r"[1-9][0-9]{0,4}")
NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
# SIIT carries an IPv4 address in its low bits; site-local is deprecated but still routed in places.
SIIT = ipaddress.IPv6Network("::ffff:0:0:0/96")
SITE_LOCAL = ipaddress.IPv6Network("fec0::/10")
# Azure answers its machines at this address, public in form, with DNS and the host's own agent.
AZURE_HOST = ipaddress.IPv4Address("168.63.129.16")
# A burst of tunnels to one host resolves it once, and the answer is kept `LOOKUP_SECONDS`. A
# failed lookup is asked again after each wait of `LOOKUP_RETRIES`.
LOOKUP_SECONDS = 60
LOOKUP_RETRIES = (0.2, 1.0)
# One proxy holds at most `TUNNELS` tunnels at once. Past that, a session gets 503, which clients
# retry.
TUNNELS = 512
# A client has this long to send its request, and each further piece of it. A tunnel, once made,
# waits its own `timeout_seconds` instead.
REQUEST_SECONDS = 60
# `PollSelector` waits without a descriptor of its own. Where the system lacks it, the default
# selector is used.
WAITING = getattr(selectors, "PollSelector", selectors.DefaultSelector)
# `UPSTREAM_ENV` is set where the only route out is another egress proxy, which then checks the
# addresses.
UPSTREAM_ENV = "OAKAGENT_EGRESS_PROXY"


def audit(folder: Path) -> Path:
    """Returns the file where the proxies of a session working in `folder` record the targets it
    asked to reach. The file sits beside the folder, never inside it, where the agent could plant
    a link."""
    return folder.with_name(f"{folder.name}.egress.jsonl")


def target(authority: str) -> tuple[str, int] | None:
    """Parses a CONNECT request's `host:port` into a lowercase host name or a canonical IP literal
    and a port. Returns `None` for anything else: a userinfo, a scope, a byte outside a DNS name, an
    empty label or an address spelled as a name."""
    host, colon, port = authority.rpartition(":")
    if not colon or not PORT.fullmatch(port) or int(port) > 65535:
        return None
    if host.startswith("[") and host.endswith("]"):
        try:
            address = ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return None
        return None if address.scope_id else (str(address), int(port))
    with contextlib.suppress(ValueError):
        return str(ipaddress.IPv4Address(host)), int(port)
    name = host.lower().removesuffix(".")
    if not host.isascii() or len(name) > 253 or not NAME.fullmatch(name):
        return None
    with contextlib.suppress(OSError):
        socket.inet_aton(name)
        return None
    return None if name.rpartition(".")[2].isdigit() else (name, int(port))


def _global(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Returns whether `address` is one public host's, and so is any IPv4 address it carries:
    mapped, compatible, SIIT, 6to4, Teredo or NAT64."""
    if not address.is_global or address.is_multicast or address == AZURE_HOST:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return True
    if address in SITE_LOCAL:
        return False
    carried = [address.ipv4_mapped, address.sixtofour, address.teredo and address.teredo[1]]
    if int(address) >> 32 == 0 or address in NAT64 or address in SIIT:
        carried.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return all(inner is None or _global(inner) for inner in carried)


def _own(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Returns whether `address` is one of this machine's own, where a session would reach the
    services an outer firewall hides. The kernel reaches its own address from that same address,
    and connecting a datagram socket sends nothing."""
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    with contextlib.suppress(OSError), socket.socket(family, socket.SOCK_DGRAM) as probe:
        probe.connect((str(address), 443))
        return ipaddress.ip_address(probe.getsockname()[0]) == address
    return False


class Unresolved(OSError):
    """The resolver gave no answer, which a later lookup may get."""


def addresses(host: str, port: int) -> list[str] | None:
    """Returns the addresses of `host` to connect to, IPv4 first, or `None` when any of them is not
    public or is this machine's own. A resolver that fails is asked again after a short wait, then
    `Unresolved` is raised."""
    found: set[str] = set()
    for wait in (*LOOKUP_RETRIES, None):
        try:
            found = {str(i[4][0]) for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
            break
        except (UnicodeError, ValueError):
            return None
        except OSError as error:
            if wait is None:
                raise Unresolved(str(error)) from error
            time.sleep(wait)
    vetted = [ipaddress.ip_address(str(address).split("%")[0]) for address in found]
    if not vetted or not all(map(_global, vetted)) or any(map(_own, vetted)):
        return None
    return [str(address) for address in sorted(vetted, key=lambda address: address.version)]


def environment(url: str) -> dict[str, str]:
    """Returns the variables that point every common client, cargo included, at the proxy `url`.
    Loopback stays direct, so a session still reaches its local proxies and servers. The proxy
    tunnels and forwards nothing, so a client that asks it for an `http://` URL outright, as
    most do, is refused: port 80 is reached only by one that opens a tunnel there."""
    names = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY")
    return {
        **dict.fromkeys(names, url),
        "CARGO_HTTP_PROXY": url,
        "NO_PROXY": LOOPBACK,
        "no_proxy": LOOPBACK,
    }


def upstream() -> tuple[str, int] | None:
    """Returns the egress proxy this one reaches out through, named in `OAKAGENT_EGRESS_PROXY`."""
    value = envfile.get(UPSTREAM_ENV)
    if not value:
        return None
    parts = urlsplit(value)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.path.strip("/"):
        raise errors.ConfigError(f"{UPSTREAM_ENV} must be http://host:port, not {value!r}")
    return parts.hostname, parts.port or 80


def _through(via: tuple[str, int], host: str, port: int) -> socket.socket:
    connection = socket.create_connection(via, timeout=30)
    try:
        authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        connection.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
        head = b""
        # The reply is read byte by byte, so no byte of the tunnel is read with it.
        while not head.endswith(b"\r\n\r\n"):
            data = connection.recv(1)
            if not data or len(head) > 8192:
                raise OSError("the outer egress proxy gave no reply")
            head += data
        if head.split(b" ", 2)[1:2] != [b"200"]:
            raise OSError("the outer egress proxy refused")
    except BaseException:
        connection.close()
        raise
    return connection


class _Tunnel(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_SECONDS
    timeout_seconds: float = 3600
    allowed: frozenset[tuple[str, int]] | None = None
    via: tuple[str, int] | None = None
    audit: Path | None = None
    lock = threading.Lock()
    judged: ClassVar[set[tuple[str, bool]]] = set()
    looked: ClassVar[dict[tuple[str, int], tuple[float, list[str] | None]]] = {}
    gates: ClassVar[dict[tuple[str, int], threading.Lock]] = {}
    capacity: ClassVar[threading.BoundedSemaphore] = threading.BoundedSemaphore(TUNNELS)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def verdict(self, allowed: bool, reason: str = "") -> None:
        if self.audit is None:
            return
        record = {
            "at": clock.now(),
            "kind": "connect",
            "target": self.path[:AUDIT_TARGET],
            "allowed": allowed,
        }
        with self.lock:
            if (record["target"], allowed) in self.judged or len(self.judged) > AUDIT_LINES:
                return
            self.judged.add((record["target"], allowed))
            if len(self.judged) <= AUDIT_LINES:
                disk.append(self.audit, record | ({"reason": reason} if reason else {}))
            else:
                disk.append(self.audit, {"kind": "truncated", "after": AUDIT_LINES})

    def refuse_connect(self, reason: str) -> None:
        self.verdict(False, reason)
        self.send_error(403, reason)

    def do_CONNECT(self) -> None:
        found = target(self.path)
        if found is None:
            self.refuse_connect("only a host name or address and a port are reachable")
            return
        host, port = found
        if self.allowed is None and port not in WEB:
            self.refuse_connect("only ports 80 and 443 are reachable")
            return
        if self.allowed is not None and found not in self.allowed:
            self.refuse_connect("only the allowlisted hosts are reachable")
            return
        if not self.capacity.acquire(blocking=False):
            self.verdict(False, "too many tunnels at once")
            self.send_error(503, "too many tunnels at once")
            return
        try:
            self.tunnel(host, port)
        finally:
            self.capacity.release()

    def tunnel(self, host: str, port: int) -> None:
        vetted: list[str] = []
        if not self.via:
            try:
                vetted = self.lookup(host, port) or []
            except Unresolved:
                self.verdict(False, "the resolver failed")
                self.send_error(504, "the resolver failed")
                return
            if not vetted:
                self.refuse_connect("only public addresses are reachable")
                return
        self.verdict(True)
        try:
            onward = _through(self.via, host, port) if self.via else _connect(vetted, port)
        except OSError:
            self.send_error(502)
            return
        self.send_response(200, "Connection established")
        self.end_headers()
        self.close_connection = True
        try:
            self.carry(onward)
        except OSError:
            pass
        finally:
            onward.close()

    def carry(self, onward: socket.socket) -> None:
        """Carries bytes both ways between the client and `onward`, until each end has stopped
        sending and what it sent has left, or neither moves a byte for `timeout_seconds`.

        An end that stops sending still gets what the other sends, and the other is told. No
        write waits: a piece one end does not take is held, nothing more is read for that end,
        and the other direction goes on, so two ends that each send before they read cannot
        stop the tunnel.
        """
        other = {self.connection: onward, onward: self.connection}
        held = dict.fromkeys(other, b"")
        sending, watched = set(other), set[socket.socket]()
        for end in other:
            end.setblocking(False)
        # `select()` refuses to wait past descriptor 1024, which a burst of tunnels reaches.
        with WAITING() as waiting:
            while True:
                for end in other:
                    reads = end in sending and not held[other[end]]
                    wanted = (selectors.EVENT_READ if reads else 0) | (
                        selectors.EVENT_WRITE if held[end] else 0
                    )
                    if end in watched:
                        waiting.unregister(end)
                        watched.discard(end)
                    if wanted:
                        waiting.register(end, wanted)
                        watched.add(end)
                if not watched or not (ready := waiting.select(self.timeout_seconds)):
                    return
                for key, _ in ready:
                    end = cast(socket.socket, key.fileobj)
                    if held[end]:
                        with contextlib.suppress(BlockingIOError):
                            held[end] = held[end][end.send(held[end]) :]
                    if end in sending and not held[other[end]]:
                        with contextlib.suppress(BlockingIOError):
                            if data := end.recv(65536):
                                held[other[end]] = data
                            else:
                                # Nothing is held for the other end here, so it is told at once.
                                sending.discard(end)
                                other[end].shutdown(socket.SHUT_WR)

    @classmethod
    def lookup(cls, host: str, port: int) -> list[str] | None:
        """Returns the vetted addresses of `host`, kept a short while and looked up once for a burst
        that asks at the same time. A failed lookup is not kept, and expired ones are dropped."""
        key = (host, port)
        with cls.lock:
            gate = cls.gates.setdefault(key, threading.Lock())
        with gate:
            now = time.monotonic()
            with cls.lock:
                kept = cls.looked.get(key)
            if kept and now - kept[0] < LOOKUP_SECONDS:
                return kept[1]
            found = addresses(host, port)
            with cls.lock:
                fresh = {k: v for k, v in cls.looked.items() if now - v[0] < LOOKUP_SECONDS}
                fresh[key] = (now, found)
                cls.looked.clear()
                cls.looked.update(fresh)
                for other in [k for k, g in cls.gates.items() if k not in fresh and k != key]:
                    if not cls.gates[other].locked():
                        del cls.gates[other]
        return found

    def refuse(self) -> None:
        self.send_error(403, "only CONNECT is served")

    do_GET = do_POST = do_HEAD = do_PUT = refuse


def _connect(found: list[str], port: int) -> socket.socket:
    """Returns a connection to the first of the vetted addresses that answers."""
    failure: OSError = OSError("no address")
    for address in found:
        try:
            return socket.create_connection((address, port), timeout=30)
        except OSError as error:
            failure = error
    raise failure


class QuietServer(ThreadingHTTPServer):
    """A threaded HTTP server that does not log a client's reset or closed connection, and serves
    at most `connections` at once, one thread each. A connection past them is closed on arrival,
    so a sandboxed session that opens and holds them cannot take every thread of the host."""

    daemon_threads = True
    connections = 1024

    def __init__(self, *args: Any, connections: int | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.slots = threading.BoundedSemaphore(connections or self.connections)

    def process_request(self, request, client_address) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address) -> None:
        """Logs the error unless the client reset or closed the connection, which a client does
        routinely with an idle keep-alive connection."""
        if not isinstance(sys.exc_info()[1], ConnectionResetError | BrokenPipeError):
            super().handle_error(request, client_address)


class _Server(QuietServer):
    # A client opening many tunnels at once is not left retrying dropped handshakes.
    request_queue_size = 128


def destination(entry: str) -> tuple[str, int]:
    """Parses an allowlist entry, `host` (port 443) or `host:port`, into the pair a CONNECT must
    match."""
    found = target(entry) or target(f"{entry}:443")
    if found is None:
        raise errors.ConfigError(f"not a host name and port: {entry!r}")
    return found


@dataclasses.dataclass(frozen=True)
class NoHosts:
    """An egress that reaches no host; every CONNECT is refused."""


@dataclasses.dataclass(frozen=True)
class Hosts:
    """An allowlist of exact host names and ports. It is never empty, since `hosts` builds it."""

    names: tuple[str, ...]

    @property
    def destinations(self) -> frozenset[tuple[str, int]]:
        """The `(host, port)` pairs a CONNECT must match. A bare name means port 443."""
        return frozenset(map(destination, self.names))


@dataclasses.dataclass(frozen=True)
class PublicHosts:
    """An egress that reaches any host on port 80 or 443 whose resolved addresses are all public, so
    a name that resolves to a private or loopback address is refused."""


Egress = NoHosts | Hosts | PublicHosts


def hosts(entries: Collection[str]) -> NoHosts | Hosts:
    """Returns an allowlist as written. An empty one reaches no host."""
    return Hosts(tuple(entries)) if entries else NoHosts()


@contextlib.contextmanager
def proxy(
    egress: Egress,
    timeout: float = 3600,
    *,
    audit: Path | None = None,
    bind: tuple[str, int] = ("127.0.0.1", 0),
) -> Iterator[str]:
    """Yields the proxy's URL while it runs. The proxy tunnels CONNECT requests only, to the
    destinations `egress` reaches, and appends each request and its verdict to `audit`. A host's
    name is the CONNECT request's: the TLS session's own server name is not checked."""

    class Tunnel(_Tunnel):
        timeout_seconds = timeout
        lock = threading.Lock()
        judged: ClassVar[set[tuple[str, bool]]] = set()
        looked: ClassVar[dict[tuple[str, int], tuple[float, list[str] | None]]] = {}
        gates: ClassVar[dict[tuple[str, int], threading.Lock]] = {}
        capacity = threading.BoundedSemaphore(TUNNELS)

    Tunnel.audit = audit
    Tunnel.via = upstream()

    match egress:
        case NoHosts():
            Tunnel.allowed = frozenset()
        case Hosts():
            Tunnel.allowed = egress.destinations
        case PublicHosts():
            pass
        case _:
            assert_never(egress)

    server = _Server(bind, Tunnel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://{bind[0]}:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def standalone(given: Sequence[str]) -> tuple[str, int]:
    """Returns the address a standalone proxy listens on: `host:port` when given, else this
    machine's loopback alone, since the proxy asks no one who connects for credentials."""
    host, _, port = (given[0] if given else "127.0.0.1:3128").rpartition(":")
    return host, int(port)


if __name__ == "__main__":
    # A standalone egress proxy to public hosts, which OAKAGENT_EGRESS_PROXY can name.
    with proxy(PublicHosts(), bind=standalone(sys.argv[1:])) as url:
        print(f"egress proxy at {url}", flush=True)
        threading.Event().wait()
