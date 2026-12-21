"""Atomic JSON files, advisory locks and cleanup of agent scratch trees."""

import contextlib
import fcntl
import itertools
import json
import os
import secrets
import stat
import tempfile
import time
from collections.abc import Callable, Collection, Iterator
from pathlib import Path
from typing import IO, Any

from oakagent.basis import errors

MISSING: Any = object()

EVIDENCE_LIMIT = 5 * 2**20
# The most a session's folder keeps on disk besides its copies, and the least one name there takes.
LEFT_LIMIT = 128 * 2**20
_BLOCK = 4096
# How many folders deep a walk of an agent's tree goes. It holds a descriptor for each level, and
# no build nests folders this deep.
DEEPEST = 200


def read(path: Path, default: Any = MISSING) -> Any:
    """Returns the JSON at `path`, for a file oakagent wrote itself. A missing file returns
    `default` when one is given and raises `FileNotFoundError` otherwise; use `load` for a file an
    agent could have replaced."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        if default is not MISSING:
            return default
        raise


def write(path: Path, value: Any, *, secret: bool = False) -> None:
    """Writes `value` as indented JSON through `replace`, so a reader never sees half a file."""
    data = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()
    replace(path, data, secret=secret)


def acl(path: Path | int, *, default: bool = False) -> bool:
    """Returns whether `path` carries a POSIX ACL, or with `default` a default ACL for the files
    created in it, as an operator sets one to share a service user's home."""
    name = "system.posix_acl_default" if default else "system.posix_acl_access"
    try:
        return bool(os.getxattr(path, name))
    except OSError:
        return False


def private(folder: Path | int, *, secret: bool = False) -> int:
    """Returns the mode of a file only oakagent's own user may change in `folder`: 0600, or under
    a default ACL 0660, and 0640 for a `secret`, so the accounts the ACL names read secrets and
    never write them. 0600 there would zero the ACL's mask and lock those accounts out."""
    if not acl(folder, default=True):
        return 0o600
    return 0o640 if secret else 0o660


def replace(path: Path, data: bytes, *, mode: int | None = None, secret: bool = False) -> None:
    """Writes `data` at `path`, whole or not at all, whoever writes it at the same time. A link at
    the name is replaced, never written through. Without `mode`, the file gets the mode `private`
    gives its folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = private(path.parent, secret=secret)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _sync(folder: Path) -> None:
    """Flushes the names in `folder`, so a file just put there is still there after a power loss.
    A file system that cannot flush a folder is left to do it in its own time."""
    with contextlib.suppress(OSError):
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def append(path: Path, record: Any) -> None:
    """Appends one JSON line to `path`, written whole. A last line a crash cut short is ended
    first, so it does not swallow this one. A link there is refused, never followed."""
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
    descriptor = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    with os.fdopen(descriptor, "wb") as stream:
        end = os.fstat(descriptor).st_size
        if end and os.pread(descriptor, 1, end - 1) != b"\n":
            line = b"\n" + line
        stream.write(line)


def _own(descriptor: int) -> int:
    """Returns `descriptor` when it is a plain file no other name shares. Otherwise it closes
    `descriptor` and raises `OSError`."""
    found = os.fstat(descriptor)
    if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
        os.close(descriptor)
        raise OSError(f"not a plain file of its own: mode {found.st_mode:o}")
    return descriptor


def created(path: Path) -> IO[bytes]:
    """Opens `path` as a new file for writing. Whatever an agent planted at the name in its own
    folder, a link, a hard link or a FIFO, is removed rather than opened."""
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK
    return os.fdopen(_own(os.open(path, flags, 0o644)), "wb")


def put(path: Path, text: str) -> None:
    """Writes `text` to a new file through `created`, for a name inside an agent's folder."""
    with created(path) as stream:
        stream.write(text.encode())


def under(root: Path, relative: str) -> IO[bytes] | None:
    """Opens `root / relative` for reading when it is a plain file of its own, reached through no
    link below `root`. Returns `None` for anything else an agent planted there, and for a path
    that is absolute or climbs out with `..`."""
    if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
        return None
    *folders, name = Path(relative).parts
    try:
        folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        for part in folders:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        return os.fdopen(_own(os.open(name, flags, dir_fd=folder)), "rb")
    except OSError:
        return None
    finally:
        os.close(folder)


def cited(path: Path) -> bool:
    """Returns whether `path` is a plain, nonempty file no other name shares, as evidence must be:
    an agent's hard link would be a second name for a file outside its workspace. A file `replace`
    supersedes during the check has no name left, which shares nothing."""
    try:
        found = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(found.st_mode) and found.st_size > 0 and found.st_nlink <= 1


def contents(path: Path, limit: int = -1) -> bytes | None:
    """Returns the first `limit` bytes of `path`, all of it by default, when it is a plain file of
    its own. Returns `None` for anything else, including a link or a FIFO an agent planted."""
    stream = under(path.parent, path.name)
    if stream is None:
        return None
    with stream:
        return stream.read(limit)


