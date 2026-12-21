import dataclasses
import time
from pathlib import Path

import pytest

from oakagent import ledger as ledger_module
from oakagent.basis import errors, store
from oakagent.config import Mode
from oakagent.ledger import Ledger, Status
from oakagent.snapshot import Snapshot

RUN = Path("/home/someone/runs/1")
SNAP = Snapshot("acme/widget", 1, "head", "base", "main")


@pytest.fixture
def ledger(tmp_path):
    return Ledger(store.Disk(tmp_path))


def finish(ledger, status, snap=SNAP, recipe="r", mode=Mode.LIVE):
    ledger.finish(snap, recipe, RUN, status, mode=mode)


def test_snapshot_from_pr():
    pr = {
        "number": "7",
        "head": {"sha": "h"},
        "base": {"sha": "b", "ref": "main", "repo": {"full_name": "acme/docs"}},
    }
    snap = Snapshot.from_pr(pr)
    assert snap.key == "acme/docs#7"
    assert snap.as_dict() == {
        "repo": "acme/docs",
        "number": 7,
        "head": "h",
        "base": "b",
        "base_ref": "main",
    }


def test_backoff(ledger):
    now = time.time()
    ledger.failed(SNAP, "boom", recipe="r")
    retry = ledger.failed(SNAP, "boom", recipe="r")
    retry = ledger.failed(SNAP, "boom", recipe="r")
    assert retry - now == pytest.approx(900 * 4, abs=5)
    for _ in range(10):
        retry = ledger.failed(SNAP, "boom", recipe="r")
    assert retry - time.time() == pytest.approx(86400, abs=5)
    assert ledger.entry(SNAP.key)["failures"] == 13


def test_failures_defer_and_success_clears_them(ledger):
    ledger.failed(SNAP, "boom", recipe="r")
    assert ledger.deferred(SNAP)
    finish(ledger, Status.CLEAN)
    assert "retry_after" not in ledger.entry(SNAP.key)
    assert not ledger.deferred(SNAP)


def test_a_new_head_restarts_the_count(ledger):
    ledger.failed(SNAP, "boom", recipe="r")
    ledger.failed(SNAP, "boom", recipe="r")
    ledger.failed(Snapshot("acme/widget", 1, "new", "base", "main"), "boom", recipe="r")
    assert ledger.entry(SNAP.key)["failures"] == 1


def test_a_head_that_keeps_failing_waits_for_a_push(ledger, monkeypatch):
    for _ in range(ledger_module.MAX_FAILURES):
        assert not ledger.exhausted()
        ledger.failed(SNAP, "boom", recipe="r")
    monkeypatch.setattr(time, "time", lambda: float("inf"))
    assert ledger.deferred(SNAP)
    assert ledger.exhausted() == [SNAP.key]
    pushed = Snapshot("acme/widget", 1, "new", "base", "main")
    assert not ledger.deferred(pushed)
    ledger.failed(pushed, "boom", recipe="r")
    assert not ledger.exhausted()


def test_a_final_failure_waits_for_a_push_at_once(ledger):
    ledger.failed(SNAP, "the diff is over 64 MB", recipe="r", final=True)
    assert ledger.exhausted() == [SNAP.key] and ledger.deferred(SNAP)
    assert not ledger.deferred(Snapshot("acme/widget", 1, "new", "base", "main"))


def test_host_failures_back_off_and_exhaust_a_head_only_after_their_own_cap(ledger, monkeypatch):
    ledger.failed(SNAP, "boom", recipe="r")
    for _ in range(ledger_module.HOST_MAX_FAILURES - 1):
        retry = ledger.failed(SNAP, "killed for memory", recipe="r", host=True)
    assert retry - time.time() == pytest.approx(ledger_module.HOST_MAX_DELAY, abs=5)
    assert ledger.entry(SNAP.key)["failures"] == 1
    assert not ledger.exhausted()
    monkeypatch.setattr(time, "time", lambda: float("inf"))
    assert not ledger.deferred(SNAP)
    ledger.failed(SNAP, "killed for memory", recipe="r", host=True)
    assert ledger.exhausted() == [SNAP.key] and ledger.deferred(SNAP)
    pushed = Snapshot("acme/widget", 1, "new", "base", "main")
    ledger.failed(pushed, "killed for memory", recipe="r", host=True)
    assert not ledger.exhausted()


