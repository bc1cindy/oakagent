import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk
from oakagent.runtimes import merged

SINCE = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    ("outcome", "verdict", "fate"),
    [
        ("resolved", "fixed", "fixed"),
        ("pushback", "fixed", "fixed"),
        ("pushback", "present", "declined"),
        ("pushback", "inconclusive", "declined"),
        ("resolved", "present", "present"),
        ("ack", "inconclusive", "unsure"),
        ("resolved", "failed", "unread"),
        ("resolved", None, "unread"),
    ],
)
def test_the_merged_code_decides_before_any_word(outcome: str, verdict: str | None, fate: str):
    reading = verdict and {"verdict": verdict}
    assert merged.fate({"outcome": outcome}, reading or None) == fate


def test_every_comment_is_counted_once_with_its_link(tmp_path: Path):
    def label(pull: int, landed: bool, **more: Any) -> dict[str, Any]:
        body = "**It overflows**\n\nmore"
        comment = {"body": body, "url": f"u{pull}", "created_at": "2026-12-10T00:00:00Z"}
        return {"comment": comment, "outcome": "ack", "settled": {"merged": landed}} | more

    labels = {
        "acme/widget#1:c1": label(1, True),
        "acme/widget#1:c2": label(1, True),
        "acme/widget#2:c3": label(2, False),
        "acme/widget#3:c4": label(3, True, deleted=True),
    }
    disk.write(tmp_path / "state/eval/auto-labels.json", labels)
    reading = {"verdict": "fixed", "evidence": "a.rs:1", "commit": "m"}
    disk.write(tmp_path / "state/eval/landed.json", {"acme/widget#1:c1": reading})
    found = merged.summed(tmp_path, SINCE, None)
    assert (found["pulls"], found["comments"], found["elsewhere"]) == (1, 2, 1)
    assert {f["fate"]: f["count"] for f in found["fates"]} == {"fixed": 1, "unread": 1}
    assert found["fates"][0]["comments"] == [
        {"title": "It overflows", "url": "u1", "evidence": "a.rs:1", "commit": "m"}
    ]
