"""An audit log as writes, kills and full disks leave it, drawn from a seed."""

import random
from pathlib import Path
from unittest import mock

from oakagent.basis import audit, errors


class Killed(BaseException):
    """The process ended here."""


def live(log: Path, seed: int, writes: int = 12) -> list[str]:
    """Sends `writes` to `log`, some of them cut short, and returns the paths of those whose
    record was written whole, in the log or beside it."""
    draw, whole, add = random.Random(seed), [], audit._add

    def cut(path: Path, data: bytes) -> None:
        add(path, data[: draw.randrange(len(data) + 1)])
        raise Killed

    for n in range(writes):
        path = f"/repos/é/{seed}/{n}"
        record = audit.write("POST", path, {"n": n}, "sent")
        match draw.choice(["sent", "sent", "sent", "busy", "cut pending", "cut", "unremoved"]):
            case "sent":
                audit.keep(log, record)
            case "busy":
                left(log, record)
            case "cut pending":
                left(log, record)
                data = audit.pending(log).read_bytes()
                last = data[:-1].rfind(b"\n") + 1
                audit.pending(log).write_bytes(data[: draw.randrange(last + 1, len(data) - 1)])
                continue
            case kind:
                target = (audit, "_add", cut) if kind == "cut" else (Path, "unlink", Killed)
                try:
                    with mock.patch.object(target[0], target[1], side_effect=target[2]):
                        audit.append(log, record)
                except (Killed, errors.Error):
                    if path not in paths(log):
                        continue
        whole.append(path)
    return whole


def left(log: Path, record: dict) -> None:
    """Leaves `record` pending, as while another process holds the log."""
    with mock.patch.object(audit, "append", side_effect=errors.Busy("held")):
        assert audit.keep(log, record) is None


def paths(log: Path) -> list[str]:
    """Returns the path of each write in both parts of `log`, the oldest first."""
    before, current = audit.text(audit.older(log)), audit.text(log)
    # A rotation cut short leaves the part before as a copy of the log.
    lines = ("" if before == current else before).split("\n") + current.split("\n")
    records = [found for line in lines if (found := audit._record(line)) is not None]
    return [record["path"] for record in records if "path" in record]