def test_a_success_clears_host_failures(ledger):
    ledger.failed(SNAP, "killed for memory", recipe="r", host=True)
    finish(ledger, Status.CLEAN)
    assert "host_failures" not in ledger.entry(SNAP.key)


def test_a_moved_base_keeps_the_backoff(ledger):
    moved = dataclasses.replace(SNAP, base="moved")
    ledger.failed(SNAP, "boom", recipe="r")
    assert ledger.deferred(moved)
    ledger.failed(moved, "boom", recipe="r")
    assert ledger.entry(SNAP.key)["failures"] == 2


def test_a_recipe_change_keeps_the_count_and_the_wait_for_a_push(ledger, monkeypatch):
    for _ in range(ledger_module.MAX_FAILURES):
        ledger.failed(SNAP, "boom", recipe="r")
    monkeypatch.setattr(time, "time", lambda: float("inf"))
    assert ledger.deferred(SNAP)
    assert not ledger.rereview(SNAP, "other")
    ledger.failed(SNAP, "boom", recipe="other")
    assert ledger.entry(SNAP.key)["failures"] == ledger_module.MAX_FAILURES + 1


def test_a_failed_run_for_more_of_a_reviewed_head_leaves_its_review(ledger):
    finish(ledger, Status.PUBLISHED)
    before = ledger.entry(SNAP.key)
    assert ledger.chunk_failed(SNAP, "the provider is down") > time.time()
    after = ledger.entry(SNAP.key)
    assert ledger.reviewed(SNAP, "r") and ledger.deferred(SNAP)
    assert (after["status"], after["run_dir"]) == (before["status"], before["run_dir"])
    assert after["chunk_failures"] == 1 and "failures" not in after
    # A pushed head is not held back by the earlier head's chunk.
    assert not ledger.deferred(Snapshot("acme/widget", 1, "new", "base", "main"))
    finish(ledger, Status.PUBLISHED)
    assert not ledger.deferred(SNAP) and "chunk_failures" not in ledger.entry(SNAP.key)


def test_reviewed_respects_recipe(ledger):
    finish(ledger, Status.CLEAN)
    assert ledger.reviewed(SNAP, "r")
    assert not ledger.reviewed(SNAP, "other")
    assert not ledger.reviewed(Snapshot("acme/widget", 1, "new", "base", "main"), "r")


def test_a_base_that_moved_alone_is_no_new_review(ledger):
    finish(ledger, Status.PUBLISHED)
    assert ledger.reviewed(Snapshot("acme/widget", 1, "head", "newbase", "main"), "r")
    assert ledger.reviewed(Snapshot("acme/widget", 1, "head", "newbase", "parent"), "r")


def test_pending_is_not_reviewed_and_published_is_idempotent(ledger):
    finish(ledger, Status.PENDING)
    assert not ledger.reviewed(SNAP, "r")
    for _ in range(2):
        ledger.published(SNAP, 10, "marker", [{"path": "a.rs"}])
    assert ledger.reviewed(SNAP, "r")
    assert len(ledger.publications()) == 1
    assert ledger.entry(SNAP.key)["review_id"] == 10
    assert ledger.entry(SNAP.key)["posted"] == 1


@pytest.mark.parametrize("later", ["clean", "failed"])
def test_a_later_review_that_posts_nothing_counts_no_comments(ledger, later):
    finish(ledger, Status.PENDING)
    ledger.published(SNAP, 10, "marker", [{"path": "a.rs"}, {"path": "b.rs"}])
    after = dataclasses.replace(SNAP, head="later")
    if later == "clean":
        finish(ledger, Status.CLEAN, snap=after)
    else:
        ledger.failed(after, "boom")
    assert "posted" not in ledger.entry(SNAP.key)


