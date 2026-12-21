import shutil
from pathlib import Path
from typing import Any

import pytest

import checking
from oakagent import ledger, stages
from oakagent.basis import clock, disk, errors
from oakagent.checks import backfilled
from oakagent.review import backfill, defer, guard, recheck

KEY = "acme/widget#5"
HEAD = "a" * 40
PATCH = """diff --git a/src/lib.rs b/src/lib.rs
--- a/src/lib.rs
+++ b/src/lib.rs
@@ -1 +1,2 @@
 fn a() {}
+fn b() {}
"""


class Held:
    """An agent no check here runs: only the repository it holds is set."""

    def over(self, repository: Any) -> "Held":
        return self


def reviewed(world: checking.Bench, **entry: Any) -> Path:
    """Records a clean review of `HEAD` adopted from an earlier recipe, made before the guard and
    the recheck existed, and returns its folder."""
    root = world.root / "runs" / "acme-widget-pr5" / "old"
    (root / "head" / "src").mkdir(parents=True)
    (root / "head" / "src" / "lib.rs").write_text("fn a() {}\nfn b() {}\n")
    (root / "diff.patch").write_text(PATCH)
    disk.write(root / "final.json", {"post": [], "suppressed": []})
    disk.write(root / "triage.json", {"deep": True})
    snapshot = {
        "repo": "acme/widget",
        "number": 5,
        "head": HEAD,
        "base": "b" * 40,
        "base_ref": "main",
    }
    with world.ctx.store.document("state").mutate(ledger.empty()) as data:
        data.setdefault("reviewed", {})[KEY] = {
            "status": "clean",
            "head_sha": HEAD,
            "run_dir": str(root),
            "snapshot": snapshot,
            "recipe": world.pipeline.recipe,
            "adopted": {"from": ["c" * 64], "keeps_acks": False},
        } | entry
    return root


def due(root: Path) -> None:
    """Ends the wait after a failed try of the checks of the review at `root`."""
    disk.write(root / recheck.TRIES, disk.read(root / recheck.TRIES) | {"retry_at": clock.now()})


def another(world: checking.Bench, root: Path, number: int, **changes: Any) -> tuple[str, Path]:
    """Records the review at `root` again as one of the pull request `number`, in a folder of its
    own."""
    key, folder = f"acme/widget#{number}", root.with_name(f"other-{number}")
    shutil.copytree(root, folder)
    with world.ctx.store.document("state").mutate(ledger.empty()) as data:
        data["reviewed"][key] = data["reviewed"][KEY] | {"run_dir": str(folder)} | changes
    return key, folder


def entry(world: checking.Bench) -> dict[str, Any]:
    return world.document("state")["reviewed"][KEY]


def test_a_clean_review_gets_its_checks_and_may_carry_an_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    assert ledger.earlier_recipe(entry(world))
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == [KEY]
    assert (root / guard.RECORD).is_file()
    assert disk.read(root / recheck.RECORD, None) == {"verdicts": []}
    assert not ledger.earlier_recipe(entry(world))
    # Nothing is owed any more, so a second pass checks nothing.
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == []


def test_a_judge_that_could_not_run_leaves_the_ack_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)

    def unavailable(ctx: Any, run: Any, final: Any, seen: Any) -> None:
        disk.write(run.root / recheck.RECORD, {"status": "unavailable", "reason": "down"})

    judge = recheck.run
    monkeypatch.setattr(recheck, "run", unavailable)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == []
    assert (root / guard.RECORD).is_file()
    assert ledger.earlier_recipe(entry(world))
    # The judge is tried again once the wait is over, and its verdict lets the ACK rest on the
    # review.
    monkeypatch.setattr(recheck, "run", judge)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == []
    due(root)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == [KEY]
    assert disk.read(root / recheck.RECORD, None) == {"verdicts": []}


def test_a_recheck_a_deadline_cut_is_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    (root / "stages" / recheck.NAME).mkdir(parents=True)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == [KEY]
    assert disk.read(root / recheck.RECORD, None) == {"verdicts": []}


def test_a_review_whose_checks_fail_waits_behind_one_not_tried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    calls: list[Path] = []

    def failing(ctx: Any, entry: Any, root: Path) -> bool:
        calls.append(root)
        return False

    monkeypatch.setattr(backfill, "checked", failing)
    key, other = another(world, root, 6)
    heads = {KEY: HEAD, key: HEAD}
    backfill.backfill(world.ctx, heads, 1)
    due(root)
    backfill.backfill(world.ctx, heads, 1)
    assert calls == [root, other]


