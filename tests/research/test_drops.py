import base64
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent.basis import disk, errors, github
from oakagent.checks import claims
from oakagent.research import drops, judges

HEAD = "a" * 40
THEN = "fn total() {\n    let total = price * count;\n}\n"
FINAL = "fn total() {\n    let total = price.checked_mul(count)?;\n}\n"
IMPLEMENTED = {
    "verdict": "implemented",
    "reason": "the product is checked now",
    "evidence": "src/a.rs:2",
    "quote": "let total = price.checked_mul(count)?;",
}
CONFIRMED = {
    "verdict": "confirm",
    "reason": "read the code",
    "artifact": "evidence/proof.txt",
    "checked_against_code": True,
    "as_written": {"supported": True, "reason": "as stated"},
    "relevance": {"reportable": True, "reason": "breaks callers"},
}


class Forge:
    """Closed pull requests, merged unless a test says otherwise, and one file at each commit."""

    def __init__(self) -> None:
        self.files: dict[str, str | None] = {HEAD: THEN, "h": FINAL}
        self.merged = {1: True, 2: True}
        self.gone: set[int] = set()
        self.asked: list[str] = []

    def get(self, path: str) -> Any:
        self.asked.append(path)
        if "/pulls/" in path:
            number = int(path.rsplit("/", 1)[1])
            if number in self.gone:
                raise github.APIError("not found", status=404)
            return {
                "state": "closed",
                "merged_at": "2026-10-01T00:00:00Z" if self.merged.get(number, True) else None,
                "head": {"sha": "h"},
                "base": {"repo": {"private": False}},
            }
        found = self.files.get(path.rsplit("ref=", 1)[-1])
        if found is None:
            raise github.APIError("not found", status=404)
        return {"content": base64.b64encode(found.encode()).decode()}

    def within(self, deadline: Any) -> "Forge":
        return self


class Reader:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls = 0

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return validate(self.answer, inputs), None


def finding(id: str, **extra: Any) -> dict[str, Any]:
    return {"id": id, "path": "src/a.rs", "line": 2, "title": id, "body": f"finding {id}"} | extra


def recorded(runs: Path, name: str, number: int = 1, **found: Any) -> Path:
    """A finished run where the curator drops d, the challenger c, the verifier b."""
    root = runs / f"org-repo-pr{number}" / name
    snapshot = {"repo": "org/repo", "number": number, "head": HEAD}
    disk.write(root / "manifest.json", {"snapshot": snapshot, "created_at": "x", "run_id": name})
    every = [found.get(i) or finding(i) for i in "abcd"]
    disk.write(root / "candidates.json", {"post": every, "suppressed": []})
    disk.write(root / "curator.json", {"post": every[:3], "suppressed": []})
    disk.write(root / "challenger.json", {"post": every[:2], "suppressed": []})
    refuted = {"verdict": "dismiss", "reason": "the guard exists"}
    disk.write(
        root / "verify.json",
        {"verdicts": [{"id": "a", **CONFIRMED}, {"id": "b", **refuted}]},
    )
    disk.write(root / "crosscheck.json", {"verdicts": [{"id": "a", **CONFIRMED}]})
    disk.write(root / "final.json", {"post": every[:1], "suppressed": []})
    return root


class Second:
    """The other model, which gives every reading `verdict`."""

    def __init__(self) -> None:
        self.verdict, self.asked = "confirm", 0

    def crossed(self, ctx: Any, inputs: Path, name: str, ids: Any, **kw: Any) -> Any:
        self.asked += 1
        return {i: {"verdict": self.verdict, "reason": "read the code", "by": "codex"} for i in ids}


@pytest.fixture(autouse=True)
def second(monkeypatch: pytest.MonkeyPatch) -> Second:
    other = Second()
    monkeypatch.setattr(claims, "crossed", other.crossed)
    return other


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, None, github=cast(Any, Forge()))


