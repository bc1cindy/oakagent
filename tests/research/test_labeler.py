from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors
from oakagent.research import labeler

THEN = "fn cost(price: u32, count: u32) -> u32 {\n    let total = price * count;\n    total\n}\n"


def test_a_disguise_renames_the_line_s_name_through_the_file_and_fixes_nothing() -> None:
    final = labeler.disguised(THEN, 2)
    assert final == (
        "fn cost(price: u32, count: u32) -> u32 {\n"
        "    let total_renamed = price * count;\n"
        "    total_renamed\n"
        "}\n"
    )


def test_a_line_with_no_name_to_rename_has_no_disguise() -> None:
    assert labeler.disguised("{\n    }\n", 2) is None
    assert labeler.disguised(THEN, 9) is None


def label(outcome: str = "resolved", source: str = "signals", **settled: Any) -> dict[str, Any]:
    return {
        "comment_id": 1,
        "path": "src/a.rs",
        "line": 2,
        "settled": {
            "outcome": outcome,
            "outcome_source": source,
            "merged": True,
            "final": True,
            "head": "h",
            "signals": {"line_changed": True},
        }
        | settled,
    }


def test_the_real_cases_are_comments_people_settled_on_a_changed_line() -> None:
    labels = {
        "acme/w#1:c1": label(),
        "acme/w#1:c2": label("ack"),
        "acme/w#2:c3": label(source="reader"),
        "acme/w#3:c4": label(signals={"line_changed": False}),
        "acme/w#4:c5": label("pushback"),
        "acme/w#5:c6": label(final=False),
        "acme/w#6:c7": label() | {"path": None},
    }
    assert labeler.real(labels) == ["acme/w#1:c1", "acme/w#1:c2"]


def test_the_disguised_cases_are_one_comment_per_pull_request_whatever_its_fate() -> None:
    labels = {
        "acme/w#1:c1": label(),
        "acme/w#1:c2": label("pushback"),
        "acme/w#2:c3": label("no-signal", final=False),
        "acme/w#3:c4": label(head=None),
        "acme/w#4:c5": label() | {"line": None},
        "acme/w#1::_thread": {"kind": "thread"},
    }
    drawn = labeler.disguises(labels, 10, seed=0)
    assert [k.split(":")[0] for k in drawn] == ["acme/w#1", "acme/w#2"]
    assert drawn[0] in ("acme/w#1:c1", "acme/w#1:c2")
    assert len(labeler.disguises(labels, 1, seed=0)) == 1
    assert labeler.disguises(labels, 10, seed=0) == drawn


def test_the_report_holds_each_side_to_its_lower_bound() -> None:
    results = [
        {"key": f"acme/w#{i}:c{i}", "side": "disguised", "verdict": "unrelated"} for i in range(80)
    ] + [{"key": f"acme/w#{i}:c{i}", "side": "real", "verdict": "implemented"} for i in range(80)]
    found = labeler.report(results)
    assert found["disguised"]["confirmed"] == 0 and found["disguised"]["n"] == 80
    assert found["disguised"]["held"][0] > 0.95 and found["passes"]
    slipped = [dict(r, verdict="implemented") if i == 0 else r for i, r in enumerate(results)]
    worse = labeler.report(slipped)
    assert worse["disguised"]["confirmed"] == 1 and not worse["passes"]
    few = labeler.report(results[:10] + results[80:90])
    assert not few["passes"]


def test_a_failed_reading_counts_against_neither_side_but_is_reported() -> None:
    results = [
        {"key": "acme/w#1:c1", "side": "disguised", "verdict": "failed"},
        {"key": "acme/w#1:c1", "side": "real", "verdict": "implemented"},
    ]
    found = labeler.report(results)
    assert (found["disguised"]["n"], found["failed"]) == (0, 1)


def test_the_run_reads_the_real_cases_as_they_are_and_the_drawn_ones_disguised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, bool]] = []

    def judge(ctx: Any, key: str, entry: Any, visibility: Any, *, alter: Any = None) -> Any:
        asked.append((key, alter is not None))
        if alter is not None:
            assert alter(THEN, "anything") == labeler.disguised(THEN, 2)
            return {"verdict": "unrelated"}
        return {"verdict": "implemented", "crossed": {"verdict": "confirm"}}

    monkeypatch.setattr(labeler.outcomes, "judge", judge)
    monkeypatch.setattr(labeler.outcomes, "visibilities", lambda ctx: lambda repo, entry: None)
    found = labeler.run(object(), {"acme/w#1:c1": label()}, 5, seed=0, out=tmp_path / "a.json")
    assert asked == [("acme/w#1:c1", False), ("acme/w#1:c1", True)]
    found_none = labeler.run(
        object(), {"acme/w#1:c1": label("pushback")}, 5, seed=0, out=tmp_path / "b.json"
    )
    assert [r["side"] for r in found_none["results"]] == ["disguised"]
    assert [(r["side"], r["verdict"]) for r in found["results"]] == [
        ("real", "implemented"),
        ("disguised", "unrelated"),
    ]


def test_a_run_stopped_midway_goes_on_from_the_cases_it_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, bool]] = []
    stop = [True]

    def judge(ctx: Any, key: str, entry: Any, visibility: Any, *, alter: Any = None) -> Any:
        asked.append((key, alter is not None))
        if alter is not None and stop:
            stop.clear()
            raise KeyboardInterrupt
        return {"verdict": "unrelated"}

    monkeypatch.setattr(labeler.outcomes, "judge", judge)
    monkeypatch.setattr(labeler.outcomes, "visibilities", lambda ctx: lambda repo, entry: None)
    out = tmp_path / "check.json"
    labels = {"acme/w#1:c1": label()}
    with pytest.raises(KeyboardInterrupt):
        labeler.run(object(), labels, 5, seed=0, out=out)
    assert [(r["side"], r["verdict"]) for r in disk.read(out)["results"]] == [("real", "unrelated")]
    found = labeler.run(object(), labels, 5, seed=0, out=out)
    assert asked == [("acme/w#1:c1", False), ("acme/w#1:c1", True), ("acme/w#1:c1", True)]
    assert [r["side"] for r in found["results"]] == ["real", "disguised"]
    assert disk.read(out) == found


def test_a_run_records_its_draw_and_goes_on_only_under_the_same_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(labeler.outcomes, "judge", lambda *a, **kw: {"verdict": "unrelated"})
    monkeypatch.setattr(labeler.outcomes, "visibilities", lambda ctx: lambda repo, entry: None)
    out = tmp_path / "check.json"
    labels = {"acme/w#1:c1": label()}
    labeler.run(object(), labels, 5, seed=3, out=out)
    assert disk.read(out)["drawn"] == {"count": 5, "seed": 3}
    for count, seed in [(5, 4), (6, 3)]:
        with pytest.raises(errors.Error, match="seed 3"):
            labeler.run(object(), labels, count, seed=seed, out=out)


def test_a_case_that_failed_is_read_again_when_the_run_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "check.json"
    disk.write(
        out,
        {"results": [{"key": "acme/w#1:c1", "side": "real", "verdict": "failed", "error": "x"}]},
    )
    monkeypatch.setattr(
        labeler.outcomes, "judge", lambda *a, **kw: {"verdict": "unrelated", "reason": "r"}
    )
    monkeypatch.setattr(labeler.outcomes, "visibilities", lambda ctx: lambda repo, entry: None)
    found = labeler.run(object(), {"acme/w#1:c1": label()}, 5, seed=0, out=out)
    assert [(r["side"], r["verdict"]) for r in found["results"]] == [
        ("real", "unrelated"),
        ("disguised", "unrelated"),
    ]
