import datetime as dt
import json
from pathlib import Path

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk
from oakagent.runtimes import operation

NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.UTC)


def feed(home: Path, *found: dict) -> None:
    """Writes `found` as the events feed, numbered in order."""
    lines = [json.dumps({"seq": n} | event) for n, event in enumerate(found, 1)]
    (home / "state").mkdir(parents=True, exist_ok=True)
    (home / "state/events.jsonl").write_text("".join(line + "\n" for line in lines))


def ended(at: str, outcome: str, secs: float, queued: float = 0.0, stage: str = "review-commit"):
    return {
        "at": at,
        "kind": "stage-ended",
        "stage": stage,
        "model": "model-a",
        "repo": "acme/widget",
        "attempt": 1,
        "run": "runs/acme-widget-pr1/r1/stages/x/attempt-1",
        "outcome": outcome,
        "secs": secs,
        "queued_secs": queued,
    }


def test_each_stage_counts_its_attempts_by_outcome_with_their_times(tmp_path: Path) -> None:
    feed(
        tmp_path,
        ended("2026-12-01T00:00:00+00:00", "ok", 999),
        ended("2026-12-17T01:00:00+00:00", "ok", 100, 10),
        ended("2026-12-17T02:00:00+00:00", "ok", 300, 30),
        ended("2026-12-17T03:00:00+00:00", "ok", 200, 20),
        ended("2026-12-17T04:00:00+00:00", "failed", 3600, 40),
        ended("2026-12-17T05:00:00+00:00", "cut", 1, 50),
        ended("2026-12-17T06:00:00+00:00", "ok", 12, stage="review-entry"),
    )

    found = operation.operation(tmp_path, days=7, now=NOW)

    assert found["since"] == "2026-12-11T12:00:00+00:00"
    assert found["oldest"] == "2026-12-01T00:00:00+00:00"
    commit, entry = found["stages"]
    assert commit == {
        "stage": "review-commit",
        "attempts": 5,
        "outcomes": {"ok": 3, "failed": 1, "cut": 1},
        "ok_secs": {"p50": 200, "p90": 300, "max": 300},
        "queued_secs": {"p50": 30, "p90": 50, "max": 50},
        "models": {"model-a": 5},
        "billed": 0,
        "tokens": None,
    }
    assert entry["stage"] == "review-entry" and entry["attempts"] == 1


def used(home: Path, part: str, *found: dict) -> None:
    """Writes `found` as one part of the context-usage log."""
    path = home / "state/eval" / part
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in found))


def test_each_stage_sums_the_tokens_its_attempts_billed(tmp_path: Path) -> None:
    feed(
        tmp_path,
        ended("2026-12-17T01:00:00+00:00", "ok", 100),
        ended("2026-12-17T02:00:00+00:00", "ok", 12, stage="review-entry"),
    )
    used(
        tmp_path,
        "context-usage.1.jsonl",
        {"at": "2026-12-01T00:00:00+00:00", "stage": "commit", "input_tokens": 10**9},
        {"at": "2026-12-16T00:00:00+00:00", "stage": "commit", "input_tokens": 100},
    )
    used(
        tmp_path,
        "context-usage.jsonl",
        {
            "at": "2026-12-17T00:00:00+00:00",
            "stage": "commit",
            "input_tokens": 200,
            "cache_read_tokens": 50,
            "output_tokens": 50,
            "peak_prompt_tokens": 10**6,
        },
        {"at": "2026-12-17T03:00:00+00:00", "stage": "review-curate", "output_tokens": 7},
    )

    found = operation.operation(tmp_path, days=7, now=NOW)

    commit, entry = found["stages"]
    assert commit["billed"] == 400
    assert commit["tokens"] == {"p50": 100, "p90": 300, "max": 300}
    assert entry["billed"] == 0 and entry["tokens"] is None


def test_each_hour_sums_the_stage_time_in_it_its_most_at_once_and_waits(tmp_path: Path) -> None:
    feed(
        tmp_path,
        {"at": "2026-12-17T10:05:00+00:00", "kind": "slot-waiting", "stage": "review-commit"},
        ended("2026-12-17T10:30:00+00:00", "ok", 1800),
        ended("2026-12-17T10:45:00+00:00", "ok", 1800),
        ended("2026-12-17T11:10:00+00:00", "ok", 1200),
    )

    hours = operation.operation(tmp_path, days=7, now=NOW)["hours"]

    assert hours == [
        {"hour": "2026-12-17T10:00:00+00:00", "busy_secs": 4200, "most": 2, "waiting": 1},
        {"hour": "2026-12-17T11:00:00+00:00", "busy_secs": 600, "most": 1, "waiting": 0},
    ]


def test_each_day_counts_the_reviews_that_ended_by_outcome(tmp_path: Path) -> None:
    review = {"kind": "review-ended", "repo": "acme/widget", "number": 1, "secs": 60}
    feed(
        tmp_path,
        review | {"at": "2026-12-16T09:00:00+00:00", "outcome": "clean"},
        review | {"at": "2026-12-16T20:00:00+00:00", "outcome": "posted"},
        review | {"at": "2026-12-17T09:00:00+00:00", "outcome": "clean"},
    )

    days = operation.operation(tmp_path, days=7, now=NOW)["days"]

    assert days == [
        {"day": "2026-12-16", "outcomes": {"clean": 1, "posted": 1}},
        {"day": "2026-12-17", "outcomes": {"clean": 1}},
    ]


def test_an_empty_feed_has_nothing_to_sum(tmp_path: Path) -> None:
    found = operation.operation(tmp_path, days=7, now=NOW)
    assert (found["oldest"], found["stages"], found["hours"], found["days"]) == (None, [], [], [])


def test_the_command_prints_the_operation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(tmp_path / "config.json", stages.MINIMAL)
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat()
    feed(tmp_path, ended(now, "ok", 100, 10))
    home = ["--home", str(tmp_path)]

    assert cli.main([*home, "operation", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and printed["stages"][0]["attempts"] == 1
    assert cli.main([*home, "operation", "--days", "1"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "review-commit: 1 attempts (ok 1), ok 100s median 100s p90, queued 10s median"
    )
