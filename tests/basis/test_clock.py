import datetime as dt

import pytest

from oakagent.basis import clock, errors


def test_deadline_expired():
    deadline = clock.Deadline(0)
    with pytest.raises(errors.Expired):
        deadline.remaining()
    assert deadline.left() <= 0


def test_deadline_open():
    assert clock.Deadline(60).remaining() > 0


def test_a_later_deadline_shares_the_stop():
    deadline = clock.Deadline(60)
    later = deadline.until(deadline.end + 10)
    assert later.end == pytest.approx(deadline.end + 10) and later.stop is deadline.stop


def test_a_stopped_deadline_is_expired():
    deadline = clock.Deadline(60)
    deadline.stop.set()
    with pytest.raises(errors.Expired, match="stopped"):
        deadline.remaining()


def test_a_deadline_cannot_be_moved():
    with pytest.raises(AttributeError):
        setattr(clock.Deadline(60), "end", 0)  # noqa: B010


def test_now_is_utc_seconds():
    assert clock.now().endswith("+00:00")
    assert "." not in clock.now()


def test_parse_reads_github_and_own_times_as_the_same_moment():
    utc = dt.datetime(2026, 12, 20, 9, 30, tzinfo=dt.UTC)
    assert clock.parse("2026-12-20T09:30:00Z") == utc
    assert clock.parse("2026-12-20T09:30:00+00:00") == utc
    assert clock.parse("2026-12-20T09:30:00") == utc
    assert clock.parse(clock.now()).tzinfo is not None