def load(path: Path, default: Any = None) -> Any:
    """Reads JSON as `read` does, for a file an agent could have replaced. Returns `default` unless
    `path` is a plain file of its own."""
    found = contents(path)
    return default if found is None else json.loads(found)


def peek(path: Path, limit: int = -1) -> str | None:
    """Returns `contents` decoded as text, undecodable bytes replaced."""
    found = contents(path, limit)
    return None if found is None else found.decode(errors="replace")


@contextlib.contextmanager
def lock(path: Path, timeout: float = 0) -> Iterator[None]:
    """Holds an exclusive `flock` on `path` while the block runs, polling for up to `timeout`
    seconds. Raises `errors.Busy` when another process still holds it. The lock file is never
    removed, so every waiter locks the same inode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        until = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise errors.Busy(f"lock held: {path.name}") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            # The inode must remain stable while another process is waiting.
            fcntl.flock(handle, fcntl.LOCK_UN)


def remove_tree(path: Path) -> None:
    """Deletes a tree even where it is read-only, like the Nix store an agent sets up for itself.
    A link at `path` or below is removed, never followed."""
    try:
        folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        _remove(folder, path.name)
    finally:
        os.close(folder)


def _remove(folder: int, name: str) -> None:
    """Deletes `name` in the open `folder`, a tree, a file or a link, through descriptors, so a
    folder an agent swaps for a link leads nowhere else. Each folder of the tree moves up to its
    top before it is emptied, so the depth of the tree costs neither descriptors nor stack. What
    cannot be deleted stays."""
    if _unlinked(folder, name):
        return
    with contextlib.suppress(OSError), _opened(folder, name) as top:
        prefix, moves = f".{secrets.token_hex(8)}-", itertools.count()
        pending = os.listdir(top)
        while pending:
            entry = pending.pop()
            if _unlinked(top, entry):
                continue
            with contextlib.suppress(OSError):
                with _opened(top, entry) as inner:
                    for child in os.listdir(inner):
                        if _unlinked(inner, child):
                            continue
                        with contextlib.suppress(OSError):
                            # A folder moves only once it can be written.
                            with _opened(inner, child):
                                pass
                            moved = f"{prefix}{next(moves)}"
                            os.rename(child, moved, src_dir_fd=inner, dst_dir_fd=top)
                            pending.append(moved)
                os.rmdir(entry, dir_fd=top)
    with contextlib.suppress(OSError):
        os.rmdir(name, dir_fd=folder)


def _unlinked(folder: int, name: str) -> bool:
    """Deletes `name` in the open `folder` unless it is a folder, and returns whether it did."""
    try:
        os.unlink(name, dir_fd=folder)
    except OSError:
        return False
    return True


@contextlib.contextmanager
def _opened(folder: int, name: str) -> Iterator[int]:
    """Yields the folder `name` of the open `folder`, given back every permission of its owner."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        inner = os.open(name, flags, dir_fd=folder)
    except PermissionError:
        os.chmod(name, stat.S_IRWXU, dir_fd=folder, follow_symlinks=False)
        inner = os.open(name, flags, dir_fd=folder)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(inner, stat.S_IRWXU)
        yield inner
    finally:
        os.close(inner)


# The folder an agent session makes in its workspace for its own temporary files, such as the
# toolchains and dependencies it downloads.
AGENT_TEMP = ".tmp"
# The folders of a stage's inputs that each attempt copies, whose originals the run keeps.
COPIES = ("repo", "context", "instructions", "head")


def drop_temporary(attempt: Path) -> None:
    """Deletes the temporary folder an agent session made in `attempt`, which nothing reads once
    the session ends."""
    remove_tree(attempt / AGENT_TEMP)


def drop_copies(folder: Path) -> None:
    """Deletes the `COPIES` in `folder`. A link an agent planted in its place is not followed."""
    with contextlib.suppress(OSError), _top(folder) as top:
        for name in COPIES:
            _remove(top, name)


@contextlib.contextmanager
def _top(folder: Path) -> Iterator[int]:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def cap_total(
    folder: Path,
    limit: int = LEFT_LIMIT,
    *,
    records: Collection[str] = (),
    keep: Collection[str] = (*COPIES, AGENT_TEMP),
) -> list[str]:
    """Deletes the largest entries of `folder`, each whole, until the rest takes at most `limit`
    bytes of the disk, and returns their names. The entries `keep` names are not counted. Those
    `records` names stay unless they outgrew `EVIDENCE_LIMIT`, since a session may write there."""
    gone: list[str] = []
    with contextlib.suppress(OSError), _top(folder) as top:
        sizes = {name: _taken(top, name, limit) for name in os.listdir(top) if name not in keep}
        spared = {n for n in records if sizes.get(n, 0) <= EVIDENCE_LIMIT + _BLOCK}
        left = sum(sizes.values())
        for name in sorted(sizes.keys() - spared, key=lambda name: sizes[name], reverse=True):
            if left <= limit:
                break
            _remove(top, name)
            left -= sizes[name]
            gone.append(name)
    return gone


