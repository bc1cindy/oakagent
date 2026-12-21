"""A log of every write oakagent sends to GitHub, each record carrying the hash of the one before.

Changing, removing or reordering a record breaks every hash after it, so `verify` finds where the
log was altered. The chain proves the log is whole only against someone who cannot rewrite the
whole file: whoever holds the home can recompute every hash, so the chain shows edits that were
not made with that care, and a copy kept elsewhere (or a hash published) pins it further. A record
names the request and holds a digest of its body, not the body, so a comment on a private
repository stays out of the log while a copy of it can still be matched to its record.

Past `ROTATE_BYTES` the log moves to `audit.jsonl.1`, replacing the part before, and the new file
starts with a record that carries `rotated`, the count of records before it since the first, and
as its `prev` the hash of the last of them. The chain goes on through that record, so a reader
that pinned the head at that count checks the link, and `verify` checks it against the part kept.
Without either, anyone could replace the whole file with one that starts with such a link, so the
log is then only `unverified`. The part moved is copied first and the new file replaces the old one
whole, so a crash leaves no moment without a link: a part kept beside a log that is missing, or
that starts with none, says records were lost.

A write cut short by a crash leaves a torn last line. The next append ends it and chains a record
that carries `torn` after the last whole record, so the log goes on. The torn line held a record no
hash can check, so `verify` lists it and the log is then only `unverified`.

A record the log cannot take waits in `audit.jsonl.pending`. A line cut short there goes into the
log as a torn line too, after `UNREADABLE`, so the record it held is not lost unseen.
"""

import collections
import contextlib
import datetime as dt
import hashlib
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, TypedDict

from oakagent.basis import disk, errors, log
from oakagent.basis.text import git_lines

# The `prev` of the first record.
GENESIS = "0" * 64
# The shape `audit --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
ROTATE_BYTES = 16 * 2**20
# What an unreadable pending line starts with in the log, so that no reader takes it for JSON.
UNREADABLE = "unreadable pending record: "

# How a rotation's link was checked: against the part kept, against a head the reader pinned, or
# not at all, the part before gone and nothing pinned.
Link = Literal["kept", "pinned", "missing"]
# `intact`: every record checks out back to the first or to a checked link; `broken`: one does
# not, or a pinned one is gone; `unverified`: every record kept checks out, but a torn or an
# unreadable pending line held one nothing can check, or a link to a part no longer kept was not
# checked, so the whole file may have been replaced.
State = Literal["intact", "broken", "unverified"]


class Rotated(TypedDict):
    """Where the log's current file links to the part before it: the count of `records` before
    its first record, the hash of the last of them, its first record's `prev`, and how that `link`
    was checked."""

    records: int
    head: str
    link: Link


class Verified(TypedDict):
    """The result of `verify`. `records` counts every record since the first, those rotated away
    included, and `broken_at` is a line of the current file. `head` is the hash of the last record
    that checked out, which a copy kept elsewhere can be compared against. `rotated` is the link
    to the part before, or None for a log never rotated. `intact` says no record kept fails, and
    `state` whether that proves the log whole. `pending` counts the records of writes that landed
    while the log could not take them, chained on the next write, and `unreadable` those of them a
    cut write left unreadable. `torn` lists the lines of the current file that held a record nothing
    can read, each followed by the record that closed it or at the end."""

    records: int
    intact: bool
    broken_at: int | None
    head: str
    rotated: Rotated | None
    state: State
    pending: int
    unreadable: int
    torn: list[int]


def digest(value: Any) -> str:
    """Returns the SHA-256 of `canonical(value)` in hex, so key order and spacing never change
    it. A lone surrogate, which a body may hold escaped, is hashed as it stands."""
    return hashlib.sha256(canonical(value).encode("utf-8", "surrogatepass")).hexdigest()


