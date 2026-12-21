"""The guest end of a Capsem session, run on the standard library alone.

The host runs `capsem exec <vm> 'python3 -I -c "..." turn <token> <port>'` once per session, in
a VM made for that session. As root, `turn`:

1. writes a fresh nonce to `NONCE`, where only root reads it, opens the session's control
   service through the box router (`boxrouter`, reached at the VM's gateway) and takes the
   turn's spec with the one-time `POST /hello`, which carries the nonce: the host reads the
   file back from the session's VM before it answers, so another VM that sends the token
   gets nothing;
2. unpacks the host's files, `GET /in.tar`: the work folder and the readonly and writable paths;
   then, as the command's user, the volume an earlier session of the work folder left,
   `GET /volume.tar` (`restore_volume`), and notes in `STATE` what the volume step needs;
3. serves each proxy port of the spec on the VM's loopback, each connection tunnelled to the
   host's port of the same number through the router;
4. runs the command as the spec's unprivileged user, in its folder and environment, with its
   output on this process's own, so `capsem exec` shows it as it comes, and kills every
   process of that user once it exits;
5. sends what the command wrote under the kept paths back in parts (`PUT /out/<n>`), an
   archive of at most the spec's `results_limit` bytes, where the host checks each file before
   it lands, unless processes of the command outlived the kill; reports the command's status
   with `POST /done`, with whether every part was sent and the archive's SHA-256, so the host
   lands nothing of a cut archive; and exits with that status.

Once `turn` has ended, or timed out, the host runs `volume <token> <port>` in the same VM,
outside the command's time: it kills what is left of the command's user, sends everything the
session wrote under its writable roots (`PUT /volume/<n>`) and reports at `POST /volume-done`
whether it went whole, with its SHA-256; when the turn could not restore the earlier volume,
it sends none and asks the host to drop that one.

The router's token is on this process's command line, which the command can read; it only
names the session to the router. The spec's `auth`, which every request after `/hello` needs,
stays in this root process's memory and in `STATE`, which the command, another user, cannot
read.
"""

import contextlib
import errno
import hashlib
import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

# The host's loopback port of the box router; `main` takes it from the command line.
ROUTER_PORT = 80
# Capsem relays only the gateway's port 80 to the host, to the loopback port that the Host
# header names, so a router on another port is reached through this one.
GATEWAY_PORT = 80
PART = 64 * 2**20
NONCE = "/root/.oak-nonce"
# What the volume step needs from the turn, readable by root only.
STATE = "/root/.oak-volume.json"
# The archive ends with padding of up to two records.
END_COST = 2 * tarfile.RECORDSIZE
# The command's status when this end failed before it could run it.
UNSTARTED = 125
# The member of the results archive that lists the names the command deleted (`deleted`).
DELETED = "deleted.json"


def gateway() -> str:
    """The VM's default gateway, where Capsem relays the host's loopback."""
    with open("/proc/net/route") as f:
        for row in f.read().splitlines()[1:]:
            cols = row.split()
            if cols[1] == "00000000":
                g = int(cols[2], 16)
                return ".".join(str((g >> s) & 255) for s in (0, 8, 16, 24))
    return "10.0.1.1"


def tunnel(gw: str, token: str, service: str) -> socket.socket:
    """A stream to `service` of this session on the host, opened through the router."""
    import base64

    sock = socket.create_connection((gw, GATEWAY_PORT), timeout=30)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(
        (
            f"GET /box HTTP/1.1\r\nHost: 127.0.0.1:{ROUTER_PORT}\r\nConnection: Upgrade\r\n"
            f"Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n"
            f"X-Box-Token: {token}\r\nX-Box-Service: {service}\r\n\r\n"
        ).encode()
    )
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        chunk = sock.recv(1)
        if not chunk or len(head) > 8192:
            raise ConnectionError("the box router closed the tunnel")
        head += chunk
    if not head.startswith(b"HTTP/1.1 101"):
        raise ConnectionError(head.split(b"\r\n", 1)[0].decode("latin-1"))
    sock.settimeout(None)
    return sock


class Control:
    """HTTP/1.1 over one tunnel per request to the session's control service on the host."""

    def __init__(self, gw: str, token: str):
        self.gw, self.token = gw, token

    def request(self, method: str, path: str, body: bytes = b"", *, auth: str = "") -> tuple:
        sock = tunnel(self.gw, self.token, "control")
        head = (
            f"{method} {path} HTTP/1.1\r\nHost: control\r\nConnection: close\r\n"
            f"Content-Length: {len(body)}\r\n"
        )
        if auth:
            head += f"Authorization: Bearer {auth}\r\n"
        sock.sendall(head.encode() + b"\r\n" + body)
        reader = sock.makefile("rb")
        status = int(reader.readline().split()[1])
        length = None
        while (line := reader.readline()) not in (b"\r\n", b"\n", b""):
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip().lower() == "content-length":
                length = int(value)
        return status, reader, length, sock


