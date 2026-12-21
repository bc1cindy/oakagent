"""The plan a runner gives the harness for running one test."""

import dataclasses
import os
import stat
from collections.abc import Callable
from pathlib import Path

# The most of a report the harness reads; a test's own output can make one large.
REPORT_BYTES = 4 * 1024**2


def nothing(path: Path) -> list[str]:
    """Returns no arguments, for a runner whose verdict comes from its output rather than a report
    file."""
    return []


def report(path: Path) -> str | None:
    """Returns the report the run wrote, or None when it wrote none, or a link, a pipe or a file
    too large in its place. The checks run on the opened file, so nothing can swap it between
    check and read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as opened:
        found = os.fstat(opened.fileno())
        if not stat.S_ISREG(found.st_mode) or found.st_size > REPORT_BYTES:
            return None
        return opened.read(REPORT_BYTES).decode(errors="replace")


@dataclasses.dataclass(frozen=True)
class Plan:
    """The harness's instructions for running one test.

    Every command in `steps` must succeed first, such as installing the lockfile's pinned
    dependencies. A `listing` builds the test, and `pick` takes from its output the one test it
    selects, or None when it selects none or several. A listing that exits with a code in
    `unlisted` selected nothing. `run` gives the command for that test, and `reported` the
    arguments naming where it writes its report. `result` reads the run's exit status, output and
    report, and returns True for a pass, False for a failure, and None when the test ran to
    neither, as a skipped test does. The exit status must agree: 0 for a pass, a code in `failed`
    for a failure. `fence` is the language the posted test is shown in."""

    test: str
    run: Callable[[str], list[str]]
    result: Callable[[str, int, str, Path], bool | None]
    fence: str
    reported: Callable[[Path], list[str]] = nothing
    steps: tuple[tuple[str, ...], ...] = ()
    listing: tuple[str, ...] | None = None
    pick: Callable[[str], str | None] = lambda listed: None
    unlisted: frozenset[int] = frozenset()
    failed: frozenset[int] = frozenset({1})
