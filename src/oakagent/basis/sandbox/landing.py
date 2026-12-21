"""What a VM session's results bring back to the host, and the check of each before it lands.

The guest writes the results, so nothing in them is trusted: only folders and plain files of
their own land, no link is followed on either side, and the limits below hold whatever the guest
sends.
"""

import contextlib
import dataclasses
import os
import shutil
import stat
from collections.abc import Sequence
from pathlib import Path

from oakagent.basis import disk, log

# The largest file, the most bytes in all and the most files and folders a session's results
# bring back.
FILE_LIMIT = 256 * 2**20
RESULTS_LIMIT = 2**30
ENTRY_LIMIT = 100_000


def layers(work: Path, writable: Sequence[Path]) -> list[Path]:
    """Returns the resolved folders the guest lays a writable layer over: `work` and each
    writable path, without one that lies inside another."""
    found = sorted({p.resolve() for p in (work, *writable)}, key=lambda p: (len(p.parts), p))
    outer: list[Path] = []
    for path in found:
        if not any(path.is_relative_to(other) for other in outer):
            outer.append(path)
    return outer


@dataclasses.dataclass
class _Budget:
    """What results may still land: bytes in all and files and folders."""

    size: int
    entries: int


def install(
    results: Path,
    keep: Sequence[Path],
    limit: int = RESULTS_LIMIT,
    entries: int = ENTRY_LIMIT,
    *,
    deleted: Sequence[tuple[int, Sequence[str]]] = (),
) -> None:
    """Puts what the guest left in `results`, one entry named for each index of `keep`, at
    those paths. Only folders and plain files of their own land, no link is followed on either
    side, build caches, temporary folders and folders more than `disk.DEEPEST` deep are dropped,
    which bounds the recursion of `_land`, no file over `FILE_LIMIT` lands, and
    nothing lands past `limit` bytes or `entries` files and folders in all. The guest writes
    the folder that holds `results`, so a `results` it replaced with a link lands nothing: the
    link would name a folder of the host.

    Each of `deleted`, the names below a kept folder the session deleted, is deleted first,
    but only when every result fits within the limits with the deleted names counted as
    entries (`_fits`): the session may have moved a result that does not fit from one of
    those names."""
    try:
        whole = stat.S_ISDIR(os.lstat(results).st_mode)
    except OSError:
        whole = False
    if not whole:
        log.info("the sandbox left no results folder of its own; nothing lands")
        return
    for index in range(len(keep)):
        source = results / str(index)
        if source.is_dir() and not source.is_symlink():
            disk.drop_build_caches(source)
            disk.drop_temporary(source)
    if deleted:
        if _fits(results, len(keep), limit, entries - len(deleted)):
            for index, names in deleted:
                _delete(keep[index], names)
        else:
            log.info("the results do not fit; nothing the session deleted is deleted")
    left = _Budget(limit, entries)
    for index, target in enumerate(keep):
        source = results / str(index)
        try:
            found = os.lstat(source)
        except OSError:
            continue
        try:
            folder = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            _land(source, found, folder, target.name, left)
        finally:
            os.close(folder)


def _fits(results: Path, count: int, limit: int, entries: int) -> bool:
    """Whether every entry of `results` for the first `count` kept paths lands (`_land`) within
    `limit` bytes and `entries` files and folders, with no file over `FILE_LIMIT`."""
    size = seen = 0
    pending = [results / str(index) for index in range(count)]
    while pending:
        path = pending.pop()
        try:
            found = os.lstat(path)
        except OSError:
            continue
        seen += 1
        if stat.S_ISDIR(found.st_mode):
            try:
                pending.extend(path / name for name in os.listdir(path))
            except OSError:
                return False
        elif stat.S_ISREG(found.st_mode) and found.st_nlink == 1:
            if found.st_size > FILE_LIMIT:
                return False
            size += found.st_size
    return seen <= entries and size <= limit


def _delete(target: Path, names: Sequence[str]) -> None:
    """Deletes the entry `names` below the folder `target`, reached through no link: a link on
    the way, or at `target`, leaves it."""
    try:
        folder = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        for name in names[:-1]:
            inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        last = names[-1]
        if stat.S_ISDIR(os.stat(last, dir_fd=folder, follow_symlinks=False).st_mode):
            shutil.rmtree(last, dir_fd=folder)
        else:
            os.unlink(last, dir_fd=folder)
    except OSError as e:
        log.info(f"a name the session deleted stays: {'/'.join(names)}: {e.strerror}")
    finally:
        os.close(folder)


def _land(source: Path, found: os.stat_result, folder: int, name: str, left: _Budget) -> None:
    """Lands `source` as `name` in the open `folder`."""
    if left.entries <= 0:
        log.info(f"session results over {ENTRY_LIMIT} files and folders; {name} dropped")
        return
    left.entries -= 1
    if stat.S_ISREG(found.st_mode) and found.st_nlink == 1:
        _put(source, folder, name, left)
        return
    if not stat.S_ISDIR(found.st_mode):
        log.info(f"a session result is neither a folder nor a plain file: {source.name}")
        return
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o755, dir_fd=folder)
    try:
        inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
    except OSError:
        log.info(f"a session result lands on no folder: {name}")
        return
    try:
        with os.scandir(source) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                _land(Path(entry.path), entry.stat(follow_symlinks=False), inner, entry.name, left)
    finally:
        os.close(inner)


def _put(source: Path, folder: int, name: str, left: _Budget) -> None:
    """Copies the plain file `source` to `name` in `folder`, replacing a file but never a folder
    or what a link there points to."""
    reader = disk.under(source.parent, source.name)
    if reader is None:
        return
    with reader:
        found = os.fstat(reader.fileno())
        if found.st_size > FILE_LIMIT:
            log.info(f"a session result over {FILE_LIMIT} bytes; {name} dropped")
            return
        if found.st_size > left.size:
            log.info(f"session results over {RESULTS_LIMIT} bytes; {name} dropped")
            return
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            pass
        except OSError:
            return
        mode = 0o755 if found.st_mode & stat.S_IXUSR else 0o644
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            descriptor = os.open(name, flags, mode, dir_fd=folder)
        except OSError:
            return
        with os.fdopen(descriptor, "wb") as writer:
            shutil.copyfileobj(reader, writer)
        left.size -= found.st_size