def _read_all(reader, length) -> bytes:
    return reader.read(length) if length is not None else reader.read()


def serve_port(gw: str, token: str, port: int) -> None:
    """Listens on loopback `port` and joins each connection to the host's `port`."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)

    def pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                with contextlib.suppress(OSError):
                    s.shutdown(socket.SHUT_RDWR)

    def accept() -> None:
        while True:
            conn, _ = listener.accept()
            try:
                up = tunnel(gw, token, f"p{port}")
            except OSError:
                conn.close()
                continue
            threading.Thread(target=pump, args=(conn, up), daemon=True).start()
            threading.Thread(target=pump, args=(up, conn), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()


# Capsem's /home is its shared workspace, about a hundred times slower per small file than the
# VM's own disk. Each /home/<name> the session uses is made a link to FAST_HOMES/<name>, where
# the image keeps what it provides under that home, so every path stays as on the host.
FAST_HOMES = "/srv/home"


def fast_homes(paths: list[str], root: str = "/") -> None:
    """Makes each /home/<name> that `paths` use a link to FAST_HOMES/<name>, under `root`.
    What Capsem put in /home/<name> first is moved there; where the image already holds an
    entry of the same name, the image's stays and Capsem's is removed."""
    for path in paths:
        parts = path.split("/")
        if len(parts) < 3 or parts[1] != "home" or not parts[2]:
            continue
        home = os.path.join(root, "home", parts[2])
        fast = os.path.join(root, FAST_HOMES.lstrip("/"), parts[2])
        if os.path.islink(home):
            continue
        os.makedirs(fast, exist_ok=True)
        if os.path.isdir(home):
            for name in os.listdir(home):
                source, target = os.path.join(home, name), os.path.join(fast, name)
                if os.path.lexists(target):
                    if os.path.isdir(source) and not os.path.islink(source):
                        shutil.rmtree(source)
                    else:
                        os.unlink(source)
                else:
                    # The image's folder may be on another file system than /home.
                    shutil.move(source, target)
            os.rmdir(home)
        os.symlink(fast, home)


def sync_in(control: Control, auth: str, spec: dict) -> None:
    """Unpacks the host's files."""
    fast_homes([*spec["writable"], *spec.get("readonly", []), spec["cwd"]])
    status, reader, length, sock = control.request("GET", "/in.tar", auth=auth)
    if status != 200:
        raise RuntimeError(f"GET /in.tar answered {status}")
    try:
        # The host sets each entry's owner: the session's user for what it may write, root
        # with the session's group for the readonly paths.
        failed = _untar(reader, length, "/")
    finally:
        sock.close()
    if failed:
        raise RuntimeError("unpacking the host's files failed")


def _untar(reader, length, root: str) -> int:
    """Feeds the archive `reader` gives to GNU tar under `root` and returns tar's status. Tar
    runs as root and sets each entry's owner as the archive gives it."""
    tar = subprocess.Popen(
        [
            "tar",
            "-x",
            "-C",
            root,
            "--same-owner",
            "--numeric-owner",
            "--overwrite",
            "--delay-directory-restore",
            "--warning=no-timestamp",
            # GNU tar will not make folders across the /home/<name> link, which leaves Capsem's
            # shared /home for the VM's own disk: write under the fast homes directly.
            f"--transform=flags=rh;s,^home/,{FAST_HOMES.lstrip('/')}/,",
        ],
        stdin=subprocess.PIPE,
    )
    assert tar.stdin is not None
    left = length
    with contextlib.suppress(BrokenPipeError):
        while left is None or left > 0:
            chunk = reader.read(1 << 20 if left is None else min(left, 1 << 20))
            if not chunk:
                break
            tar.stdin.write(chunk)
            if left is not None:
                left -= len(chunk)
        tar.stdin.close()
    return tar.wait()