def test_dry_pending_counts_only_for_dry_runs(ledger):
    finish(ledger, Status.PENDING, mode=Mode.DRY)
    assert ledger.reviewed(SNAP, "r", mode=Mode.DRY)
    assert not ledger.reviewed(SNAP, "r")
    assert ledger.priority(SNAP) == 1


def test_dry_run_keeps_a_live_pending_result(ledger):
    finish(ledger, Status.PENDING)
    finish(ledger, Status.CLEAN, mode=Mode.DRY)
    assert ledger.entry(SNAP.key)["status"] == "pending"
    assert not ledger.entry(SNAP.key)["dry_run"]


def test_priority_prefers_pending_then_unseen_heads(ledger):
    assert ledger.priority(SNAP) == 1
    finish(ledger, Status.CLEAN)
    assert ledger.priority(Snapshot("acme/widget", 1, "head", "newbase", "main")) == 2
    assert ledger.priority(Snapshot("acme/widget", 1, "newhead", "base", "main")) == 1
    finish(ledger, Status.PENDING)
    assert ledger.priority(SNAP) == 0


def test_coverage_merges_within_a_head(ledger):
    ledger.finish(
        SNAP, "r", RUN, Status.CLEAN, mode=Mode.LIVE, coverage={"files": {"a.rs": {"done": True}}}
    )
    ledger.cover(SNAP, {"note": {"review_id": 1}})
    assert ledger.entry(SNAP.key)["coverage"] == {
        "head": "head",
        "files": {"a.rs": {"done": True}},
        "note": {"review_id": 1},
    }


def test_coverage_of_another_head_is_replaced(ledger):
    ledger.cover(SNAP, {"note": {"review_id": 1}})
    ledger.cover(dataclasses.replace(SNAP, head="next"), {"files": {}})
    assert ledger.entry(SNAP.key)["coverage"] == {"head": "next", "files": {}}


def test_a_replaced_record_keeps_its_files_as_the_earlier_progress(ledger):
    done = {"a.rs": {"digest": "d", "done": True}}
    ledger.cover(SNAP, {"files": done})
    ledger.cover(dataclasses.replace(SNAP, head="next"), {"note": {"review_id": 1}})
    ledger.cover(dataclasses.replace(SNAP, head="last"), {"note": {"review_id": 2}})
    assert ledger.entry(SNAP.key)["coverage"] == {
        "head": "last",
        "earlier": done,
        "note": {"review_id": 2},
    }


def test_a_replaced_record_keeps_the_version_of_its_files(ledger):
    ledger.cover(SNAP, {"files": {}, "version": 2})
    ledger.cover(dataclasses.replace(SNAP, head="next"), {"note": {"review_id": 1}})
    assert ledger.entry(SNAP.key)["coverage"]["version"] == 2


def test_a_publication_records_its_note(ledger):
    finish(ledger, Status.PENDING)
    ledger.published(SNAP, 7, "m", [], note={"commits": 9, "sampled": 6, "full": False})
    assert ledger.entry(SNAP.key)["coverage"]["note"]["commits"] == 9


def test_finishing_without_coverage_leaves_it(ledger):
    ledger.cover(SNAP, {"files": {}})
    finish(ledger, Status.CLEAN)
    assert ledger.entry(SNAP.key)["coverage"] == {"head": "head", "files": {}}


