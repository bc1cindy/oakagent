"""The end of the home's own logs, for `oakagent logs`.

oakagent writes its progress to standard error and the service around it decides where that
goes: the systemd unit `service install` writes appends it to `daemon.log` in the home. `logs`
reads every `*.log` file at the top of the home.
"""

from pathlib import Path
from typing import TypedDict

SCHEMA_VERSION = 1
CHUNK = 65536
# How far back a tail reads, and how much of one line it keeps: a log with no line ends in sight
# does not make a reader hold all of it.
MOST_BYTES = 8 * 2**20
LINE = 4096


class Tail(TypedDict):
    """The last lines of one log file. `logs --json` prints the tails with `schema_version` set to
    `SCHEMA_VERSION`."""

    name: str
    lines: list[str]


def tails(home: Path, count: int) -> list[Tail]:
    """Returns the last `count` lines of each log file at the top of the home, sorted by name."""
    return [
        Tail(name=path.name, lines=tail(path, count))
        for path in sorted(home.glob("*.log"))
        if path.is_file()
    ]


def tail(path: Path, count: int) -> list[str]:
    """Returns the last `count` whole lines of `path`. Bytes that do not decode are replaced and
    control characters become spaces, so each line prints safely to a terminal."""
    with path.open("rb") as handle:
        end = handle.seek(0, 2)
        read = b""
        while end and read.count(b"\n") <= count and len(read) < MOST_BYTES:
            start = max(0, end - CHUNK)
            handle.seek(start)
            read = handle.read(end - start) + read
            end = start
    lines = read.splitlines()[1 if end else 0 :][-count:]
    return [clean(line.decode(errors="replace")[:LINE]) for line in lines]


def clean(text: str) -> str:
    """Replaces each character Python does not count as printable, except a tab, with a space, so
    log text cannot move a terminal's cursor or change its state."""
    return "".join(c if c.isprintable() or c == "\t" else " " for c in text)


def summary(found: list[Tail]) -> str:
    """Formats the tails for a person, each under a header naming its file."""
    if not found:
        return "no log files in the home"
    return "\n".join(f"== {t['name']} ==\n" + "\n".join(t["lines"]) for t in found)
