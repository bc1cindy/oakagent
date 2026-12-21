import json
from collections.abc import Mapping
from pathlib import Path

import pytest

from oakagent import cli
from oakagent.basis import disk, errors
from oakagent.research import replay
from oakagent.review import corpus, verify

CONFIRMED = {
    "verdict": "confirm",
    "reason": "read the code",
    "artifact": "evidence/proof.txt",
    "checked_against_code": True,
    "as_written": {"supported": True, "reason": "as stated"},
    "relevance": {"reportable": True, "reason": "breaks callers"},
}
REFUTED = {"verdict": "dismiss", "reason": "the guard exists"}
EARLY, LATE = "2026-10-01T00:00:00+00:00", "2026-10-20T00:00:00+00:00"
TRIVIAL = CONFIRMED | {"relevance": {"reportable": False, "reason": "cosmetic only"}}


def recorded(
    runs: Path,
    name: str,
    at: str,
    primary: Mapping[str, Mapping[str, object]],
    crosscheck: Mapping[str, Mapping[str, object]] | None = None,
    *,
    number: int = 1,
) -> Path:
    root = runs / f"pr{number}" / name
    snapshot = {"repo": "org/repo", "number": number, "head": "a" * 40}
    disk.write(root / "manifest.json", {"snapshot": snapshot, "created_at": at, "run_id": name})
    candidates = [{"id": i, "body": f"finding {i}"} for i in primary]
    unverified = {"id": "never-verified", "body": "dropped by the curator"}
    disk.write(root / "candidates.json", {"post": [*candidates, unverified], "suppressed": []})
    disk.write(root / "verify.json", {"verdicts": [{"id": i, **v} for i, v in primary.items()]})
    checked = (
        {"status": "unavailable", "reason": "no checker"}
        if crosscheck is None
        else {"verdicts": [{"id": i, **v} for i, v in crosscheck.items()]}
    )
    disk.write(root / "crosscheck.json", checked)
    return root


def test_replay_reproduces_the_recorded_final(tmp_path: Path) -> None:
    root = recorded(
        tmp_path,
        "r1",
        EARLY,
        {"kept": CONFIRMED, "refuted": REFUTED, "late": CONFIRMED, "trivial": TRIVIAL},
        {"kept": CONFIRMED, "late": REFUTED},
    )
    disk.write(root / "final.json", {"post": [{"id": "kept"}], "suppressed": []})
    kept, dropped = replay.replayed(root)
    assert [c["id"] for c in kept] == [c["id"] for c in disk.read(root / "final.json")["post"]]
    assert {x["id"]: x["cause"] for x in dropped} == {
        "refuted": "refuted",
        "late": "refuted",
        "trivial": "not_actionable",
    }