@pytest.mark.parametrize("adopted", [{}, {"adopted": None}], ids=["adopted", "reviewed today"])
def test_reviews_whose_checks_keep_failing_do_not_keep_the_others_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adopted: dict[str, Any]
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world, **adopted)
    third = dict([another(world, root, 6), another(world, root, 7)])
    good = list(third.values())[-1]
    calls: list[Path] = []

    def failing(ctx: Any, entry: Any, root: Path) -> bool:
        calls.append(root)
        return root == good

    monkeypatch.setattr(backfill, "checked", failing)
    heads = {KEY: HEAD, **dict.fromkeys(third, HEAD)}
    for _ in range(4):
        backfill.backfill(world.ctx, heads, 2)
    assert calls[:3] == [root, *third.values()] and calls.count(root) == 1


def test_each_failed_try_waits_longer_than_the_one_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {"tick": {"interval_secs": 900}}, Held())
    root = reviewed(world)
    monkeypatch.setattr(backfill, "checked", lambda *_: False)
    waits = []
    for _ in range(5):
        backfill.backfill(world.ctx, {KEY: HEAD}, 1)
        record = disk.read(root / recheck.TRIES)
        wait = clock.parse(record["retry_at"]) - clock.parse(record["tried"])
        waits.append(wait.total_seconds())
        due(root)
    assert waits == [900, 3600, 14400, 57600, 86400]


def test_a_deadline_that_cuts_the_checks_counts_as_a_try_and_ends_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)

    def cut(*_: Any) -> bool:
        raise errors.Expired("the run reached its deadline")

    monkeypatch.setattr(backfill, "checked", cut)
    with pytest.raises(errors.Expired):
        backfill.backfill(world.ctx, {KEY: HEAD}, 1)
    assert disk.read(root / recheck.TRIES)["failures"] == 1


def test_no_check_starts_once_the_days_tokens_are_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    monkeypatch.setattr(stages, "affordable", lambda *_: False)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == []
    assert not (root / guard.RECORD).exists() and not (root / recheck.TRIES).exists()


def test_every_run_that_covered_a_cut_head_gets_its_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    _, chunk = another(world, root, 6)
    record = {"head": HEAD, "runs": [str(root), str(chunk)], "files": {}}
    with world.ctx.store.document("state").mutate(ledger.empty()) as data:
        data["reviewed"][KEY]["coverage"] = record
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == [KEY]
    assert (chunk / guard.RECORD).is_file() and (root / guard.RECORD).is_file()


@pytest.mark.parametrize(
    ("changes", "head"),
    [({"status": "published"}, HEAD), ({}, "d" * 40)],
    ids=["findings posted", "head moved"],
)
def test_only_a_clean_review_of_the_current_head_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], head: str
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world, **changes)
    assert backfill.backfill(world.ctx, {KEY: head}, 10) == []
    assert not (root / guard.RECORD).exists()


def test_the_limit_bounds_the_reviews_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    reviewed(world)
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 0) == []


def test_a_dismissed_finding_no_live_loop_decided_is_decided_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {"ackloop": {"run": "live"}}, Held())
    root = reviewed(world)
    disk.write(root / guard.RECORD, {})
    disk.write(root / recheck.RECORD, {"verdicts": [{"id": "f1", "verdict": "confirm"}]})
    # A loop that was not live left its record and its stage folder.
    disk.write(root / defer.RECORD, {"run": "dry", "outcomes": []})
    (root / "stages" / defer.NAME).mkdir(parents=True)
    assert defer.held(root) == [recheck.DISMISSED]
    calls = []

    def decided(ctx: Any, run: Any, final: Any, seen: Any) -> None:
        assert not (run.root / "stages" / defer.NAME).exists()
        calls.append(run.root)
        outcome = {"id": "f1", "outcome": defer.BLOCKING}
        disk.write(run.root / defer.RECORD, {"run": "live", "outcomes": [outcome]})

    monkeypatch.setattr(defer, "run", decided)
    base = {"repo": {"full_name": "acme/widget"}, "sha": "b" * 40, "ref": "main"}
    queue = [{"number": 5, "head": {"sha": HEAD}, "base": base}]
    assert backfilled.run(world.pipeline, queue) == [(KEY, {"head": HEAD})]
    # The wait is now a finding its author answers, and nothing decides it a second time.
    assert defer.held(root) == [defer.FOUND]
    assert backfilled.run(world.pipeline, queue) == []
    assert calls == [root]


def test_a_dismissed_finding_waits_as_before_while_the_loop_is_not_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Held())
    root = reviewed(world)
    disk.write(root / guard.RECORD, {})
    disk.write(root / recheck.RECORD, {"verdicts": [{"id": "f1", "verdict": "confirm"}]})
    assert backfill.backfill(world.ctx, {KEY: HEAD}, 10) == []
    assert defer.held(root) == [recheck.DISMISSED]
