"""Wall-clock timestamps and run deadlines."""

import datetime as dt
import threading
import time

from oakagent.basis import errors


def parse(value: str) -> dt.datetime:
    """Parses an ISO 8601 time, such as GitHub's with a trailing `Z` or one `now` returns. A time
    without a zone is taken as UTC, the zone of every time oakagent writes and GitHub sends."""
    moment = dt.datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.UTC)


# The longest wait before another try, in seconds.
SLOWEST = 24 * 3600


def backoff(failures: int, interval: int) -> dt.timedelta:
    """Returns the wait after the last of `failures` failed tries: `interval` seconds after the
    first, fourfold with each one more, up to a day."""
    return dt.timedelta(seconds=min(interval * 4 ** (failures - 1), SLOWEST))


def now() -> str:
    """Returns the UTC time in ISO 8601 to the second, the form every ledger timestamp takes."""
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class Deadline:
    """An end on the monotonic clock and the run's stop, shared by every later deadline."""

    __slots__ = ("_end", "_stop")

    def __init__(self, seconds: float, *, stop: threading.Event | None = None):
        self._end = time.monotonic() + seconds
        self._stop = stop or threading.Event()

    @property
    def end(self) -> float:
        """The deadline as a `time.monotonic` reading, comparable only within this process."""
        return self._end

    @property
    def stop(self) -> threading.Event:
        """The event that ends the run early; setting it stops every deadline derived from this
        one."""
        return self._stop

    @property
    def stopped(self) -> bool:
        """Whether `stop` is set. Time left does not matter."""
        return self._stop.is_set()

    def until(self, end: float) -> "Deadline":
        """Returns a deadline at the monotonic time `end` that shares this one's `stop`. A later
        `end` is not clamped, so the caller picks the earlier of the two."""
        return Deadline(end - time.monotonic(), stop=self._stop)

    def remaining(self) -> float:
        """Returns the seconds left, for a step that must abort once the run is over.

        Raises `errors.Expired` when `stop` is set or the deadline has passed.
        """
        if self.stopped:
            raise errors.Expired("the run was stopped")
        remaining = self.left()
        if remaining <= 0:
            raise errors.Expired("run deadline exceeded")
        return remaining

    def left(self) -> float:
        """Returns the seconds until the deadline, zero once it has passed. Unlike `remaining`, it
        never raises, so it serves scheduling, not aborts."""
        return max(0.0, self._end - time.monotonic())