def read(world: Bench, answer: Any, **kw: Any) -> tuple[dict[str, Any], Reader]:
    reader = Reader(answer)
    world.rebuild({}, reader)
    return drops.read(world.ctx, world.root / "runs", **kw), reader


def held(world: Bench) -> dict[str, Any]:
    return world.document(judges.DROPS)


def test_each_judge_s_drops_are_read_against_the_merged_head(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    summary, reader = read(world, IMPLEMENTED, seed=7)
    assert reader.calls == 3
    readings = held(world)["readings"]
    assert {r["finding"]: r["judge"] for r in readings.values()} == {
        "d": "curator",
        "c": "challenger",
        "b": "verifier",
    }
    reading = readings["org/repo#1:r1:d"]
    assert reading | IMPLEMENTED == reading
    assert (reading["seed"], reading["then"], reading["final"]) == (7, HEAD, "h")
    assert summary["curator"] == {"dropped": 1, "merged": 1, "sampled": 1, "read": 1}
    assert summary["crosscheck"] == {"dropped": 0, "merged": 0, "sampled": 0, "read": 0}
    assert not any(p.endswith(("/comments", "/reviews")) for p in world.github.asked)


def test_only_merged_pull_requests_are_read_each_asked_once(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    recorded(world.root / "runs", "r2")
    recorded(world.root / "runs", "r3", number=2)
    cast(Any, world.github).merged[2] = False
    summary, reader = read(world, IMPLEMENTED)
    assert summary["curator"] == {"dropped": 2, "merged": 1, "sampled": 1, "read": 1}
    assert reader.calls == 3
    pulls = [p for p in world.github.asked if "/pulls/" in p]
    assert sorted(pulls) == ["/repos/org/repo/pulls/1", "/repos/org/repo/pulls/2"]


def test_the_sample_per_judge_is_bounded_seeded_and_kept(world: Bench) -> None:
    for number in (1, 2, 3):
        recorded(world.root / "runs", "r1", number=number)
    summary, reader = read(world, IMPLEMENTED, per_judge=2, seed=3)
    assert summary["curator"] == {"dropped": 3, "merged": 3, "sampled": 2, "read": 2}
    first = held(world)["sample"]
    again, reader = read(world, IMPLEMENTED, per_judge=2, seed=3)
    assert (held(world)["sample"], reader.calls) == (first, 0)
    assert again["curator"]["read"] == 0
    assert (held(world)["seed"], held(world)["per_judge"]) == (3, 2)


def test_what_was_already_said_is_not_sampled(world: Bench) -> None:
    cover = {"comment": 7, "quote": "said"}
    for name in ("r1", "r2"):
        root = recorded(world.root / "runs", name)
        curated = disk.read(root / "curator.json")
        curated["suppressed"] = [{"id": "d", "finding": "d", "reason": "said", "covered_by": cover}]
        disk.write(root / "curator.json", curated)
        disk.write(root / "final.json", {"post": [finding(i) for i in "abc"]})
    summary, _ = read(world, IMPLEMENTED)
    assert summary["curator"]["dropped"] == 0
    assert summary["challenger"]["dropped"] == 0
    assert summary["verifier"]["dropped"] == 0


def test_a_line_left_as_it_was_is_unchanged_without_a_reading(world: Bench) -> None:
    cast(Any, world.github).files["h"] = THEN
    recorded(world.root / "runs", "r1")
    _, reader = read(world, IMPLEMENTED)
    assert reader.calls == 0
    verdicts = {r["verdict"] for r in held(world)["readings"].values()}
    assert verdicts == {"unchanged"}


def test_a_finding_with_no_place_is_not_sampled(world: Bench) -> None:
    recorded(world.root / "runs", "r1", d=finding("d", scope="pr"), c=finding("c", path=None))
    summary, _ = read(world, IMPLEMENTED)
    assert summary["curator"] == {"dropped": 1, "merged": 0, "sampled": 0, "read": 0}
    assert summary["challenger"]["merged"] == 0


@pytest.mark.parametrize(
    "answer", [errors.Error("timed out"), {"verdict": "rejected", "reason": "r", "quote": "x"}]
)
def test_a_failed_reading_is_kept_and_tried_again(world: Bench, answer: Any) -> None:
    recorded(world.root / "runs", "r1")
    read(world, answer)
    verdicts = {r["verdict"] for r in held(world)["readings"].values()}
    assert verdicts == {"failed"}
    _, reader = read(world, IMPLEMENTED)
    assert reader.calls == 3
    assert {r["verdict"] for r in held(world)["readings"].values()} == {"implemented"}


def test_a_bug_in_one_reading_does_not_stop_the_others(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    read(world, KeyError("verdict"))
    assert {r["verdict"] for r in held(world)["readings"].values()} == {"failed"}


def test_a_sample_reads_at_least_one_finding_per_judge(world: Bench) -> None:
    with pytest.raises(errors.Error, match="at least one"):
        read(world, IMPLEMENTED, per_judge=0)


def test_a_pull_request_that_cannot_be_read_counts_as_unmerged(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    recorded(world.root / "runs", "r2", number=2)
    cast(Any, world.github).gone.add(2)
    summary, reader = read(world, IMPLEMENTED)
    assert summary["curator"] == {"dropped": 2, "merged": 1, "sampled": 1, "read": 1}
    assert reader.calls == 3
    assert all(k.startswith("org/repo#1:") for k in held(world)["readings"])


def test_a_merged_pull_request_is_asked_once_across_runs(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    recorded(world.root / "runs", "r2", number=2)
    forge = cast(Any, world.github)
    forge.merged[2] = False
    read(world, IMPLEMENTED)
    forge.asked.clear()
    read(world, IMPLEMENTED)
    assert [p for p in forge.asked if "/pulls/" in p] == ["/repos/org/repo/pulls/2"]
    assert held(world)["pulls"]["org/repo#1"]["head"] == {"sha": "h"}


def test_a_finding_dropped_again_by_a_re_review_is_one_drop(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    recorded(world.root / "runs", "r2")
    summary, _ = read(world, IMPLEMENTED)
    assert summary["curator"] == {"dropped": 1, "merged": 1, "sampled": 1, "read": 1}
    assert list(held(world)["sample"]["curator"]) == ["org/repo#1:r1:d"]
    recorded(world.root / "runs", "r3", d=finding("d", title="another"))
    summary, _ = read(world, IMPLEMENTED)
    assert summary["curator"]["dropped"] == 2


def test_a_merged_finding_is_never_read_as_dropped(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    merge = {"id": "d", "finding": "d", "reason": "same as a", "merged_into": "a"}
    disk.write(root / "curator.json", {"post": [finding(i) for i in "abc"], "suppressed": [merge]})
    assert [name for _, name, *_ in drops.dropped(tmp_path)] == ["challenger", "verifier"]


def test_an_implemented_drop_the_second_model_doubts_is_unclear(
    world: Bench, second: Second
) -> None:
    recorded(world.root / "runs", "r1")
    second.verdict = "dismiss"
    read(world, IMPLEMENTED)
    assert second.asked == 3
    assert {r["verdict"] for r in held(world)["readings"].values()} == {"unclear"}


def test_a_drop_read_as_implemented_by_one_model_is_read_again(world: Bench) -> None:
    recorded(world.root / "runs", "r1")
    read(world, IMPLEMENTED)
    with world.ctx.store.document(judges.DROPS).mutate({}) as saved:
        del saved["readings"]["org/repo#1:r1:d"]["crossed"]
    [curator, *_] = judges.report(world.root / "runs", world.ctx.store)["drops"]["stages"]
    assert (curator["unread"], curator["settled"]) == (1, 0)
    _, reader = read(world, IMPLEMENTED)
    assert reader.calls == 1