def _under(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def _clear(path: str) -> bool:
    """Makes room for an entry at `path`: removes a file or link there that this user owns,
    and returns whether the name is free. A folder, or what another user owns, such as a
    readonly file the host sent, stays, and the entry is skipped."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    if stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        return False
    os.unlink(path)
    return True


def _open_up(folder: str, folders: list) -> None:
    """Opens an existing `folder` of this user's to its user until the end of the restore,
    which gives it its mode back."""
    with contextlib.suppress(OSError):
        st = os.stat(folder)
        mode = stat.S_IMODE(st.st_mode)
        if st.st_uid == os.geteuid() and mode & 0o700 != 0o700:
            folders.append((folder, mode))
            os.chmod(folder, mode | 0o700)


def _put(tar, member, target: str, root: str, folders: list) -> None:
    """Writes one entry of the volume at `target`, never through a link at `target` itself: a
    link the host sent where the volume has a folder is replaced.
    The folders above `target` are followed; as the command's user, that reaches only what
    the command could write. A folder is opened to its user until the end, so it takes what
    the volume puts in it even when it is read-only."""
    if member.isdir():
        if not (os.path.isdir(target) and not os.path.islink(target)):
            if not _clear(target):
                raise PermissionError(f"{target} is not this user's")
            os.mkdir(target, 0o700)
        else:
            _open_up(target, folders)
        folders.append((target, member.mode))
        return
    # The folder may be one the host sent read-only and the archive does not hold, when the
    # command changed a file in it in place.
    _open_up(os.path.dirname(target), folders)
    if not _clear(target):
        raise PermissionError(f"{target} is taken")
    # A folder the archive does not hold, as when it went in an earlier volume, is made.
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    if member.issym():
        os.symlink(member.linkname, target)
    elif member.islnk():
        os.link(os.path.join(root, member.linkname.lstrip("/")), target, follow_symlinks=False)
    else:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        source = tar.extractfile(member)
        with os.fdopen(os.open(target, flags, member.mode & 0o7777), "wb") as out:
            if source is not None:
                shutil.copyfileobj(source, out)
        os.utime(target, (member.mtime, member.mtime), follow_symlinks=False)


def _unpack_volume(src, root: str, roots: list[str]) -> bool:
    """Unpacks the archive `src` reads under `root`, only the entries named under `roots`
    (paths in the VM, which `root` stands for), and returns whether it was read to its end
    and the disk took it. A file or link of this user's at an entry's name is replaced;
    a read-only folder of this user's is opened until the end, so it takes what the archive
    puts in it, and folders get their modes last. Another entry
    that cannot be written, such as one whose folder did not unpack, is skipped."""
    skipped = 0
    folders: list[tuple[str, int]] = []
    try:
        with tarfile.open(fileobj=src, mode="r|") as tar:
            for member in tar:
                place = "/" + member.name.lstrip("/")
                if ".." in member.name.split("/") or not _under(place, roots):
                    continue
                if member.islnk() and (
                    ".." in member.linkname.split("/")
                    or not _under("/" + member.linkname.lstrip("/"), roots)
                ):
                    continue
                if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                    continue
                try:
                    _put(tar, member, os.path.join(root, member.name.lstrip("/")), root, folders)
                except (OSError, ValueError, OverflowError) as e:
                    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                        raise
                    skipped += 1
    except (tarfile.TarError, EOFError, OSError) as e:
        print(f"capsem guest: the volume was cut: {e}", file=sys.stderr)
        return False
    for path, mode in reversed(folders):
        with contextlib.suppress(OSError):
            if os.path.isdir(path) and not os.path.islink(path):
                os.chmod(path, mode & 0o7777)
    if skipped:
        print(f"capsem guest: {skipped} entries of the volume did not unpack", file=sys.stderr)
    return True


def restore_volume(control, auth: str, spec: dict, root: str = "/") -> tuple[float | None, bool]:
    """Unpacks the volume an earlier session of the work folder left, as the command's user,
    so it writes only where the command could, and only under the writable roots. Returns a
    time before which no file it unpacked changed, or None when there is no volume, and
    whether the volume was read whole. What the host sent just before is older than that
    time."""
    status, reader, length, sock = control.request("GET", "/volume.tar", auth=auth)
    try:
        if status == 404:
            return None, True
        if status != 200:
            raise RuntimeError(f"GET /volume.tar answered {status}")
        time.sleep(1.1)
        # File times come from a coarser clock than `time.time`, up to a tick behind.
        since = time.time() - 0.5
        src = _Limited(reader, length)
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                if "uid" in spec:
                    os.setgroups([])
                    os.setresgid(spec["gid"], spec["gid"], spec["gid"])
                    os.setresuid(spec["uid"], spec["uid"], spec["uid"])
                whole = _unpack_volume(src, root, spec["writable"]) and src.whole()
                code = 0 if whole else 3
            except BaseException as e:
                with contextlib.suppress(BaseException):
                    print(f"capsem guest: unpacking the volume failed: {e}", file=sys.stderr)
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        return since, status == 0
    finally:
        sock.close()


class _Limited:
    """Reads at most `length` bytes of `reader`, and tells whether all of them came."""

    def __init__(self, reader, length):
        self.reader, self.left = reader, length

    def read(self, n: int = -1) -> bytes:
        if self.left is not None:
            n = self.left if n < 0 else min(n, self.left)
        data = self.reader.read(n)
        if self.left is not None:
            self.left -= len(data)
        return data

    def whole(self) -> bool:
        """Reads what is left and returns whether `length` bytes came in all."""
        while self.read(1 << 20):
            pass
        return self.left in (None, 0)


def _walk(base: str, skip: list[str]):
    """`os.walk` of `base` without links, the `skip` folders at its top, build caches and
    private Nix stores."""
    for here, dirs, files in os.walk(base):
        top = here == base
        if os.path.isdir(os.path.join(here, "nix", "store")) and os.path.isdir(
            os.path.join(here, "nix", "var")
        ):
            dirs[:] = [d for d in dirs if d != "nix"]
        dirs[:] = [
            d
            for d in dirs
            if not os.path.islink(os.path.join(here, d))
            and not (top and d in skip)
            and not os.path.exists(os.path.join(here, d, "CACHEDIR.TAG"))
        ]
        yield here, dirs, files


def folders(roots: list[str]) -> dict[tuple[int, int], str]:
    """Maps each folder under `roots`, by device and inode, to its path, so `changed` can tell
    which ones the command moved, within a kept path or into one. Build caches and Nix stores
    are walked too, since the command can move a folder out of one."""
    found = {}
    for base in roots:
        if os.path.islink(base) or not os.path.isdir(base):
            continue
        for here, dirs, _ in os.walk(base):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(here, d))]
            for name in dirs:
                path = os.path.join(here, name)
                with contextlib.suppress(OSError):
                    st = os.lstat(path)
                    found[(st.st_dev, st.st_ino)] = path
    return found


def note_folders(spec: dict) -> None:
    """Notes in `spec` the folders under its writable roots and the kept files, by device and
    inode, before the command runs, which `_pack` gives `changed`, and the names below each
    kept folder, which it gives `deleted`."""
    found = folders(spec["writable"])
    for path in spec["keep"]:
        with contextlib.suppress(OSError):
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode):
                found[(st.st_dev, st.st_ino)] = path
    spec["folders"] = found
    spec["names"] = [names(base, spec.get("skip", [])) for base in spec["keep"]]


def _kind(mode: int) -> str:
    return "d" if stat.S_ISDIR(mode) else "f" if stat.S_ISREG(mode) else "o"


def names(base: str, skip: list[str]) -> dict[str, str]:
    """Maps each name below the folder `base` that `changed` would walk to its kind: `d` for a
    folder, `f` for a plain file, `o` for anything else. Empty when `base` is not a folder."""
    found: dict[str, str] = {}
    if os.path.islink(base) or not os.path.isdir(base):
        return found
    for here, dirs, files in _walk(base, skip):
        for name in (*dirs, *files):
            path = os.path.join(here, name)
            with contextlib.suppress(OSError):
                found[os.path.relpath(path, base)] = _kind(os.lstat(path).st_mode)
    return found


def deleted(keep: list[str], before: list[dict[str, str]]) -> list[list]:
    """Lists as [index, relative path] each name `before` (`names`) holds below a kept folder
    that the command deleted or turned into another kind, so the host deletes it before the
    results land. A name below a listed one is left out, and so is every name of a kept path
    that is no longer a folder: the kept path itself is never listed."""
    listed: list[list] = []
    for index, base in enumerate(keep):
        if os.path.islink(base) or not os.path.isdir(base):
            continue
        gone: set[str] = set()
        for rel, kind in sorted(before[index].items()):
            parent = os.path.dirname(rel)
            while parent and parent not in gone:
                parent = os.path.dirname(parent)
            if parent:
                continue
            try:
                now = _kind(os.lstat(os.path.join(base, rel)).st_mode)
            except FileNotFoundError:
                now = None
            except OSError:
                continue
            if now != kind:
                gone.add(rel)
                listed.append([index, rel])
    return listed


def changed(keep: list[str], since: float, skip: list[str], before: dict | None = None):
    """Yields (index, path, relative path) of each plain file and folder under a kept path
    changed since `since`, and everything in a folder that `before` (`note_folders`) holds
    under another path: a rename changes the times of the folder only. It
    leaves out build caches, the `skip` folders at a kept path and private Nix
    stores. A kept file is yielded when changed or when `before` does not hold it at its path.
    A kept path that is missing, or that the command replaced with a link, yields nothing."""
    before = before or {}
    for index, base in enumerate(keep):
        try:
            st = os.lstat(base)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            # A folder above it may have been swapped, which leaves the file's times as they
            # were: a file that was not at this path before is sent too.
            if max(st.st_mtime, st.st_ctime) >= since or before.get((st.st_dev, st.st_ino)) != base:
                yield index, base, ""
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        # The folders inside a moved one; the whole of each is sent.
        moved = {base} if before.get((st.st_dev, st.st_ino), base) != base else set()
        for here, dirs, files in _walk(base, skip):
            for name in (*dirs, *files):
                path = os.path.join(here, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    continue
                inside = here in moved
                if stat.S_ISDIR(st.st_mode) and (
                    inside or before.get((st.st_dev, st.st_ino), path) != path
                ):
                    moved.add(path)
                    inside = True
                if inside or max(st.st_mtime, st.st_ctime) >= since:
                    yield index, path, os.path.relpath(path, base)


def written(roots: list[str], since: float, before: dict):
    """Yields each plain file, folder and link under `roots` changed since `since`, and
    everything in a folder that `before` (`note_folders`) holds under another path. Unlike
    `changed`, it leaves nothing out: build caches and downloads are what the volume keeps."""
    for base in roots:
        if os.path.islink(base) or not os.path.isdir(base):
            continue
        moved: set[str] = set()
        for here, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(here, d))]
            links = [d for d in os.listdir(here) if os.path.islink(os.path.join(here, d))]
            for name in {*dirs, *files, *links}:
                path = os.path.join(here, name)
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if not (
                    stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                ):
                    continue
                inside = here in moved
                if stat.S_ISDIR(st.st_mode) and (
                    inside or before.get((st.st_dev, st.st_ino), path) != path
                ):
                    moved.add(path)
                    inside = True
                if inside or max(st.st_mtime, st.st_ctime) >= since:
                    yield path


def _blocks(size: int) -> int:
    return -(-size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE


class Exactly:
    """Reads `size` bytes of `f`: a file that shrank since its size was taken is padded with
    zeros, and one that grew is cut, so the archive stays whole."""

    def __init__(self, f, size: int):
        self.f, self.left = f, size

    def read(self, n: int = -1) -> bytes:
        n = self.left if n < 0 else min(n, self.left)
        data = self.f.read(n)
        data += b"\0" * (n - len(data))
        self.left -= n
        return data


def _pack(spec: dict, since: float, out) -> tuple[int, bool]:
    """Writes the files and folders the command changed under the kept paths to `out` as one
    archive of at most the spec's `results_limit` bytes, and returns how many files it holds
    and whether every one was read whole. A file over the spec's
    `file_limit`, or over what is left of the limit, is left out and the rest go on. The
    archive ends with `DELETED` (`deleted`), which lists nothing once a file was left out: the
    command may have moved it from a name the list would hold."""
    count = cost = 0
    left_out = False
    limit = spec.get("results_limit")
    file_limit = spec.get("file_limit")
    with tarfile.open(fileobj=out, mode="w|") as tar:
        before = spec.get("folders")
        for index, path, rel in changed(spec["keep"], since, spec.get("skip", []), before):
            name = f"{index}/{rel}" if rel else str(index)
            with contextlib.ExitStack() as stack:
                try:
                    if stat.S_ISDIR(os.lstat(path).st_mode):
                        f = None
                        info = tar.gettarinfo(path, arcname=name)
                    else:
                        f = stack.enter_context(open(path, "rb", opener=_nofollow))
                        # Each name of a hard-linked file goes as a file of its own.
                        tar.inodes.clear()  # pyright: ignore[reportAttributeAccessIssue]
                        info = tar.gettarinfo(arcname=name, fileobj=f)
                except OSError:
                    continue
                if info is None or not (info.isfile() or info.isdir()):
                    continue
                if f is not None and file_limit is not None and info.size > file_limit:
                    left_out = True
                    continue
                more = len(info.tobuf(tar.format, tar.encoding, tar.errors)) + _blocks(info.size)
                if limit is not None and cost + more + END_COST > limit:
                    print(f"capsem guest: {path} is over the results limit", file=sys.stderr)
                    left_out = True
                    continue
                cost += more
                try:
                    tar.addfile(info, None if f is None else Exactly(f, info.size))
                except OSError as e:
                    print(f"capsem guest: reading {path} failed: {e}", file=sys.stderr)
                    return count, False
            count += f is not None
        if "names" in spec:
            listed = [] if left_out else deleted(spec["keep"], spec["names"])
            body = json.dumps(listed).encode()
            info = tarfile.TarInfo(DELETED)
            info.size = len(body)
            more = len(info.tobuf(tar.format, tar.encoding, tar.errors)) + _blocks(info.size)
            if limit is not None and cost + more + END_COST > limit:
                print("capsem guest: the deleted names are over the results limit", file=sys.stderr)
            else:
                tar.addfile(info, io.BytesIO(body))
    return count, True


def _pack_volume(spec: dict, since: float, out) -> tuple[int, bool]:
    """Writes what the session wrote under the writable roots (`written`) to `out` as one
    archive of at most the spec's `volume_limit` bytes, named from `/`, and returns how many
    files it holds and whether every one was read whole and fit. What `changed` finds under
    the kept paths is left out: it went to the host as a result, and the host may change it
    before the next session, which then gets the host's."""
    count = cost = 0
    limit = spec.get("volume_limit")
    landed = {path for _, path, _ in changed(spec.get("keep", []), 0.0, spec.get("skip", []))}
    paths = (
        (base, path)
        for base in spec["writable"]
        for path in sorted(written([base], since, spec.get("folders") or {}))
        if path not in landed
    )
    with tarfile.open(fileobj=out, mode="w|") as tar:
        current = None
        for base, path in paths:
            if base != current:
                # A hard link goes only to a name under the same root, which the next session
                # of the work folder has whenever it has this one.
                tar.inodes.clear()  # pyright: ignore[reportAttributeAccessIssue]
                current = base
            with contextlib.ExitStack() as stack:
                try:
                    st = os.lstat(path)
                    f = None
                    if stat.S_ISREG(st.st_mode):
                        # A hard-linked file goes once; its other names link to it.
                        f = stack.enter_context(open(path, "rb", opener=_nofollow))
                        info = tar.gettarinfo(arcname=path.lstrip("/"), fileobj=f)
                    else:
                        info = tar.gettarinfo(path, arcname=path.lstrip("/"))
                except OSError:
                    continue
                if info is None or not (
                    info.isfile() or info.isdir() or info.issym() or info.islnk()
                ):
                    continue
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                more = len(info.tobuf(tar.format, tar.encoding, tar.errors)) + _blocks(info.size)
                if limit is not None and cost + more + END_COST > limit:
                    # A volume that leaves files out would give the next session part of an
                    # install: keep the earlier one instead.
                    print(f"capsem guest: the volume is over its limit at {path}", file=sys.stderr)
                    return count, False
                cost += more
                try:
                    tar.addfile(info, None if f is None else Exactly(f, info.size))
                except OSError as e:
                    print(f"capsem guest: reading {path} failed: {e}", file=sys.stderr)
                    return count, False
            count += f is not None
    return count, True


def _packed(spec: dict, since: float, buf, pack=_pack) -> tuple[int, bool]:
    """Runs `_pack` in a child process as the spec's `uid` and `gid`, when it names them, and
    copies its archive to `buf`. The command owns the folders above the kept paths and can
    swap one for a link, or link in a file only root reads; as its user, the reading reaches
    only what the command could read itself."""
    data_r, data_w = os.pipe()
    note_r, note_w = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(data_r)
            os.close(note_r)
            if "uid" in spec:
                os.setgroups([])
                os.setresgid(spec["gid"], spec["gid"], spec["gid"])
                os.setresuid(spec["uid"], spec["uid"], spec["uid"])
            with os.fdopen(data_w, "wb") as out:
                packed = pack(spec, since, out)
            os.write(note_w, json.dumps(packed).encode())
            code = 0
        except BaseException as e:
            with contextlib.suppress(BaseException):
                print(f"capsem guest: packing the results failed: {e}", file=sys.stderr)
        finally:
            os._exit(code)
    os.close(data_w)
    os.close(note_w)
    src, note_src = os.fdopen(data_r, "rb"), os.fdopen(note_r, "rb")
    try:
        with src, note_src:
            shutil.copyfileobj(src, buf)
            note = note_src.read()
    except BaseException:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        raise
    _, status = os.waitpid(pid, 0)
    if status != 0 or not note:
        return 0, False
    count, whole = json.loads(note)
    return count, whole


def send_back(
    control, auth: str, spec: dict, since: float, spool: str = "/root", *, volume: bool = False
) -> tuple[int, bool, str]:
    """Sends the files the command changed under the kept paths as one archive (`_packed`), or
    with `volume` what the session wrote (`_pack_volume`), and returns how many files it
    holds, whether every file was read whole and every part sent, and the archive's SHA-256.
    A part the host refuses ends the sending; a file that fails while it is read sends nothing
    at all."""
    digest = hashlib.sha256()
    where = "/volume" if volume else "/out"
    # /tmp is a small tmpfs in a Capsem VM; the overlay under /root has room.
    with tempfile.TemporaryFile(dir=spool if os.path.isdir(spool) else None) as buf:
        count, whole = _packed(spec, since, buf, _pack_volume if volume else _pack)
        if not whole:
            return 0, False, ""
        buf.seek(0)
        part = 0
        while chunk := buf.read(PART):
            digest.update(chunk)
            status, reader, length, sock = control.request(
                "PUT", f"{where}/{part}", chunk, auth=auth
            )
            _read_all(reader, length)
            sock.close()
            if status >= 300:
                print(f"capsem guest: PUT {where}/{part} answered {status}", file=sys.stderr)
                return count, False, ""
            part += 1
    return count, True, digest.hexdigest()


def _nofollow(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def finish(
    control,
    auth: str,
    spec: dict,
    since: float,
    rc: int,
    spool: str = "/root",
    *,
    killed: bool = True,
) -> int:
    """Sends the results and the status `rc` of the command that ran, and returns `rc`. When
    processes of the command outlived the kill (not `killed`), it sends no results: such a
    process could change files while root reads them. A failure here is reported on stderr and
    leaves `rc` as it is: the command did run."""
    report: dict = {"rc": rc, "files": 0, "complete": False}
    try:
        if killed:
            sent, complete, digest = send_back(control, auth, spec, since, spool)
            report.update(files=sent, complete=complete)
            if complete:
                report["sha256"] = digest
    except Exception as e:
        print(f"capsem guest: sending the results failed: {type(e).__name__}: {e}", file=sys.stderr)
    try:
        body = json.dumps(report).encode()
        _status, reader, length, sock = control.request("POST", "/done", body, auth=auth)
        _read_all(reader, length)
        sock.close()
    except Exception as e:
        print(
            f"capsem guest: reporting the status failed: {type(e).__name__}: {e}", file=sys.stderr
        )
    return rc


def write_state(state: dict, path: str = STATE) -> None:
    """Writes what the volume step needs to `path`, readable by root only."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)


def save_volume(control, state: dict, spool: str = "/root") -> dict:
    """Sends the volume: what the session wrote under its writable roots since the turn's
    `volume_since` (`written`), and reports at `/volume-done` whether it went whole, with its
    SHA-256. The volume is not complete, and the host keeps the earlier one, when a file is
    over `volume_limit` or a part did not go; when the turn could not restore the earlier one,
    it asks the host to drop it."""
    auth = state["auth"]
    report: dict = {"complete": False}
    spec = {**state, "folders": {(d, i): p for d, i, p in state.get("folders", [])}}
    try:
        # A turn that timed out may still run: stopped now, it sends no results after the
        # stage's time is up, and its kill cannot hit this step's packer.
        _stop(state.get("turn"))
        if not state.get("whole"):
            # Kept, it would fail every later session of the work folder the same way.
            print("capsem guest: the volume did not restore; it is dropped", file=sys.stderr)
            report["drop"] = True
        elif "uid" in state and not kill_user(state["uid"]):
            print("capsem guest: processes of the command outlived the kill", file=sys.stderr)
        else:
            _, complete, digest = send_back(
                control, auth, spec, state["volume_since"], spool, volume=True
            )
            if complete:
                report = {"complete": True, "sha256": digest}
    except Exception as e:
        print(f"capsem guest: sending the volume failed: {type(e).__name__}: {e}", file=sys.stderr)
    body = json.dumps(report).encode()
    _status, reader, length, sock = control.request("POST", "/volume-done", body, auth=auth)
    _read_all(reader, length)
    sock.close()
    return report


def _stop(pid: int | None, proc: str = "/proc") -> None:
    if not pid or pid == os.getpid():
        return
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)
    for _ in range(100):
        if not os.path.exists(os.path.join(proc, str(pid))) or _zombie(proc, pid):
            return
        time.sleep(0.05)


def _zombie(proc: str, pid: int) -> bool:
    try:
        with open(os.path.join(proc, str(pid), "stat")) as f:
            return f.read().rsplit(")", 1)[1].split()[0] in ("Z", "X")
    except (OSError, IndexError):
        return True


def write_nonce(path: str = NONCE) -> str:
    """Writes a fresh nonce to `path`, readable by root only, and returns it."""
    nonce = os.urandom(32).hex()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(nonce)
    return nonce


def _processes(uid: int, proc: str) -> list[int]:
    found = []
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            with open(os.path.join(proc, pid, "status")) as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
            owner = fields["Uid"].split()[0]
        except (OSError, KeyError, IndexError, ValueError):
            continue
        # A zombie runs nothing and is gone once its parent or init reaps it, unless it leads
        # a thread group whose other threads still run.
        if fields.get("State", "").split()[:1] in (["Z"], ["X"]) and not _threads(proc, pid):
            continue
        if int(owner) == uid:
            found.append(int(pid))
    return found


def _threads(proc: str, pid: str) -> bool:
    """Whether process `pid` has a thread besides its leader."""
    try:
        return any(tid != pid for tid in os.listdir(os.path.join(proc, pid, "task")))
    except OSError:
        return False


def _kill_round(uid: int, pids: list[int]) -> None:
    """Sends SIGKILL to `pids` from a child that runs as `uid`: the guest's root has no
    CAP_KILL, so only the user itself may signal its processes."""
    child = os.fork()
    if child == 0:
        try:
            os.setgroups([])
            os.setresgid(uid, uid, uid)
            os.setresuid(uid, uid, uid)
            for pid in pids:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        finally:
            os._exit(0)
    os.waitpid(child, 0)
    time.sleep(0.05)


def kill_user(uid: int, proc: str = "/proc", every=None, rounds: int = 50) -> bool:
    """Kills every process of `uid`, so nothing the command started, even in a session of its
    own, keeps writing after it ends. A process can fork between one look at `proc` and the
    next, so the kill goes on, at most `rounds` times, until none is left; returns whether none
    is, and names on stderr the processes left. `every(uid)` replaces one round of killing, for
    tests."""
    for _ in range(rounds):
        pids = _processes(uid, proc)
        if not pids:
            return True
        if every is None:
            _kill_round(uid, pids)
        else:
            every(uid)
    pids = _processes(uid, proc)
    for pid in pids:
        with contextlib.suppress(OSError, ValueError):
            with open(os.path.join(proc, str(pid), "status")) as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
            name, state = fields.get("Name", "?").strip(), fields.get("State", "?").strip()
            print(f"capsem guest: left after the kill: {pid} {name} {state}", file=sys.stderr)
    return not pids


def turn(token: str) -> int:
    gw = gateway()
    control = Control(gw, token)
    hello = json.dumps({"nonce": write_nonce()}).encode()
    status, reader, length, sock = control.request("POST", "/hello", hello, auth=token)
    hello = _read_all(reader, length)
    sock.close()
    if status != 200:
        print(f"capsem guest: the host refused the turn ({status})", file=sys.stderr)
        return UNSTARTED
    spec = json.loads(hello)
    auth = spec["auth"]
    sync_in(control, auth, spec)
    volume_since, whole = restore_volume(control, auth, spec)
    for port in spec["ports"]:
        serve_port(gw, token, port)
    # Unpacking set each file's ctime to now: count only what the command writes after it.
    # File times come from a coarser clock than `time.time`, up to a tick behind, so `since`
    # is set half a second back to keep a write in the command's first tick.
    note_folders(spec)
    time.sleep(1.1)
    since = time.time() - 0.5
    write_state(
        {
            "auth": auth,
            "uid": spec["uid"],
            "gid": spec["gid"],
            "writable": spec["writable"],
            "keep": spec["keep"],
            "skip": spec.get("skip", []),
            "volume_limit": spec.get("volume_limit"),
            "volume_since": since if volume_since is None else volume_since,
            "whole": whole,
            "turn": os.getpid(),
            "folders": [[d, i, p] for (d, i), p in spec["folders"].items()],
        }
    )
    child = subprocess.Popen(
        spec["argv"],
        cwd=spec["cwd"],
        env=spec["env"],
        user=spec["uid"],
        group=spec["gid"],
        extra_groups=[],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    def stop(signum, frame):
        with contextlib.suppress(OSError):
            os.killpg(child.pid, signal.SIGKILL)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    code = child.wait()
    # Whatever the command left running dies with the turn.
    killed = kill_user(spec["uid"])
    if not killed:
        print("capsem guest: processes of the command outlived the kill", file=sys.stderr)
    rc = 128 - code if code < 0 else code
    return finish(control, auth, spec, since, rc, killed=killed)


def volume(token: str) -> int:
    """The volume step: sends the volume of the turn (`save_volume`). Without a turn that got
    as far as restoring the earlier volume, there is nothing to send."""
    try:
        with open(STATE) as f:
            state = json.load(f)
    except FileNotFoundError:
        return 0
    report = save_volume(Control(gateway(), token), state)
    return 0 if report["complete"] else 1


def main(argv: list[str]) -> int:
    global ROUTER_PORT
    if len(argv) in (2, 3) and argv[0] in ("turn", "volume"):
        if len(argv) == 3:
            ROUTER_PORT = int(argv[2])
        step = turn if argv[0] == "turn" else volume
        try:
            return step(argv[1])
        except Exception as e:
            print(f"capsem guest: {type(e).__name__}: {e}", file=sys.stderr)
            return UNSTARTED
    print("usage: capsem_guest.py turn|volume TOKEN [ROUTER_PORT]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
