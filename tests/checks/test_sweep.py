import dataclasses
import datetime as dt
from pathlib import Path

import pytest

import checking
import fakes
from oakagent.basis import clock, errors, store
from oakagent.checks import claims, sweep
from oakagent.config import Running


@dataclasses.dataclass(frozen=True)
class Section:
    run: Running = Running.DRY
    repos: tuple[str, ...] = ("acme/*",)


def test_reviewed_yields_only_enabled_and_reviewed_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = checking.bench(tmp_path, monkeypatch, {}, None)
    good = checking.reviewed(bench, "a" * 40)
    elsewhere = checking.reviewed(bench, "b" * 40, number=6)
    elsewhere["base"]["repo"]["full_name"] = "other/widget"
    unreviewed = checking.reviewed(bench, "c" * 40, number=7) | {"head": {"sha": "d" * 40}}
    queue = [elsewhere, unreviewed, good]
    found = list(sweep.reviewed(bench.pipeline, queue, Section()))
    assert [(pr["number"], snapshot.head) for pr, snapshot, _ in found] == [(5, "a" * 40)]
    assert found[0][2] == bench.ctx.home / "runs/acme-widget-pr5/aaaaaaaa"
    assert list(sweep.reviewed(bench.pipeline, queue, Section(Running.OFF))) == []
    assert list(sweep.reviewed(bench.pipeline, queue, Section(), ("diff.patch",))) == []


def test_attempted_absorbs_a_failing_copy(capsys: pytest.CaptureFixture[str]) -> None:
    with sweep.attempted("check failed", "acme/widget#5"):
        raise OSError("disk full")
    assert "disk full" in capsys.readouterr().err


def test_attempted_logs_an_error_but_lets_expiry_through(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with sweep.attempted("check failed", "acme/widget#5"):
        raise errors.Error("boom")
    assert fakes.untimed(capsys.readouterr().err) == [
        "[oakagent] check failed: acme/widget#5: boom"
    ]
    for late in (errors.Expired("time is up"), errors.ConfigError("bad")):
        with pytest.raises(type(late)), sweep.attempted("check failed", "acme/widget#5"):
            raise late


def test_earlier_keeps_the_named_keys_of_the_previous_entry() -> None:
    previous = {"head": "a", "at": "t", "issues": [], "run": "r"}
    assert sweep.earlier(previous, ("head", "base", "issues")) == [{"head": "a", "issues": []}]
    assert sweep.earlier({}, ("head",)) == []


def test_a_section_speaks_only_live_on_its_repositories() -> None:
    assert sweep.speaks(Section(Running.LIVE), "acme/widget")
    assert not sweep.speaks(Section(Running.LIVE), "other/widget")
    assert not sweep.speaks(Section(Running.DRY), "acme/widget")


def test_a_recorded_result_is_saved_and_reported_and_tallied(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    done: list[tuple[str, dict[str, object]]] = []
    done.append(sweep.record(held.document("checks"), "a", {"issues": [1]}))
    done.append(sweep.record(held.document("checks"), "b", {"issues": []}))
    assert done == [("a", {"issues": [1]}), ("b", {"issues": []})]
    assert held.document("checks").read({}) == dict(done)
    assert sweep.tally(held, "checks", "flagged") == {"checked": 2, "flagged": 1}


def test_verdicts_need_one_for_each_issue(tmp_path: Path) -> None:
    validate = claims.verdicts("verify", ["issue-1"])
    given = {"issues": {"issue-1": {"verdict": "dismiss", "reason": "fine"}}}
    assert validate(given, tmp_path) is given
    with pytest.raises(errors.ContractError, match="verify needs a verdict"):
        validate({"issues": {}}, tmp_path)


def test_a_failed_case_waits_longer_each_time_then_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = sweep.Failures(store.Disk(tmp_path), "descriptions", 60)
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)

    def at(minutes: float) -> None:
        later = (start + dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")
        monkeypatch.setattr(clock, "now", lambda: later)

    def fail() -> None:
        with failures.attempt("check failed", "acme/widget#5", "a"):
            raise errors.ContractError("bad reply")

    tried = []
    for minute in range(0, 30):
        at(minute)
        if not failures.waiting("acme/widget#5", "a"):
            tried.append(minute)
            fail()
    assert tried == [0, 1, 5, 21]
    assert failures.waiting("acme/widget#5", "a")
    assert not failures.waiting("acme/widget#5", "b")


def test_a_case_past_its_attempts_is_still_tried_once_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failures = sweep.Failures(store.Disk(tmp_path), "commit-messages", 900)
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)

    def at(quarter: int) -> None:
        later = (start + dt.timedelta(minutes=15 * quarter)).isoformat(timespec="seconds")
        monkeypatch.setattr(clock, "now", lambda: later)

    tried = []
    for quarter in range(4 * 24 * 4):
        at(quarter)
        if not failures.waiting("acme/widget@abc", "h"):
            tried.append(quarter / 4)
            with failures.attempt("check failed", "acme/widget@abc", "h"):
                raise errors.ProviderError("provider down")
    assert tried == [0, 0.25, 1.25, 5.25, 21.25, 45.25, 69.25, 93.25]


def test_a_success_clears_the_failure_and_failed_cases_go_last(tmp_path: Path) -> None:
    failures = sweep.Failures(store.Disk(tmp_path), "typos", 60)
    with failures.attempt("check failed", "acme/widget#5", "a"):
        raise errors.ContractError("bad reply")
    assert failures.last(["acme/widget#5", "acme/widget#6"], str) == [
        "acme/widget#6",
        "acme/widget#5",
    ]
    assert sweep.Failures(store.Disk(tmp_path), "other", 60).last(["x#5", "x#6"], str) == [
        "x#5",
        "x#6",
    ]
    with failures.attempt("check failed", "acme/widget#5", "a"):
        pass
    assert not failures.waiting("acme/widget#5", "a")
    assert failures.last(["acme/widget#5", "acme/widget#6"], str)[0] == "acme/widget#5"


def test_a_case_the_deadline_cut_is_recorded_and_goes_last(tmp_path: Path) -> None:
    failures = sweep.Failures(store.Disk(tmp_path), "descriptions", 60)
    with pytest.raises(errors.Expired), failures.attempt("check failed", "acme/widget#5", "a"):
        raise errors.Expired("time is up")
    assert failures.waiting("acme/widget#5", "a")
    assert failures.last(["acme/widget#5", "acme/widget#6"], str)[0] == "acme/widget#6"
