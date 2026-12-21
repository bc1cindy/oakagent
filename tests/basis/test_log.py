import re

import pytest

from oakagent.basis import log


def test_each_line_starts_with_the_time_in_utc(capsys: pytest.CaptureFixture[str]) -> None:
    """A log file holds no other time, and a reader such as the dashboard tells an old error from
    a new one by it."""
    log.info("hello")
    [line] = capsys.readouterr().err.splitlines()
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \[oakagent\] hello", line), line