def test_malformed_state_is_not_replaced(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{broken")
    with pytest.raises(ValueError):
        finish(Ledger(store.Disk(tmp_path)), Status.CLEAN)
    assert path.read_text() == "{broken"
    path.write_text('{"reviewed": []}')
    with pytest.raises(errors.Error):
        finish(Ledger(store.Disk(tmp_path)), Status.CLEAN)


def test_published_without_finish_raises(ledger):
    with pytest.raises(errors.Error):
        ledger.published(SNAP, 1, "m", [])
    assert ledger.publications() == []
    assert ledger.entry(SNAP.key) == {}


def test_published_for_other_head_raises(ledger):
    finish(ledger, Status.PENDING)
    with pytest.raises(errors.Error):
        ledger.published(Snapshot("acme/widget", 1, "new", "base", "main"), 1, "m", [])
    assert ledger.publications() == []
    assert ledger.entry(SNAP.key)["status"] == "pending"


def test_published_can_leave_the_entry_pending(ledger):
    finish(ledger, Status.PENDING)
    ledger.published(SNAP, 3, "m", [{"path": "a.rs"}], status=Status.PENDING)
    assert ledger.entry(SNAP.key)["status"] == "pending"
    assert ledger.entry(SNAP.key)["posted"] == 1
    assert not ledger.reviewed(SNAP, "r")
    ledger.published(SNAP, 3, "m", [{"path": "a.rs"}])
    assert ledger.reviewed(SNAP, "r")


def test_a_finished_review_at_this_head_names_its_run(tmp_path: Path) -> None:
    run = tmp_path / "run"
    (run / "head").mkdir(parents=True)
    entry = {"head_sha": "head", "status": "pending", "run_dir": str(run)}
    assert ledger_module.reviewed_run(entry, "head", ("head",)) == run
    assert ledger_module.reviewed_run(entry, "other", ("head",)) is None
    assert ledger_module.reviewed_run({**entry, "status": "failed"}, "head") is None
    assert ledger_module.reviewed_run(entry, "head", ("diff.patch",)) is None
    assert ledger_module.reviewed_run({**entry, "run_dir": ""}, "head") is None


def test_a_missing_run_folder_is_not_a_review(tmp_path: Path) -> None:
    entry = {"head_sha": "head", "status": "clean", "run_dir": str(tmp_path / "gone")}
    assert ledger_module.reviewed_run(entry, "head") is None


def test_a_pull_request_no_listing_found_open_is_forgotten(ledger, monkeypatch):
    def at(moment: str) -> None:
        monkeypatch.setattr(ledger_module.clock, "now", lambda: moment)

    other = dataclasses.replace(SNAP, number=2)
    at("2026-01-01T00:00:00+00:00")
    for snap in (SNAP, other):
        finish(ledger, Status.PENDING, snap)
        ledger.published(snap, snap.number, f"m{snap.number}", [{"body": "x"}])
    assert ledger.prune(30) is None
    at("2026-03-01T00:00:00+00:00")
    ledger.listed([SNAP.repo], [other.key, "acme/widget#3"])
    assert ledger.prune(0) is None
    assert ledger.prune(30) == {other.key, "acme/widget#3"}
    assert ledger.keys() == [other.key]
    assert [p["key"] for p in ledger.publications()] == [other.key]
    at("2026-03-20T00:00:00+00:00")
    ledger.listed([SNAP.repo], [other.key])
    assert ledger.prune(30) == {other.key, "acme/widget#3"}
    at("2026-04-20T00:00:00+00:00")
    ledger.listed([SNAP.repo], [])
    assert ledger.prune(30) == set()
    assert (ledger.keys(), ledger.publications()) == ([], [])


def test_only_a_listing_of_its_own_repository_forgets_a_pull_request(ledger, monkeypatch):
    def at(moment: str) -> None:
        monkeypatch.setattr(ledger_module.clock, "now", lambda: moment)

    other = dataclasses.replace(SNAP, repo="acme/docs")
    at("2026-01-01T00:00:00+00:00")
    for snap in (SNAP, other):
        finish(ledger, Status.PENDING, snap)
    assert ledger.prune(30) is None
    ledger.listed([SNAP.repo, other.repo], [SNAP.key, other.key])
    at("2026-03-01T00:00:00+00:00")
    ledger.listed([SNAP.repo], [])
    assert ledger.prune(30) == {other.key}
    assert ledger.keys() == [other.key]
