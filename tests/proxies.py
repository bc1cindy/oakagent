import contextlib
import socket
import threading
from collections.abc import Iterator


def _splice(a: socket.socket, b: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := a.recv(65536):
            b.sendall(data)
    with contextlib.suppress(OSError):
        b.shutdown(socket.SHUT_WR)


@contextlib.contextmanager
def connect_proxy(
    status: int = 200, to: tuple[str, int] | None = None
) -> Iterator[tuple[str, list[str]]]:
    """A CONNECT proxy on loopback that records each request line and answers `status`; on 200
    it tunnels to what was asked, or to `to`."""
    seen: list[str] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def tunnel(peer: socket.socket) -> None:
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            if not (data := peer.recv(1)):
                return
            head += data
        line = head.split(b"\r\n")[0].decode()
        seen.append(line)
        peer.sendall(f"HTTP/1.1 {status} Answer\r\nContent-Length: 0\r\n\r\n".encode())
        if status != 200:
            peer.close()
            return
        host, _, port = line.split()[1].rpartition(":")
        upstream = socket.create_connection(to or (host.strip("[]"), int(port)))
        threading.Thread(target=_splice, args=(upstream, peer), daemon=True).start()
        _splice(peer, upstream)

    def serve() -> None:
        while True:
            try:
                peer, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=tunnel, args=(peer,), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}", seen
    finally:
        listener.close()
