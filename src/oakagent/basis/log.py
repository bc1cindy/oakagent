"""Progress lines on stderr."""

import contextlib
import sys
import time
import traceback


def info(message: str) -> None:
    """Writes `message` to stderr after the time in UTC and the `[oakagent]` prefix, flushed at
    once so a service journal keeps lines in order. The time is the only one a log file holds. A
    line a full disk refuses is lost, and the work goes on."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with contextlib.suppress(OSError):
        print(f"{now} [oakagent] {message}", file=sys.stderr, flush=True)


def crashed(message: str, error: BaseException) -> None:
    """Logs a bug caught where the work must go on: the message, then the traceback."""
    info(f"{message}: {type(error).__name__}: {error}")
    traceback.print_exception(error, file=sys.stderr)