def canonical(value: Any) -> str:
    """Returns `value` as JSON with sorted keys and no spaces: the one form every hash is taken
    over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sealed(record: dict[str, Any], prev: str) -> dict[str, Any]:
    """Returns `record` chained after the record whose hash is `prev`."""
    body = record | {"prev": prev}
    return body | {"hash": digest(body)}


def append(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Appends `record`, timed and chained after the last record, under a lock: the tick and a fix
    run write to the same log. The records left `pending` go first, in the order they came. When
    it fails, the log is left as it was."""
    timed = _timed(record)
    with disk.lock(path.with_name(path.name + ".lock"), timeout=30):
        # Records left pending meanwhile go to a new file, taken on the next append.
        queued, taking = pending(path), taken(path)
        if queued.is_file() and not taking.exists():
            with _keeping(path):
                os.replace(queued, taking)
        waiting = _waiting(path, taking)
        if path.is_file() and path.stat().st_size >= ROTATE_BYTES:
            rotate(path)
        prev, end = last_hash(path), _end(path)
        text = "\n" if end else ""

        def chain(record: dict[str, Any]) -> dict[str, Any]:
            nonlocal prev, text
            entry = sealed(record, prev)
            prev, text = entry["hash"], text + canonical(entry) + "\n"
            return entry

        torn = {"at": timed["at"], "torn": True}
        if end and _record(end) is None:
            chain(torn)
        for earlier in waiting:
            if isinstance(earlier, str):
                text += UNREADABLE + earlier + "\n"
                chain(torn)
            else:
                chain(earlier)
        entry = chain(timed)
        if end or any(isinstance(line, str) for line in waiting):
            # Cut short, this would leave a torn line that no record closes.
            path.touch()
            mode = stat.S_IMODE(path.stat().st_mode)
            disk.replace(path, path.read_bytes() + text.encode(), mode=mode)
        else:
            _add(path, text.encode())
        taking.unlink(missing_ok=True)
    return entry


def _timed(record: dict[str, Any]) -> dict[str, Any]:
    return {"at": dt.datetime.now(dt.UTC).isoformat()} | record


def _add(path: Path, data: bytes) -> None:
    """Appends `data` to `path`, whole or not at all unless the process is killed."""
    with path.open("ab", buffering=0) as handle:
        end = handle.tell()
        try:
            while data:
                data = data[handle.write(data) :]
            os.fsync(handle.fileno())
        except BaseException:
            with contextlib.suppress(OSError):
                handle.truncate(end)
            raise


def _record(line: str) -> dict[str, Any] | None:
    """Returns the record on `line`, or None when it holds none."""
    try:
        found = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) else None


def _waiting(path: Path, *files: Path) -> list[dict[str, Any] | str]:
    """Returns the records in the pending `files` that the log does not hold, and the text of each
    line that holds none. An append killed before it removed the file it took leaves records there
    that it chained, and the time each carries tells them apart. A line with no record carries
    none, so it is given again rather than lost."""
    lines = [line for file in files if file.is_file() for line in git_lines(file.read_bytes())]
    if not lines:
        return []
    chained = collections.Counter(
        canonical({k: v for k, v in entry.items() if k not in ("prev", "hash")})
        for part in (older(path), path)
        if part.is_file()
        for line in git_lines(part.read_bytes())
        if (entry := _record(line)) is not None
    )
    found: list[dict[str, Any] | str] = []
    for line in lines:
        record = _record(line)
        if record is not None and chained[canonical(record)]:
            chained[canonical(record)] -= 1
        else:
            found.append(line if record is None else record)
    return found


def pending(path: Path) -> Path:
    """Returns where the records wait that the log could not take."""
    return path.with_name(path.name + ".pending")


def taken(path: Path) -> Path:
    """Returns where the pending records move while an append chains them."""
    return path.with_name(path.name + ".pending.taken")


def _keeping(path: Path) -> contextlib.AbstractContextManager[None]:
    """Holds the lock of the pending file, so no record is added to it once an append took it. It
    is not the log's lock, which a record waits on before it is left pending."""
    return disk.lock(path.with_name(path.name + ".pending.lock"), timeout=30)


