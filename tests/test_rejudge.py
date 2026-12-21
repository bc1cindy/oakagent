import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk, github
from oakagent.runtimes import rejudge
from test_traced import finding, labeled, published, ran

SINCE = dt.datetime(2026, 11, 10, tzinfo=dt.UTC)


def service(home: Path) -> Path:
    """Writes a run whose curator dropped `r1-1` and `r1-2` and posted `r1-0`, which its author
    resolved, with the tree and diff a run keeps."""
    run = ran(home, "r1", "a" * 40, "2026-11-11T00:00:00+00:00", kept=1)
    published(run, 77, finding("r1-0"))
    labeled(home, 77, "a.rs", 3, "resolved")
    disk.write(run / "head" / "a.rs", "fn main() {}\n")
    (run / "diff.patch").write_text("--- a/a.rs\n+++ b/a.rs\n")
    return run


def files(home: Path) -> dict[str, float]:
    return {str(p): p.stat().st_mtime for p in home.rglob("*")}


class Judge:
    """An agent that confirms every finding it is given and keeps what each session read."""

    def __init__(self) -> None:
        self.read: list[dict[str, Any]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **_: Any):
        shown = json.loads((inputs / "findings.json").read_text())
        self.read.append(
            {
                "stage": stage,
                "findings": shown,
                "tree": sorted(p.name for p in (inputs / "repo").iterdir()),
                "diff": (inputs / "diff.patch").is_file(),
                "inputs": inputs,
            }
        )
        verdicts = [
            {"id": f["id"], "verdict": "confirm", "reason": "seen", "evidence": "a.rs:1"}
            for f in shown
        ]
        return validate({"verdicts": verdicts}, inputs), inputs


def test_the_sample_takes_each_step_s_share_and_the_seed_fixes_it(tmp_path: Path) -> None:
    service(tmp_path)

    picked = rejudge.sample(tmp_path, SINCE, seed=1, sizes={"curator": 1}, control=1)

    assert [p["step"] for p in picked] == ["control", "curator"]
    assert picked[0]["id"] == "r1-0"
    assert picked[1]["id"] in ("r1-1", "r1-2")
    assert rejudge.sample(tmp_path, SINCE, seed=1, sizes={"curator": 1}, control=1) == picked
    every = rejudge.sample(tmp_path, SINCE, seed=1, sizes={"curator": 5}, control=0)
    assert sorted(p["id"] for p in every) == ["r1-1", "r1-2"]


def test_the_judge_reads_the_finding_the_diff_and_the_tree_and_the_service_home_is_left_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    before = files(home)

    def refused(*_: Any, **__: Any) -> None:
        raise AssertionError("rejudge reached GitHub")

    monkeypatch.setattr(github, "GitHub", refused)
    judge = Judge()
    rejudge.begin(home, into, SINCE, seed=1, sizes={"curator": 2}, control=1)

    assert rejudge.judge(home, into, judge, bot="oak", runs=5) == 3

    assert files(home) == before
    (read,) = judge.read
    assert read["stage"] == "review-recheck"
    assert read["tree"] == ["a.rs"] and read["diff"]
    assert sorted(f["id"] for f in read["findings"]) == ["r1-0", "r1-1", "r1-2"]
    assert set(read["findings"][0]) <= {"id", "path", "line", "title", "body"}
    assert read["inputs"].is_relative_to(into)


def test_a_finding_judged_already_is_not_judged_again(tmp_path: Path) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    rejudge.begin(home, into, SINCE, seed=1, sizes={"curator": 2}, control=0)
    rejudge.judge(home, into, Judge(), bot="oak", runs=5)

    again = Judge()
    assert rejudge.judge(home, into, again, bot="oak", runs=5) == 0
    assert again.read == []


def test_the_sample_once_drawn_stays_as_it_was(tmp_path: Path) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    first = rejudge.begin(home, into, SINCE, seed=1, sizes={"curator": 1}, control=0)

    assert rejudge.begin(home, into, SINCE, seed=2, sizes={"curator": 2}, control=1) == first


def test_the_report_counts_each_step_s_verdicts_among_those_sampled(tmp_path: Path) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    rejudge.begin(home, into, SINCE, seed=1, sizes={"curator": 2}, control=1)
    rejudge.judge(home, into, Judge(), bot="oak", runs=5)

    found = rejudge.report(into)

    assert found["steps"] == [
        {"step": "curator", "sampled": 2, "judged": 2, "confirmed": 2, "open": 0, "interval": None},
        {"step": "control", "sampled": 1, "judged": 1, "confirmed": 1, "open": 0, "interval": None},
    ]


def test_the_command_without_judge_draws_the_sample_and_runs_no_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    disk.write(home / "config.json", stages.MINIMAL)

    def refused(*_: Any, **__: Any) -> None:
        raise AssertionError("an agent was built")

    monkeypatch.setattr(rejudge, "agent", refused)

    assert cli.main(["--home", str(home), "rejudge", str(into), "--days", "3650", "--json"]) == 0

    shown = json.loads(capsys.readouterr().out)
    assert {s["step"]: s["sampled"] for s in shown["steps"]} == {"curator": 2, "control": 1}
    assert all(s["judged"] == 0 for s in shown["steps"])


def test_a_report_draws_no_sample_and_counts_the_one_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home, into = tmp_path / "home", tmp_path / "rejudged"
    service(home)
    disk.write(home / "config.json", stages.MINIMAL)
    report = ["--home", str(home), "rejudge", str(into), "--report"]

    assert cli.main([*report, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["since"] is None and shown["steps"] == []
    assert cli.main(report) == 0
    assert capsys.readouterr().out == "no sample drawn yet\n"
    assert not into.exists()

    rejudge.begin(home, into, SINCE, seed=1, sizes={"curator": 2}, control=1)
    before = files(into)
    assert cli.main([*report, "--json"]) == 0
    assert [s["sampled"] for s in json.loads(capsys.readouterr().out)["steps"]] == [2, 1]
    assert files(into) == before


def test_the_command_refuses_a_folder_inside_the_home_it_reads(tmp_path: Path) -> None:
    service(tmp_path)
    disk.write(tmp_path / "config.json", stages.MINIMAL)

    assert cli.main(["--home", str(tmp_path), "rejudge", str(tmp_path / "state" / "x")]) == 1
    assert not (tmp_path / "state" / "x").exists()