def test_survivors_keep_the_primary_verdict_without_a_crosscheck(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1", EARLY, {"a": CONFIRMED, "b": REFUTED})
    assert [c["id"] for c in replay.replayed(root)[0]] == ["a"]


def test_replay_splits_by_date(tmp_path: Path) -> None:
    recorded(tmp_path, "early", EARLY, {"a": CONFIRMED, "b": REFUTED})
    recorded(tmp_path, "late", LATE, {"c": CONFIRMED, "d": CONFIRMED}, number=2)
    labels = {"a": "real", "b": "real", "c": "rejected"}
    found = replay.run(tmp_path, labels, cut="2026-10-15", cap=None)
    assert found["dev"]["posted"] == 1
    assert found["dev"]["dropped_by_cause"] == {"refuted": 1}
    assert found["dev"]["recall_of_real"]["value"] == 0.5
    assert found["test"]["posted"] == 2
    assert found["test"]["labeled_precision"]["value"] == 0.0
    assert found["test"]["unlabeled"] == 1


def test_a_pull_request_stays_on_the_side_of_its_first_run(tmp_path: Path) -> None:
    recorded(tmp_path, "early", EARLY, {"a": CONFIRMED})
    recorded(tmp_path, "late", LATE, {"b": CONFIRMED})
    found = replay.run(tmp_path, {}, cut="2026-10-15", cap=None)
    assert (found["dev"]["posted"], found["test"]["posted"]) == (2, 0)


def test_a_noted_pull_request_leaves_the_test_split(tmp_path: Path) -> None:
    recorded(tmp_path / "runs", "early", EARLY, {"a": CONFIRMED})
    recorded(tmp_path / "runs", "late", LATE, {"b": CONFIRMED}, number=2)
    recorded(tmp_path / "runs", "later", LATE, {"c": CONFIRMED}, number=3)
    notes = {"n1": {"repo": "org/repo", "pr": 1}, "n2": {"repo": "org/repo", "pr": 2}}
    index = tmp_path / "team/index.json"
    disk.write(index, {"format": corpus.FORMAT, "notes": notes})
    exclude = replay.noted(index)
    found = replay.run(tmp_path / "runs", {}, cut="2026-10-15", cap=None, exclude=exclude)
    assert (found["dev"]["posted"], found["test"]["posted"]) == (1, 1)
    disk.write(tmp_path / "labels.json", {})
    argv = [
        "research",
        "eval-replay",
        str(tmp_path / "runs"),
        "--labels",
        str(tmp_path / "labels.json"),
    ]
    assert cli.main([*argv, "--cut", "2026-10-15", "--exclude-noted", str(index)]) == 0
    disk.write(index, notes)
    with pytest.raises(errors.Error):
        replay.noted(index)


def test_a_dropped_finding_never_counts_as_a_labeled_post(tmp_path: Path) -> None:
    recorded(tmp_path, "r1", EARLY, {"a": CONFIRMED, "b": REFUTED})
    found = replay.run(tmp_path, {"a": "real", "b": "rejected"}, cut="2026-10-15", cap=None)
    assert found["dev"]["labeled_precision"]["value"] == 1.0


def test_the_cap_counts_what_earlier_runs_of_the_pull_request_kept(tmp_path: Path) -> None:
    recorded(tmp_path, "second", "2026-10-02T00:00:00+00:00", {"b": CONFIRMED, "c": CONFIRMED})
    recorded(tmp_path, "first", EARLY, {"a": CONFIRMED})
    found = replay.run(tmp_path, {}, cut="2026-10-15", cap=2)
    assert found["dev"]["posted"] == 2
    assert found["dev"]["dropped_by_cause"] == {"over_budget": 1}


def test_disagreeing_pull_requests_widen_intervals(tmp_path: Path) -> None:
    def width(sizes: list[tuple[int, int]], at: Path) -> float:
        labels: dict[str, str] = {}
        for number, (real, rejected) in enumerate(sizes):
            ids = [f"{number}-{i}" for i in range(real + rejected)]
            labels |= dict.fromkeys(ids[:real], "real") | dict.fromkeys(ids[real:], "rejected")
            recorded(at, "r", EARLY, dict.fromkeys(ids, CONFIRMED), number=number)
        found = replay.run(at, labels, cut="2026-10-15", cap=None)
        low, high = found["dev"]["labeled_precision"]["interval"]
        assert found["level"] == 0.9
        return high - low

    clustered = width([(5, 0), (0, 5)], tmp_path / "clustered")
    spread = width([(1, 1)] * 5, tmp_path / "spread")
    assert clustered > spread


def test_labels_accept_bare_values_and_records() -> None:
    given = {"a": "real", "b": {"label": "rejected"}, "c": {"label": None}, "d": {}}
    assert replay.labeled(given) == {"a": "real", "b": "rejected"}


def test_eval_replay_prints_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    recorded(tmp_path / "runs", "r1", EARLY, {"a": CONFIRMED})
    disk.write(tmp_path / "labels.json", {"a": {"label": "real"}})
    argv = [
        "research",
        "eval-replay",
        str(tmp_path / "runs"),
        "--labels",
        str(tmp_path / "labels.json"),
    ]
    assert cli.main([*argv, "--cut", "2026-10-15", "--cap", "5"]) == 0
    assert json.loads(capsys.readouterr().out)["dev"]["posted"] == 1


def test_a_finding_counts_once_per_pull_request(tmp_path: Path) -> None:
    recorded(tmp_path, "first", EARLY, {"x": REFUTED})
    recorded(tmp_path, "second", "2026-10-02T00:00:00+00:00", {"x": CONFIRMED})
    found = replay.run(tmp_path, {"x": "real"}, cut="2026-10-15", cap=None)["dev"]
    assert (found["posted"], found["dropped_by_cause"]) == (1, {"refuted": 1})
    assert (found["recall_of_real"]["hits"], found["recall_of_real"]["of"]) == (1, 1)
    assert (found["labeled_precision"]["hits"], found["labeled_precision"]["of"]) == (1, 1)


def test_a_misworded_finding_returns_only_under_its_recorded_rewording(tmp_path: Path) -> None:
    misworded = CONFIRMED | {"as_written": {"supported": False, "reason": "overstates it"}}
    root = recorded(
        tmp_path, "r1", EARLY, dict.fromkeys(("reworded", "unrewritten", "notice"), misworded)
    )
    candidates = [{"id": i, "body": i} for i in ("reworded", "unrewritten", "notice")]
    candidates[2]["evidence"] = {"kind": "history"}
    disk.write(root / "challenger.json", {"post": candidates, "suppressed": []})
    again = {"verdicts": [{"id": i, **CONFIRMED} for i in ("reworded", "notice")]}
    disk.write(root / "verify-rewrite.json", again)
    disk.write(root / "crosscheck-rewrite.json", again)
    kept, dropped = replay.replayed(root)
    assert [c["id"] for c in kept] == ["reworded"]
    assert {x["id"]: x["cause"] for x in dropped} == {
        "unrewritten": "overclaimed",
        "notice": "overclaimed",
    }


def test_a_rewording_is_judged_by_the_numbers_it_states(tmp_path: Path) -> None:
    def said(number: str) -> dict:
        claim = {"id": "over", "claimed": number, "description": "bytes past the end"}
        return {"id": "f", "body": f"Reads {number} bytes past", "numeric_claims": [claim]}

    def judged(number: str) -> dict:
        check = {"id": "over", "claimed": number, "observed": "8", "relation": "eq"}
        return CONFIRMED | {"numeric_checks": [check | {"artifact": "evidence/proof.txt"}]}

    root = recorded(tmp_path, "r1", EARLY, {"f": judged("4")})
    disk.write(root / "challenger.json", {"post": [said("4")], "suppressed": []})
    again = {"verdicts": [{"id": "f", **judged("8")}]}
    disk.write(root / "verify-rewrite.json", again)
    disk.write(root / "crosscheck-rewrite.json", again)
    assert replay.replayed(root)[0] == []
    disk.write(verify.offered(root, "-rewrite"), [said("8")])
    assert [c["id"] for c in replay.replayed(root)[0]] == ["f"]


def test_a_rewording_misworded_again_returns_only_under_its_second_round(tmp_path: Path) -> None:
    misworded = CONFIRMED | {"as_written": {"supported": False, "reason": "overstates it"}}
    ids = ("second", "refuted", "unasked")
    root = recorded(tmp_path, "r1", EARLY, dict.fromkeys(ids, misworded))
    candidates = [{"id": i, "body": i} for i in ids]
    disk.write(root / "challenger.json", {"post": candidates, "suppressed": []})
    again = {"id": "refuted", "verdict": "dismiss", "reason": "disproved"}
    first = {"verdicts": [{"id": i, **misworded} for i in ("second", "unasked")] + [again]}
    disk.write(root / "verify-rewrite.json", first)
    second = {"verdicts": [{"id": i, **CONFIRMED} for i in ("second", "refuted")]}
    disk.write(root / "verify-rewrite-2.json", second)
    kept, dropped = replay.replayed(root)
    assert [c["id"] for c in kept] == ["second"]
    assert sorted(x["id"] for x in dropped) == ["refuted", "unasked"]


def test_eval_replay_rejects_a_malformed_cut(tmp_path: Path) -> None:
    disk.write(tmp_path / "labels.json", {})
    argv = ["research", "eval-replay", str(tmp_path), "--labels", str(tmp_path / "labels.json")]
    assert cli.main([*argv, "--cut", "15/10/2026"]) == 2


def test_a_recorded_team_keeps_a_finding_below_its_threshold(tmp_path: Path) -> None:
    cited = TRIVIAL | {
        "reference_refs": ["team"],
        "relevance": {"reportable": False, "reason": "cosmetic only", "team_notes": ["n0", "n1"]},
    }
    root = recorded(tmp_path, "r1", LATE, {"a": cited})
    assert replay.replayed(root)[0] == []
    notes = {"n0": {"reactor": "reviewer-a"}, "n1": {"reactor": "reviewer-a"}}
    disk.write(root / "team.json", {"corpus": "team", "author": "opener", "notes": notes})
    assert [c["id"] for c in replay.replayed(root)[0]] == ["a"]
