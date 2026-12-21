import datetime as dt
import json
import os
import signal
import time
from collections import namedtuple
from pathlib import Path
from typing import Any

import pytest

import fakes
import stages
import world
from oakagent import cli, config, ledger
from oakagent.basis import clock, disk, errors, process, store
from oakagent.checks.service import Phase, Service
from oakagent.config import Mode
from oakagent.runtimes import daemon, health, tick
from oakagent.snapshot import Snapshot
from test_cli import serving

GB = 1024**3


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    where = tmp_path / "oakhome"
    disk.write(where / "config.json", {**stages.MINIMAL, "limits": {"min_free_gb": 0}})
    monkeypatch.delenv(cli.DRY_ENV, raising=False)
    return where


def last(home: Path) -> dict[str, Any]:
    return disk.read(home / "state/last-tick.json")


def ticking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *results: Any) -> world.World:
    w = world.build(tmp_path, monkeypatch)
    serving(monkeypatch, w)
    pending = list(results)

    def ticked(ctx: Any) -> tick.TickReport:
        result = pending.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(tick, "tick", ticked)
    return w


def status(home: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = cli.main(["--home", str(home), "status", "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_a_tick_records_what_it_did(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = {"reviewed": 2, "posted": 1}
    w = ticking(monkeypatch, tmp_path, tick.TickReport(5, 3, tick.Next.SCHEDULE, 0, counts))
    assert cli.main(["--home", str(home), "tick"]) == 0
    record = last(home)
    assert record["outcome"] == "ok" and record["error"] is None
    assert record["counts"] == {
        "queued": 5,
        "attempted": 3,
        "reviewed": 2,
        "failed": 0,
        "posted": 1,
        "cut": 0,
        "waiting": 0,
        "crashed": 0,
    }
    assert record["started_at"] <= record["ended_at"]
    assert record["consecutive_failures"] == 0 and record["starved_ticks"] == 0
    assert w.ctx.store.document(health.RUNNING).read({}) == {}
    # The world's services keep their state apart from the home's.
    [started], [ended] = fakes.events_of(w.ctx.store.root), fakes.events_of(home / "state")
    assert (started["kind"], ended["kind"], ended["outcome"]) == (
        "tick-started",
        "tick-ended",
        "ok",
    )
    assert ended["counts"] == record["counts"]


def test_the_running_mark_lasts_as_long_as_the_tick(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    w = ticking(monkeypatch, tmp_path, errors.Error("boom"))
    marks, inner = [], tick.tick

    def ticked(ctx: Any) -> tick.TickReport:
        marks.append(ctx.store.document(health.RUNNING).read({}))
        return inner(ctx)

    monkeypatch.setattr(tick, "tick", ticked)
    assert cli.main(["--home", str(home), "tick"]) == 1
    assert {"started_at", "beat_at"} <= marks[0].keys()
    assert w.ctx.store.document(health.RUNNING).read({}) == {}
    # A mark left by a tick killed after it recorded its end is no tick running.
    disk.write(home / "state/tick-running.json", {"started_at": last(home)["started_at"]})
    found = status(home, capsys)[1]
    assert not found["tick_lock_held"] and found["running_since"] is None


def test_failed_ticks_count_in_a_row_until_one_succeeds(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ok = tick.TickReport(0, 0, tick.Next.SCHEDULE)
    boom = errors.Error("GitHub down")
    ticking(monkeypatch, tmp_path, boom, boom, KeyboardInterrupt(), boom, ok)
    main = ["--home", str(home), "tick"]
    assert [cli.main(main) for _ in range(2)] == [1, 1]
    assert cli.main(main) == cli.CANCELLED
    assert (last(home)["outcome"], last(home)["consecutive_failures"]) == ("cancelled", 2)
    assert cli.main(main) == 1
    assert (last(home)["error"], last(home)["consecutive_failures"]) == ("GitHub down", 3)
    capsys.readouterr()
    code, found = status(home, capsys)
    assert code == 1 and found["problems"] == ["the last 3 ticks failed"]
    assert cli.main(main) == 0
    assert last(home)["consecutive_failures"] == 0
    assert status(home, capsys)[0] == 0


def test_a_tick_whose_configuration_does_not_load_is_recorded(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(home / "config.json", {**stages.MINIMAL, "unheard_of": 1})
    assert cli.main(["--home", str(home), "tick"]) == 1
    record = last(home)
    assert (record["outcome"], record["consecutive_failures"]) == ("failed", 1)
    assert "unheard_of" in record["error"]
    assert cli.main(["--home", str(home.parent / "missing"), "tick"]) == 1
    assert not (home.parent / "missing").exists()


def test_a_tick_that_finds_the_lock_held_records_nothing(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    w = ticking(monkeypatch, tmp_path, tick.TickReport(0, 0, tick.Next.SCHEDULE))
    with w.ctx.store.lock("tick"):
        assert cli.main(["--home", str(home), "tick"]) == 0
    assert not (home / "state/last-tick.json").exists()
    # The status reads the running mark and never takes the lock, so it cannot keep a tick out.
    with store.Disk(home / "state").lock("tick"):
        code, found = status(home, capsys)
    assert code == 1 and found["problems"] == ["no tick has run"]
    assert found["tick_lock_held"] is False


def test_a_daemon_tick_stopped_by_sigterm_is_recorded_as_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("SIGTERM ends the tick")

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(process, "stop_children", lambda signum: None)
    monkeypatch.setattr(process, "stop_descendants", lambda: None)
    with pytest.raises(SystemExit):
        daemon.loop(tmp_path, 60)
    assert last(tmp_path)["outcome"] == "cancelled"


def test_a_daemon_tick_that_fails_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        raise errors.Error("insufficient free disk space")

    def pause(seconds: float) -> None:
        raise SystemExit(0)

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(daemon, "pause", pause)
    monkeypatch.setattr(process, "stop_descendants", lambda: None)
    with pytest.raises(SystemExit):
        daemon.loop(tmp_path, 60)
    assert last(tmp_path)["outcome"] == "failed"
    assert last(tmp_path)["error"] == "insufficient free disk space"


def test_status_is_unhealthy_when_the_last_tick_is_old_or_the_disk_is_full(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(health.shutil, "disk_usage", lambda path: usage(0, 0, 10 * GB))
    record = {"outcome": "ok", "error": None, "counts": None, "consecutive_failures": 0}
    disk.write(home / "state/last-tick.json", record | {"ended_at": "2026-01-01T00:00:00+00:00"})
    code, found = status(home, capsys)
    assert code == 1 and found["problems"][0].startswith("the last tick ended")
    assert found["stale_after_secs"] == 2 * 900
    health.record(home, "2026-01-01T00:00:00+00:00", "ok")
    assert status(home, capsys)[0] == 0
    disk.write(home / "config.json", {**stages.MINIMAL, "limits": {"min_free_gb": 20}})
    code, found = status(home, capsys)
    assert code == 1 and found["problems"] == ["10.0 GB free, under limits.min_free_gb"]


def test_status_says_it_in_a_few_lines(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tick.TickReport(7, 2, tick.Next.SCHEDULE, 0, {"reviewed": 2, "posted": 1})
    health.record(home, "2026-01-01T00:00:00+00:00", "ok", report)
    assert cli.main(["--home", str(home), "status"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "healthy"
    assert out[2] == "reviews: 2 reviewed, 0 failed, 1 posted, 0 cut, 7 queued"
    assert out[-2] == "tick lock held: no" and out[-1].startswith("disk: ")


def test_status_names_the_heads_that_wait_for_a_push(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    health.record(home, "2026-01-01T00:00:00+00:00", "ok")
    recorded = ledger.Ledger(store.Disk(home / "state"))
    for _ in range(ledger.MAX_FAILURES):
        recorded.failed(Snapshot("acme/widget", 1, "head", "base", "main"), "boom", recipe="r")
    assert cli.main(["--home", str(home), "status"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "failed until a push: acme/widget#1"


def test_status_is_unhealthy_after_three_ticks_that_owed_reviews_and_started_none(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = "2026-01-01T00:00:00+00:00"
    idle = tick.TickReport(4, 0, tick.Next.SCHEDULE, waiting=True)
    for _ in range(2):
        health.record(home, now, "ok", idle)
    health.record(home, now, "failed", error="boom")
    assert status(home, capsys)[0] == 0
    health.record(home, now, "ok", idle)
    code, found = status(home, capsys)
    assert code == 1
    assert found["problems"] == ["the last 3 ticks left reviews owed and started none"]
    cut = tick.TickReport(4, 1, tick.Next.NOW, counts={"cut": 1}, waiting=True)
    health.record(home, now, "ok", cut)
    assert status(home, capsys)[0] == 0
    for _ in range(3):
        health.record(home, now, "ok", tick.TickReport(4, 0, tick.Next.SCHEDULE))
    assert status(home, capsys)[0] == 0


def test_status_is_unhealthy_after_three_ticks_that_failed_most_reviews(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = "2026-01-01T00:00:00+00:00"
    failing = tick.TickReport(4, 2, tick.Next.SCHEDULE, counts={"failed": 2})
    for report in (failing, failing, tick.TickReport(4, 0, tick.Next.SCHEDULE)):
        health.record(home, now, "ok", report)
    health.record(home, now, "failed", error="boom")
    assert status(home, capsys)[0] == 0
    mostly = tick.TickReport(4, 3, tick.Next.SCHEDULE, counts={"failed": 2, "reviewed": 1})
    health.record(home, now, "ok", mostly)
    code, found = status(home, capsys)
    assert code == 1
    assert found["problems"] == ["the last 3 ticks with reviews failed most of them"]
    even = tick.TickReport(4, 2, tick.Next.SCHEDULE, counts={"failed": 1, "reviewed": 1})
    health.record(home, now, "ok", even)
    assert status(home, capsys)[0] == 0


def test_status_is_unhealthy_after_three_ticks_that_crashed(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = "2026-01-01T00:00:00+00:00"
    crashed = tick.TickReport(4, 0, tick.Next.SCHEDULE, 1)
    for _ in range(2):
        health.record(home, now, "ok", crashed)
    health.record(home, now, "cancelled")
    assert status(home, capsys)[0] == 0
    health.record(home, now, "ok", crashed)
    code, found = status(home, capsys)
    assert code == 1 and last(home)["counts"]["crashed"] == 1
    assert found["problems"] == ["the last 3 ticks crashed; the log has the tracebacks"]
    health.record(home, now, "ok", tick.TickReport(4, 0, tick.Next.SCHEDULE))
    assert status(home, capsys)[0] == 0


def test_status_is_unhealthy_after_three_ticks_that_left_the_harvest_or_checks_unfinished(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = "2026-01-01T00:00:00+00:00"
    fine = tick.TickReport(4, 0, tick.Next.SCHEDULE)
    both = tick.TickReport(4, 0, tick.Next.SCHEDULE, skipped=["ACKs"], harvested=False)
    for report in (both, both, fine, both, both):
        health.record(home, now, "ok", report)
    health.record(home, now, "cancelled")
    assert status(home, capsys)[0] == 0
    health.record(home, now, "ok", both)
    code, found = status(home, capsys)
    assert code == 1
    assert found["problems"] == [
        "the last 3 ticks did not finish the feedback harvest",
        "the last 3 ticks skipped checks on errors (last: ACKs)",
    ]
    health.record(home, now, "ok", fine)
    assert status(home, capsys)[0] == 0


def test_a_tick_reports_its_skipped_checks_and_unfinished_harvest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline: Any = type("P", (), {"ctx": type("C", (), {"deadline": clock.Deadline(60)})()})()

    def failing(*_: Any, **__: Any) -> Any:
        raise errors.Error("github down")

    crashed, skipped = tick.side(
        pipeline,
        [],
        [
            Service("ACKs", Phase.BEFORE, failing, str),
            Service("typos", Phase.AFTER, lambda *_: [], str),
        ],
    )
    assert (crashed, skipped) == (0, ["ACKs"])
    monkeypatch.setattr(tick.harvest, "harvest", failing)
    assert tick.feedback(pipeline, []) is False


def test_a_running_tick_is_stale_once_its_heartbeat_stops_or_it_outlasts_the_longest_one(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(health.shutil, "disk_usage", lambda path: usage(0, 0, 10 * GB))

    def ago(hours: float) -> str:
        return (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)).isoformat()

    record = {"outcome": "ok", "error": None, "counts": None, "consecutive_failures": 0}
    disk.write(home / "state/last-tick.json", record | {"ended_at": ago(5)})
    running = home / "state/tick-running.json"
    disk.write(running, {"started_at": ago(2.9), "beat_at": ago(0.01)})
    code, found = status(home, capsys)
    assert code == 0 and found["running_since"] and found["tick_lock_held"]
    assert found["heartbeat_at"]
    assert cli.main(["--home", str(home), "status"]) == 0
    assert "tick lock held: yes, a tick running since" in capsys.readouterr().out
    disk.write(running, {"started_at": ago(1), "beat_at": ago(0.25)})
    code, found = status(home, capsys)
    assert code == 1 and found["problems"] == [
        "the running tick's heartbeat stopped 15 minutes ago"
    ]
    assert not found["tick_lock_held"]
    disk.write(running, {"started_at": ago(4), "beat_at": ago(0.01)})
    code, found = status(home, capsys)
    assert code == 1 and found["problems"] == ["the running tick began 240 minutes ago"]
    running.unlink()
    code, found = status(home, capsys)
    assert code == 1 and found["problems"][0].startswith("the last tick ended 300 minutes")


def test_a_running_tick_beats_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health, "BEAT_SECONDS", 0.05)
    held = store.Disk(tmp_path)
    with health.begun(held):
        first = held.document(health.RUNNING).read({})["beat_at"]
        monkeypatch.setattr(clock, "now", lambda: "2099-01-01T00:00:00+00:00")
        time.sleep(0.3)
        assert held.document(health.RUNNING).read({})["beat_at"] != first
    assert held.document(health.RUNNING).read({}) == {}


def test_status_sums_what_each_stage_and_model_spent_in_the_last_day(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    health.record(home, "2026-01-01T00:00:00+00:00", "ok")
    used = store.Disk(home / "state").log("eval/context-usage")
    billed = {"input_tokens": 200_000, "cache_read_tokens": 9_000_000, "output_tokens": 100_000}
    for stage, model in (("commit", "model-a"), ("commit", "model-a"), ("review-verify", None)):
        used.append({"at": clock.now(), "stage": stage, "model": model, **billed})
    used.append({"at": clock.now(), "stage": "crosscheck", "model": "model-b", "total_tokens": 900})
    used.append({"at": "2026-01-01T00:00:00+00:00", "stage": "commit", **billed})
    found = health.status(home, config.load(home / "config.json"))
    assert list(found["spent"]) == ["commit", "review-verify", "crosscheck"]
    assert found["spent"]["commit"]["attempts"] == 2
    assert found["spent"]["commit"]["cache_read_tokens"] == 18_000_000
    assert found["spent"]["crosscheck"]["total_tokens"] == 900
    by_model = found["spent_by_model"]
    assert list(by_model) == ["model-a", "model-b", health.UNRECORDED]
    assert by_model["model-a"]["cache_read_tokens"] == 18_000_000
    assert by_model["model-b"]["total_tokens"] == 900 and found["spent_hours"] == 24
    assert cli.main(["--home", str(home), "status"]) == 0
    out = capsys.readouterr().out
    assert "  model-a: 2 attempts, 400000 input, 18000000 cache_read, 200000 output" in out
    assert "  model-b: 1 attempts, 900 total" in out


def test_status_lists_what_agents_lacked_most_this_week(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    health.record(home, "2026-01-01T00:00:00+00:00", "ok")
    wishes = store.Disk(home / "state").log("eval/wishes")
    for need in ("go", "go", "the serde source"):
        kind = "toolchain" if need == "go" else "source"
        wishes.append({"at": clock.now(), "stage": "review-verify", "kind": kind, "need": need})
    wishes.append({"at": "2026-01-01T00:00:00+00:00", "kind": "network", "need": "old"})
    assert cli.main(["--home", str(home), "status"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-3:] == [
        "what agents lacked in the last 7 days:",
        "  2x toolchain: go",
        "  1x source: the serde source",
    ]
