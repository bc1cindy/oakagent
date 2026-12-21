"""The state interface every module uses, and its backend on disk."""

import contextlib
import copy
import json
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol

from oakagent.basis import disk, errors, text

LOCK_WAIT = 10.0


class Document(Protocol):
    """One JSON value under a name in the store, changed only whole."""

    def read(self, default: Any) -> Any:
        """Returns the stored value, or `default` when nothing was saved. It takes no lock, so it
        sees the last completed save."""
        ...

    def mutate(self, default: Any) -> AbstractContextManager[Any]:
        """Yields the stored value for a locked read-modify-write. Nothing is saved if the block
        raises."""
        ...


class Log(Protocol):
    """An append-only sequence of JSON records under a name in the store."""

    def append(self, record: Mapping[str, Any]) -> None:
        """Adds `record` as one line, written whole, so concurrent writers never interleave."""
        ...

    def records(self) -> Iterator[dict]:
        """Yields the records in the order they were appended."""
        ...


class Store(Protocol):
    """The state every module keeps between runs. Names are relative paths, and one that is
    absolute or climbs out with `..` raises `errors.Error`."""

    root: Path

    def document(self, name: str) -> Document:
        """Returns a handle to the document `name`. Nothing is read or created until it is used."""
        ...

    def log(self, name: str) -> Log:
        """Returns a handle to the log `name`. Nothing is read or created until it is used."""
        ...

    def workdir(self, kind: str) -> Path:
        """Creates and returns a new directory that no other caller is given."""
        ...

    def lock(self, name: str, timeout: float = 0) -> AbstractContextManager[None]:
        """Holds the exclusive lock `name` across processes for the block. It raises `errors.Busy`
        when the lock is still held after `timeout` seconds."""
        ...


def uuid7() -> str:
    """Returns a random UUIDv7 as 32 hex digits. Its leading millisecond timestamp makes names
    created later sort later, so run folders list in creation order."""
    millis = int(time.time() * 1000) & (2**48 - 1)
    rand = int.from_bytes(os.urandom(10), "big")
    value = millis << 80 | 0x7 << 76 | (rand >> 68) << 64 | 0b10 << 62 | (rand & (2**62 - 1))
    return f"{value:032x}"


def _checked(name: str) -> str:
    if name.startswith("/") or ".." in Path(name).parts:
        raise errors.Error(f"invalid store name: {name}")
    return name


class DiskDocument:
    """A `Document` kept as `<name>.json` under the store's root, replaced atomically on each
    save."""

    def __init__(self, store: "Disk", name: str):
        self.store = store
        self.name = _checked(name)
        self.path = store.root / f"{name}.json"

    def read(self, default: Any) -> Any:
        return disk.read(self.path, default)

    @contextlib.contextmanager
    def mutate(self, default: Any) -> Iterator[Any]:
        with self.store.lock(self.name, timeout=LOCK_WAIT):
            value = copy.deepcopy(disk.read(self.path, default))
            yield value
            disk.write(self.path, value)


class DiskLog:
    """A `Log` kept as one JSON line per record. A link at its path is refused, never followed."""

    def __init__(self, path: Path):
        self.path = path

    def append(self, record: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        disk.append(self.path, record)

    def records(self) -> Iterator[dict]:
        """Yields each record. A line a crash cut short, or any other line that is not a record, is
        skipped."""
        try:
            lines = text.git_lines(self.path.read_bytes())
        except FileNotFoundError:
            return
        for line in lines:
            try:
                record = json.loads(line) if line.strip() else None
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


class Disk:
    """The `Store` backed by files under `root`. Its locks are `flock`s on files under
    `root/locks`, so they serialize processes on the same host only."""

    def __init__(self, root: Path):
        self.root = root

    def document(self, name: str) -> DiskDocument:
        return DiskDocument(self, name)

    def log(self, name: str) -> DiskLog:
        return DiskLog(self.root / f"{_checked(name)}.jsonl")

    def workdir(self, kind: str) -> Path:
        path = self.root / _checked(kind) / uuid7()
        path.mkdir(parents=True)
        return path

    def lock(self, name: str, timeout: float = 0) -> AbstractContextManager[None]:
        return disk.lock(self.root / "locks" / _checked(name), timeout)
