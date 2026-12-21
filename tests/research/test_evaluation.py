from pathlib import Path

import pytest

import stages
from oakagent import config
from oakagent.basis import disk, errors, stats, store
from oakagent.research import evaluation


def test_automatic_labels_do_not_become_truth() -> None:
    claim, snapshot = stages.finding(), stages.SNAPSHOT.as_dict()
    golden = {"snapshot": snapshot, "claim_id": claim["id"], "label": "post", "labeler": "bot"}
    case = {"snapshot": snapshot, "recipe": "r", "post": [claim], "goldens": [golden]}
    found = evaluation.evaluate([case])
    assert found["unlabeled"] == 1
    assert found["precision"] is None


def case(
    tp: int, fp: int, unlabeled: int = 0, missed: int = 0, exhaustive: bool = False, number: int = 1
) -> dict[str, object]:
    snapshot = {**stages.SNAPSHOT.as_dict(), "number": number}
    labels = ["post"] * tp + ["suppress"] * fp
    post = [{"id": f"f{i}"} for i in range(tp + fp + unlabeled)]
    goldens = [
        {
            "snapshot": snapshot,
            "claim_id": f"f{i}",
            "label": label,
            "human_reviewed": True,
            "labeler": "alice",
            "rationale": "read the code",
        }
        for i, label in enumerate(labels + ["post"] * missed)
    ]
    for golden in goldens[len(labels) :]:
        golden["claim_id"] = f"missed-{golden['claim_id']}"
    found = {"snapshot": snapshot, "recipe": "r", "post": post, "goldens": goldens}
    return found | {"exhaustive": True} if exhaustive else found


def test_precision_has_an_interval_over_pull_requests() -> None:
    result = evaluation.evaluate([case(3, 1, number=1), case(2, 2, number=2), case(4, 0, number=3)])
    assert (result["cases"], result["level"]) == (3, 0.9)
    low, high = result["precision_interval"]
    assert low <= result["precision"] <= high


def test_precision_interval_counts_cases_of_one_pull_request_as_one() -> None:
    result = evaluation.evaluate([case(3, 1), case(2, 2, number=2), case(4, 0)])
    assert (result["cases"], result["pull_requests"]) == (3, 2)
    assert result["precision_interval"] == stats.clustered([(7, 8), (2, 4)])


def test_unlabeled_findings_leave_no_interval() -> None:
    assert evaluation.evaluate([case(tp=1, fp=0, unlabeled=1)])["precision_interval"] is None


def test_coverage_counts_only_cases_marked_exhaustive() -> None:
    result = evaluation.evaluate([case(1, 0, missed=1, exhaustive=True), case(3, 0, missed=1)])
    assert result["false_negative"] == 2
    assert result["coverage"] == 0.5
    assert evaluation.evaluate([case(1, 0, missed=1)])["coverage"] is None


def captured(tmp_path: Path) -> tuple[store.Disk, Path]:
    held = store.Disk(tmp_path / "state")
    run = tmp_path / "runs/acme-widget-pr1" / ("e" * 32)
    disk.write(
        run / "manifest.json",
        {"run_id": run.name, "snapshot": {"repo": "acme/widget", "number": 1}, "recipe": "r"},
    )
    disk.write(run / "final.json", {"post": [{"id": "c1"}], "suppressed": []})
    return held, run


def test_an_evaluation_case_keeps_its_labels(tmp_path: Path) -> None:
    held, run = captured(tmp_path)
    target = evaluation.capture(held, run)
    case = disk.read(target)
    assert (case["post"], case["goldens"]) == ([{"id": "c1"}], [])
    with pytest.raises(errors.Error, match="already exists"):
        evaluation.capture(held, run)


def test_evaluation_leaves_out_excluded_pull_requests(tmp_path: Path) -> None:
    held = store.Disk(tmp_path / "state")
    for number in (1, 2):
        disk.write(
            held.root / f"eval/cases/{number}.json",
            {
                "snapshot": {"repo": "acme/widget", "number": number},
                "recipe": "r",
                "post": [],
                "goldens": [],
            },
        )
    settings = config.parse({**stages.MINIMAL, "metrics": {"exclude_prs": ["acme/widget#2"]}})
    result = evaluation.report(held, settings)
    assert result["cases"] == 1
    assert disk.read(held.root / "eval/report-v3.json") == result


def test_the_report_scores_each_recipe_apart(tmp_path: Path) -> None:
    held = store.Disk(tmp_path / "state")
    for number, recipe in ((1, "r1"), (2, "r1"), (3, "r2")):
        disk.write(
            held.root / f"eval/cases/{number}.json",
            {
                "snapshot": {"repo": "acme/widget", "number": number},
                "recipe": recipe,
                "post": [],
                "goldens": [],
            },
        )
    result = evaluation.report(held, config.parse(stages.MINIMAL))
    assert result["cases"] == 3
    assert {r: s["cases"] for r, s in result["by_recipe"].items()} == {"r1": 2, "r2": 1}


def test_a_case_without_a_snapshot_is_counted_as_invalid(tmp_path: Path) -> None:
    held = store.Disk(tmp_path / "state")
    disk.write(held.root / "eval/cases/1.json", {"id": "c1", "post": [], "goldens": []})
    result = evaluation.report(held, config.parse(stages.MINIMAL))
    assert result["cases"] == 0
    assert result["excluded_cases"] == [{"case": "c1", "reason": "unversioned inputs"}]