def _taken(folder: int, name: str, most: int) -> int:
    """Returns the bytes of the disk that `name` in the open `folder` takes, each name in it at
    least a block. The count stops past `most`, and a folder that cannot be read, or one deeper than
    `DEEPEST`, is past it."""
    try:
        found = os.lstat(name, dir_fd=folder)
    except OSError:
        return 0
    total = max(_BLOCK, found.st_blocks * 512)
    if not stat.S_ISDIR(found.st_mode):
        return total
    unread: list[OSError] = []
    deep = False
    for path, dirs, files, inner in os.fwalk(name, dir_fd=folder, onerror=unread.append):
        for entry in (*dirs, *files):
            with contextlib.suppress(OSError):
                total += max(_BLOCK, os.lstat(entry, dir_fd=inner).st_blocks * 512)
        deep = path.count(os.sep) >= DEEPEST and bool(dirs)
        if deep or unread or total > most:
            break
    return max(total, most + 1) if deep or unread else total


def drop_build_caches(root: Path) -> None:
    """Deletes cargo and private Nix build directories under `root`, which builds regenerate, and
    every folder more than `DEEPEST` below it. The walk holds each folder open, so a folder an
    agent swaps for a link leads nowhere else."""
    for _, dirs, _, folder, deepest in _walk(root):
        for name in list(dirs):
            if deepest or _build_cache(folder, name):
                _remove(folder, name)
                dirs.remove(name)


def _walk(root: Path) -> Iterator[tuple[Path, list[str], list[str], int, bool]]:
    """Yields what `os.fwalk` does, down to the folders `DEEPEST` below `root`, and whether the
    folder is one of those."""
    for current, dirs, files, folder in os.fwalk(root):
        deepest = len(Path(current).relative_to(root).parts) >= DEEPEST
        yield Path(current), dirs, files, folder, deepest
        if deepest:
            dirs.clear()


def _build_cache(folder: int, name: str) -> bool:
    try:
        inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
    except OSError:
        return False
    try:
        if _exists(inner, "CACHEDIR.TAG", stat.S_ISREG):
            return True
        return name == "nix" and all(_exists(inner, d, stat.S_ISDIR) for d in ("store", "var"))
    finally:
        os.close(inner)


def _exists(folder: int, name: str, kind: Callable[[int], bool]) -> bool:
    try:
        return kind(os.lstat(name, dir_fd=folder).st_mode)
    except OSError:
        return False


def cap_large_files(
    root: Path,
    limit: int = EVIDENCE_LIMIT,
    keep: tuple[str, ...] = (*COPIES, AGENT_TEMP),
) -> list[Path]:
    """Shrinks plain files over `limit` to their head and tail, or to their head alone where the
    disk has no room for the shorter file, leaving the `keep` folders under
    `root` alone, such as the session's temporary folder, which holds a Capsem VM's volume.
    A link or a hard link an agent planted is neither read nor written through."""
    capped: list[Path] = []

    def cut(size: int) -> bytes:
        return f"\n[... {size} bytes cut: output longer than {limit} bytes ...]\n".encode()

    for current, dirs, files, folder, _ in _walk(root):
        if current == root:
            dirs[:] = [d for d in dirs if d not in keep]
        for name in files:
            try:
                found = os.lstat(name, dir_fd=folder)
                if not stat.S_ISREG(found.st_mode) or found.st_size <= limit:
                    continue
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                descriptor = _own(os.open(name, flags, dir_fd=folder))
                with os.fdopen(descriptor, "rb") as source:
                    size = os.fstat(source.fileno()).st_size
                    # The marker with the whole size is no shorter than the one written, so the
                    # capped file fits the limit and the next sweep leaves it alone.
                    half = max(0, limit - len(cut(size))) // 2
                    head = source.read(half)
                    source.seek(size - half)
                    tail = source.read(half)
                try:
                    _replace_at(folder, name, head + cut(size - 2 * half) + tail)
                except OSError:
                    _truncate_at(folder, name, limit)
            except OSError:
                # A file that cannot be rewritten stays whole: the sweep that calls this must go on.
                continue
            capped.append(current / name)
    return capped


def _truncate_at(folder: int, name: str, size: int) -> None:
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(_own(os.open(name, flags, dir_fd=folder)), "wb") as stream:
        stream.truncate(size)


def _replace_at(folder: int, name: str, data: bytes) -> None:
    """Writes `data` as `name` in the open `folder`, whole or not at all."""
    temporary = f".{name}-{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, private(folder), dir_fd=folder)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=folder)