def keep(path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
    """Appends `record` of a write that landed, or when the log cannot take it, leaves it timed in
    `pending` for the next append, so the record is not lost. Returns the chained record, or None
    while it waits. A stop during the append leaves the record pending before it goes on. Raises
    `OSError` or `errors.Error` only when neither can be written."""
    timed = _timed(record)
    try:
        return append(path, timed)
    except BaseException as error:
        with _keeping(path):
            disk.append(pending(path), timed)
        if not isinstance(error, OSError | errors.Error):
            raise
        log.info(f"audit record left pending: {error}")
        return None


def older(path: Path) -> Path:
    """Returns the part the log rotates into; a second rotation replaces it."""
    return path.with_name(path.name + ".1")


def rotate(path: Path) -> None:
    """Copies the log to `older`, and replaces it with a record that links to the part copied: its
    `rotated` counts the records before it, and its `prev` is the hash of the last of them. A
    crash between the two leaves the log whole, for the next append to rotate. The caller holds
    the log's lock."""
    data = path.read_bytes()
    lines = git_lines(data)
    base = (_record(lines[0]) or {}).get("rotated", 0)
    head = last_hash(path)
    mode = stat.S_IMODE(path.stat().st_mode)
    disk.replace(older(path), data, mode=mode)
    link = sealed(_timed({"rotated": base + len(lines)}), head)
    disk.replace(path, (canonical(link) + "\n").encode(), mode=mode)


def _tail(path: Path) -> list[str]:
    """Returns the last lines of the log, the last of them what follows the last newline."""
    if not path.is_file():
        return [""]
    with path.open("rb") as handle:
        handle.seek(max(0, handle.seek(0, 2) - 65536))
        return handle.read().decode("utf-8", "replace").split("\n")


def _end(path: Path) -> str:
    """Returns the log's last line when it has no newline: a write cut short, of a whole record
    when only the newline is missing. Returns "" otherwise."""
    return _tail(path)[-1]


def last_hash(path: Path) -> str:
    """Returns the hash of the last whole record, read from the end of the file, or `GENESIS` when
    there is none. A torn last line is passed over; any other line that is no record raises
    `errors.Error`, since chaining past it would hide where the log was altered."""
    *lines, end = _tail(path)
    if _record(end) is not None:
        lines.append(end)
    if not lines:
        return GENESIS
    try:
        return json.loads(lines[-1])["hash"]
    except (ValueError, KeyError, TypeError) as error:
        raise errors.Error(f"the audit log's last line is no record: {error}") from error


def _joined(
    path: Path,
    pins: Mapping[int, str],
    base: int,
    end: tuple[int, str],
    rotated: Rotated | None,
) -> State | None:
    """Returns the state the start of the log at `path` leaves it in, or None when the part kept
    before it breaks it, and records in `rotated` how its link was checked. `end` is the log's
    count of records and head."""
    if older(path).is_file():
        before = verify(older(path), {k: v for k, v in pins.items() if k <= base})
        found = (before["records"], before["head"])
        # A rotation cut short leaves the part before as a copy of the log.
        if found != end:
            if not rotated or not before["intact"] or found != (base, rotated["head"]):
                return None
            rotated["link"] = "kept"
            return before["state"]
    if rotated and pins.get(base) == rotated["head"]:
        rotated["link"] = "pinned"
    elif rotated:
        return "unverified"
    return "intact"


def verify(path: Path, pins: Mapping[int, str] | None = None) -> Verified:
    """Checks every record's hash and its link to the record before. `broken_at` is the 1-based
    line of the first record that fails, `None` when the log is intact. A part kept beside a log
    that starts with no link breaks it at its first line. `pins` maps a count of
    records since the first to the hash of the last of them, as a copy kept elsewhere holds it;
    the record at a pinned count must have that hash. A current file that starts with a rotation's
    link starts the chain there; when the part before is kept, it must end at that link, or the
    first line is broken; when it is not, a pin at that count checks the link, and without one the
    log is `unverified`. A pin past the last record says records were cut from the end, so the
    log is broken at the first line missing. A torn line leaves the hash of the record before it as
    the head, so a pin at its count must have that one. An unreadable pending line leaves the log
    `unverified`, as the torn line it becomes will."""
    pins = pins or {}
    prev, count, base, rotated = GENESIS, 0, 0, None
    torn: list[int] = []
    cut: int | None = None
    waiting = _waiting(path, taken(path), pending(path))
    unreadable = sum(isinstance(line, str) for line in waiting)

    def broken(line: int, records: int | None = None) -> Verified:
        return Verified(
            records=base + line if records is None else records,
            intact=False,
            broken_at=line,
            head=prev,
            rotated=rotated,
            state="broken",
            pending=len(waiting),
            unreadable=unreadable,
            torn=torn,
        )

    data = path.read_bytes() if path.is_file() else b""
    for count, line in enumerate(git_lines(data), 1):
        try:
            entry = json.loads(line)
        except ValueError:
            if cut is not None:
                return broken(cut)
            if pins.get(base + count, prev) != prev:
                return broken(count)
            cut = count
            continue
        try:
            claimed = entry.pop("hash")
        except (KeyError, AttributeError, TypeError):
            return broken(count)
        if cut is not None:
            if entry.get("torn") is not True:
                return broken(cut)
            torn.append(cut)
            cut = None
        if count == 1 and isinstance(entry.get("rotated"), int):
            base, prev = entry["rotated"], str(entry.get("prev"))
            rotated = Rotated(records=base, head=prev, link="missing")
            if pins.get(base, prev) != prev:
                return broken(1)
        if entry.get("prev") != prev or digest(entry) != claimed:
            return broken(count)
        prev = claimed
        if pins.get(base + count, claimed) != claimed:
            return broken(count)
    if cut is not None:
        # A last line still waits for the append that closes it only while it has no newline.
        if data.endswith(b"\n"):
            return broken(cut)
        torn.append(cut)
    if any(pinned > base + count for pinned in pins):
        return broken(count + 1, base + count)
    joined = _joined(path, pins, base, (base + count, prev), rotated)
    if joined is None:
        prev = rotated["head"] if rotated else prev
        return broken(1, None if rotated else count)
    return Verified(
        records=base + count,
        intact=True,
        broken_at=None,
        head=prev,
        rotated=rotated,
        state="unverified" if torn or unreadable else joined,
        pending=len(waiting),
        unreadable=unreadable,
        torn=torn,
    )


def text(path: Path) -> str:
    """Returns the log as written, for a reader that checks the chain itself. An absent log reads
    as empty."""
    return path.read_bytes().decode("utf-8", "replace") if path.is_file() else ""


def write(method: str, path: str, data: Any, outcome: str) -> dict[str, Any]:
    """Returns the record of a GitHub write: the request, a digest of its body and how it ended."""
    return {
        "method": method,
        "path": path,
        "body": None if data is None else digest(data),
        "outcome": outcome,
    }


def summary(found: Verified) -> str:
    """Returns the one-line report `oakagent audit` prints."""
    match found["state"]:
        case "broken":
            state = f"broken at line {found['broken_at']}"
        case "unverified" if found["rotated"] and found["rotated"]["link"] == "missing":
            state = "rotated, predecessor not kept: not verified"
        case "unverified":
            state = "not verified"
        case _:
            state = "intact"
    waiting = f", {found['pending']} pending" if found["pending"] else ""
    if found["unreadable"]:
        waiting += f" ({found['unreadable']} unreadable)"
    cut = f", torn at line {', '.join(map(str, found['torn']))}" if found["torn"] else ""
    return f"audit log: {found['records']} records, {state}{cut}, head {found['head']}{waiting}"
