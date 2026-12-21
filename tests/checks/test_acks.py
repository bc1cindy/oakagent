import dataclasses
import datetime as dt
import shutil
from pathlib import Path
from typing import Any

import pytest

import checking
import world as worlds
from checking import BASE, REPO, Bench, Forge
from oakagent import ledger
from oakagent.basis import clock, disk, errors, github, once, repository, text
from oakagent.checks import (
    acks,
    claims,
    commit_messages,
    decisions,
    description,
    followup,
    retried,
)
from oakagent.config import Mode
from oakagent.review import coverage, defer, guard, publish, recheck
from oakagent.review.pipeline import Outcome
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

HEAD = "a" * 40


def moment(**ago: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(**ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


OLD = moment(days=2)
NEW = moment()
SETTINGS: dict[str, Any] = {"ack": {"run": "live"}, "ask": {"people": {"bob": ["bob"]}}}


class Agent:
    def __init__(self, verdicts: dict[str, Any] | None = None) -> None:
        self.verdicts = verdicts or {}

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        return validate({"points": self.verdicts}, inputs), inputs

    def over(self, repository: Any) -> "Agent":
        return self


def patches(monkeypatch: pytest.MonkeyPatch, ids: list[str]) -> None:
    class Git:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def git(self, *args: str) -> str:
            return ""

        def merge_base(self, base: str, head: str) -> str:
            return "m"

        def patch_ids(self, base: str, head: str) -> dict[str, str]:
            return {k: k for k in ids}

    monkeypatch.setattr(repository, "Repository", Git)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    patches(monkeypatch, ["p1"])
    return checking.bench(tmp_path, monkeypatch, SETTINGS, Agent(), github=Forge())


def review(
    world: Bench,
    head: str = HEAD,
    *,
    pushed: str = OLD,
    seen: str = OLD,
    post: tuple = (),
    commits: int = 2,
    deep: bool = True,
    verdicts: tuple = (),
    number: int = 5,
    extra: dict[str, Any] | None = None,
) -> tuple[Snapshot, Run, dict]:
    """A reviewed pull request whose head the harness first saw at `seen`."""
    snapshot = Snapshot(REPO, number, head, BASE, "main")
    root = world.ctx.home / "runs" / f"acme-widget-pr{number}" / head[:8]
    (root / "head").mkdir(parents=True, exist_ok=True)
    disk.write(root / "final.json", {"post": list(post), "suppressed": []})
    disk.write(root / "triage.json", {"deep": deep})
    disk.write(root / "verify.json", {"verdicts": list(verdicts)})
    disk.write(root / "guard.json", {})
    disk.write(root / "recheck.json", {"verdicts": []})
    dated = [{"commit": {"committer": {"date": pushed}}}]
    shas = [{"sha": f"{i:040x}"} | dated[0] for i in range(commits - 1)]
    disk.write(root / "commits.json", [*shas, {"sha": head} | dated[0]])
    recipe = world.pipeline.recipe
    state = ledger.Status.PENDING if post else ledger.Status.CLEAN
    world.ctx.ledger.finish(snapshot, recipe, root, state, mode=Mode.LIVE)
    with world.ctx.store.document("heads-seen").mutate({}) as stamps:
        stamps[f"{snapshot.key}@{head}"] = seen
    # The follow-up check read the head and left nothing open.
    with world.ctx.store.document("followups").mutate({}) as record:
        checked = {"head": head, "open": [], "read": []}
        record.setdefault(snapshot.key, {"verdicts": {}})["checked"] = checked
    pr = {
        "number": number,
        "draft": False,
        "user": {"login": "carol"},
        "head": {"sha": head},
        "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
    } | (extra or {})
    return snapshot, Run(root, snapshot, recipe), pr


def blockers(world: Bench, run: Run, snapshot: Snapshot, pr: dict) -> list[str]:
    return acks.blockers(world.pipeline, run, snapshot, pr)


def test_only_a_complete_clean_settled_review_is_acked(world: Bench) -> None:
    snap, run, pr = review(world)
    assert blockers(world, run, snap, pr) == []


@pytest.mark.parametrize("record", ["guard.json", "recheck.json"])
def test_a_review_missing_its_guard_or_recheck_record_holds_the_ack(
    world: Bench, record: str
) -> None:
    snap, run, pr = review(world)
    (run.root / record).unlink()
    assert blockers(world, run, snap, pr) == [acks.UNRECORDED]


def test_a_failed_check_of_the_branch_s_history_holds_the_ack(world: Bench) -> None:
    snap, run, pr = review(world)
    disk.write(run.root / "freshness.json", {"pairs": [], "failed": {"supersession": "no verdict"}})
    assert blockers(world, run, snap, pr) == [acks.HISTORY]
    assert acks.HISTORY in acks.RETRY


def deferred(run: Run, *outcomes: dict[str, Any], mode: str = "live", **more: Any) -> None:
    """A blind judge that found each of `outcomes` real, and the record that decided them."""
    verdicts = [{"id": o["id"], "verdict": "confirm", "reason": "r"} for o in outcomes]
    disk.write(run.root / "recheck.json", {"verdicts": verdicts})
    disk.write(run.root / defer.RECORD, {"run": mode, "outcomes": list(outcomes)} | more)


@pytest.mark.parametrize(
    ("outcome", "more", "reasons"),
    [
        (defer.BLOCKING, {}, [acks.FOUND]),
        (defer.BLOCKING, {"settled": {"f1": "acme/widget#5:9"}}, []),
        (defer.NOTED, {}, [defer.UNPOSTED]),
        (defer.NOTED, {"posts": {"f1": {"comment_id": 3}}}, []),
        (defer.FOLLOWED, {}, []),
    ],
)
def test_a_dismissed_finding_holds_the_ack_as_its_recorded_outcome_says(
    world: Bench, outcome: str, more: dict[str, Any], reasons: list[str]
) -> None:
    snap, run, pr = review(world)
    deferred(run, {"id": "f1", "outcome": outcome}, **more)
    assert blockers(world, run, snap, pr) == reasons


def test_a_dismissed_finding_recorded_dry_holds_the_ack_unposted(world: Bench) -> None:
    snap, run, pr = review(world)
    deferred(run, {"id": "f1", "outcome": defer.NOTED}, mode="dry")
    assert blockers(world, run, snap, pr) == [recheck.DISMISSED]
    (run.root / defer.RECORD).unlink()
    assert blockers(world, run, snap, pr) == [recheck.DISMISSED]


def test_a_finding_that_follows_a_thread_waits_on_it_as_a_review_point(world: Bench) -> None:
    snap, run, pr = review(world)
    deferred(run, {"id": "f1", "outcome": defer.FOLLOWED, "thread": 41})
    entry = world.ctx.ledger.entry(snap.key)
    assert acks.followed(world.ctx, entry, run.root, pr) == []
    with world.ctx.store.document("followups").mutate({}) as record:
        record[snap.key]["checked"] |= {"open": ["thread-41"], "read": ["thread-41"]}
    assert acks.followed(world.ctx, entry, run.root, pr) == [acks.opened(1), defer.FOLLOWS]


@pytest.mark.parametrize(
    ("adopted", "reasons"),
    [
        ({"from": ["0" * 64], "keeps_acks": False}, [acks.EARLIER]),
        ({"from": "0" * 64}, [acks.EARLIER]),
        ({"from": ["0" * 64], "keeps_acks": True}, []),
    ],
    ids=["may-add-findings", "before-the-list", "keeps-acks"],
)
def test_a_review_adopted_from_an_earlier_recipe_acks_only_when_it_kept_acks(
    world: Bench, adopted: dict[str, Any], reasons: list[str]
) -> None:
    snap, run, pr = review(world)
    with world.ctx.store.document("state").mutate({}) as data:
        data["reviewed"][snap.key]["adopted"] = adopted
    assert blockers(world, run, snap, pr) == reasons


def test_a_review_whose_list_of_commits_lacks_the_head_waits(world: Bench) -> None:
    snap, run, pr = review(world)
    disk.write(run.root / "commits.json", [{"sha": "e" * 40}])
    assert acks.UNREVIEWED in blockers(world, run, snap, pr)


UNREVIEWED = "not every commit was reviewed"
FOUND = "the review has findings or failed"
COVERED = ({"b.rs": "b\n"}, {"c.rs": "c\n"}, {"a.rs": "new\n"})


def cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, on: bool = True, **settings: Any
) -> worlds.World:
    """A pull request of three commits, cut to its newest, whose reviews confirm nothing."""
    review = {"max_commits_per_pr": 1, "coverage": on, "coverage_chunk_files": 1, **settings}
    w = worlds.build(tmp_path, monkeypatch, {"review": review}, changes=COVERED)
    w.agent.supported = False
    return w


def waits(w: worlds.World) -> set[str]:
    """The reasons an ACK of the head waits on that the runs reviewed at it decide."""
    entry = w.ctx.ledger.entry(w.snapshot.key)
    run = Run(Path(entry["run_dir"]), w.snapshot, entry["recipe"])
    pr = w.github.get(f"/repos/{REPO}/pulls/1")
    reasons = acks.blockers(w.pipeline, run, w.snapshot, pr)
    return {FOUND, UNREVIEWED, acks.TRIVIAL, "a verification was inconclusive"} & set(reasons)


def review_all(w: worlds.World, times: int = 3) -> None:
    for _ in range(times):
        w.pipeline.review(REPO, 1)


def test_a_cut_head_gets_no_ack_without_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch, on=False)
    review_all(w)
    assert waits(w) == {UNREVIEWED}


def test_a_fully_covered_clean_head_may_get_an_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    review_all(w, 2)
    assert waits(w) == {UNREVIEWED}
    w.pipeline.review(REPO, 1)
    assert len(w.ctx.ledger.entry(w.snapshot.key)["coverage"]["runs"]) == 3
    assert waits(w) == set()


def test_a_head_run_with_findings_blocks_the_ack_of_clean_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    w.agent.supported = True
    w.pipeline.review(REPO, 1)
    w.agent.supported = False
    review_all(w, 2)
    assert not coverage.owed(w.ctx, w.snapshot)
    assert waits(w) == {FOUND}


def test_a_chunk_with_findings_blocks_the_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    w.pipeline.review(REPO, 1)
    w.agent.supported = True
    w.pipeline.review(REPO, 1)
    w.agent.supported = False
    w.pipeline.review(REPO, 1)
    assert not coverage.owed(w.ctx, w.snapshot)
    assert waits(w) == {FOUND}


def test_a_failed_chunk_covered_again_may_get_an_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    w.pipeline.review(REPO, 1)
    w.agent.script["review-curate"] = lambda work, prompt: (_ for _ in ()).throw(
        errors.ContractError("curator down")
    )
    with pytest.raises(errors.ContractError):
        w.pipeline.review(REPO, 1)
    del w.agent.script["review-curate"]
    review_all(w)
    assert not coverage.owed(w.ctx, w.snapshot)
    assert waits(w) == set()


def claimed(work: Path, prompt: str) -> dict[str, Any]:
    """A chunk's samples find a defect of their own."""
    result = worlds.Reviewer.sample(work, prompt)
    if "coverage-" in str(work):
        [found] = result["post"]
        found.update(path="b.rs", quote="b", body="defect in b.rs")
        found["evidence"]["claim"] = "defect in b.rs"
    return result


def test_a_chunk_finding_on_a_file_a_push_carried_over_blocks_the_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = {"coverage_chunk_files": 10, "coverage_max_findings_per_pr": 1}
    w = cut(tmp_path, monkeypatch, **review)
    w.agent.supported = True
    sampled = w.agent.script["review-commit"]
    w.agent.script["review-commit"] = claimed
    assert w.pipeline.review(REPO, 1) is Outcome.PUBLISHED
    assert w.pipeline.review(REPO, 1) is Outcome.COVERED
    worlds.push(w, ({"a.rs": "newer\n"},))
    w.agent.script["review-commit"] = sampled
    w.agent.supported = False
    review_all(w, 2)
    assert not coverage.owed(w.ctx, w.snapshot)
    assert waits(w) == {FOUND}


def test_a_head_run_again_during_coverage_blocks_the_ack_with_its_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    review_all(w, 2)
    w.agent.supported = True
    assert w.pipeline.review(REPO, 1, force=True) is Outcome.PUBLISHED
    w.agent.supported = False
    w.pipeline.review(REPO, 1)
    assert not coverage.owed(w.ctx, w.snapshot)
    assert waits(w) == {FOUND}


def test_a_head_run_after_complete_coverage_blocks_the_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    review_all(w)
    assert waits(w) == set()
    w.pipeline.review(REPO, 1, force=True)
    assert UNREVIEWED in waits(w)


def test_coverage_of_an_earlier_head_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = cut(tmp_path, monkeypatch)
    review_all(w)
    w.ctx.ledger.cover(
        Snapshot(REPO, 1, "b" * 40, BASE, "main"), {"files": {}, "version": coverage.VERSION}
    )
    assert UNREVIEWED in waits(w)


@pytest.mark.parametrize(
    "change",
    [
        {"pushed": NEW, "seen": NEW},
        {"post": ({"body": "x"},)},
        {"commits": 7},
        {"deep": False},
        {"verdicts": ({"verdict": "inconclusive"},)},
    ],
    ids=["quiet", "findings", "coverage", "trivial", "inconclusive"],
)
def test_any_open_doubt_holds_the_ack(world: Bench, change: dict[str, Any]) -> None:
    snap, run, pr = review(world, **change)
    assert blockers(world, run, snap, pr)


@pytest.mark.parametrize(
    "found",
    [
        guard.Guard(entry_points=("build.rs",)),
        guard.Guard(hidden=(guard.Hit("api.js", 3, "gap", "eval(atob(p))"),)),
        guard.Guard(identity=("commit 1234567 by carol is not signed",)),
        guard.Guard(sources=("Cargo.lock",)),
    ],
    ids=["entry", "hidden", "identity", "source"],
)
def test_what_the_guard_found_holds_no_ack(world: Bench, found: guard.Guard) -> None:
    snap, run, pr = review(world)
    guard.record(run.root, found)
    assert blockers(world, run, snap, pr) == []


@pytest.mark.parametrize("contained", [False, True])
def test_an_ack_says_when_none_of_the_code_was_run(world: Bench, contained: bool) -> None:
    _, run, pr = review(world)
    guard.record(run.root, guard.Guard(entry_points=("build.rs",), contained=contained))
    world.github.head = HEAD
    acks.run(world.pipeline, [pr])
    [(_, sent)] = world.github.sent
    assert (guard.UNRUN in sent["body"]) is not contained
    assert "virtual machine" not in sent["body"]


def test_a_clean_quiet_draft_head_gets_its_ack(world: Bench) -> None:
    snap, run, pr = review(world, extra={"draft": True})
    assert pr["draft"] is True
    assert blockers(world, run, snap, pr) == []


def test_an_author_who_asked_for_no_posts_gets_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1"])
    world = checking.bench(
        tmp_path, monkeypatch, {"github": {"owner": "acme", "no_post_authors": ["carol"]}}, Agent()
    )
    snap, run, pr = review(world)
    assert blockers(world, run, snap, pr) == ["author asked for no posts"]


def test_no_run_or_another_recipe_means_this_head_is_not_reviewed_yet(world: Bench) -> None:
    snap, run, pr = review(world)
    assert blockers(world, None, snap, pr) == [acks.UNCLEAN]
    world.ctx.ledger.finish(snap, "stale", run.root, ledger.Status.CLEAN, mode=Mode.LIVE)
    assert blockers(world, run, snap, pr) == [acks.UNCLEAN]


@pytest.mark.parametrize(
    ("status", "reason"),
    [(ledger.Status.PUBLISHED, acks.POSTED), (ledger.Status.COVERED, acks.COVERED)],
)
def test_a_head_whose_review_found_something_waits_on_its_author_for_a_push(
    world: Bench, status: ledger.Status, reason: str
) -> None:
    snap, run, pr = review(world)
    world.ctx.ledger.finish(snap, run.recipe, run.root, status, mode=Mode.LIVE)
    assert blockers(world, run, snap, pr) == [reason]
    assert acks.party(reason) is acks.Party.AUTHOR


def test_a_clean_review_stands_when_only_the_base_moved(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, [HEAD])
    snap, run, pr = review(world)
    moved = dataclasses.replace(snap, base="b" * 40)
    assert blockers(world, run, moved, pr) == []


def test_a_confirmed_defect_left_unworded_holds_the_ack(world: Bench) -> None:
    snap, run, pr = review(world)
    suppressed = {
        "id": "x",
        "finding": "needs Ord",
        "reason": "comment not supported as written: empty sets need no Ord",
        "wording": "empty sets need no Ord",
    }
    disk.write(run.root / "final.json", {"post": [], "suppressed": [suppressed]})
    assert blockers(world, run, snap, pr) == ["a confirmed defect could not be worded"]
    suppressed.pop("wording")
    disk.write(run.root / "final.json", {"post": [], "suppressed": [suppressed]})
    assert blockers(world, run, snap, pr) == []


def test_a_published_description_check_holds_the_ack_until_the_description_is_checked(
    world: Bench,
) -> None:
    snap, run, pr = review(world)
    pr = dict(pr, body="Stores batches as sets.")
    world.rebuild({**SETTINGS, "description": {"run": "live", "repos": [REPO]}})
    assert blockers(world, run, snap, pr) == ["description not checked yet"]
    entry = {
        "head": snap.head,
        "description": text.digest(claims.flat(pr["body"])),
        "at": OLD,
        "issues": [
            {
                "kind": "missing",
                "quote": "",
                "problem": "The head adds `Batch::id`.",
                "evidence": "a.rs:1",
            }
        ],
    }
    disk.write(world.ctx.store.root / "descriptions.json", {snap.key: entry})
    # What it gets wrong is an open point of the note, asked once nothing else holds the ACK.
    assert blockers(world, run, snap, pr) == []


def test_a_published_decisions_check_holds_the_ack_until_the_decisions_are_checked(
    world: Bench,
) -> None:
    snap, run, pr = review(world)
    world.rebuild({**SETTINGS, "decisions": {"run": "live", "repos": [REPO]}})
    assert blockers(world, run, snap, pr) == ["decisions not checked yet"]
    checked = {"head": snap.head, "base": snap.base, "at": OLD, "issues": []}
    disk.write(world.ctx.store.root / "decisions.json", {snap.key: checked})
    assert blockers(world, run, snap, pr) == []
    assert decisions.blocker(world.pipeline, snap, pr) is None


def test_a_published_commit_message_check_holds_the_ack_until_every_commit_is_checked(
    world: Bench,
) -> None:
    snap, run, pr = review(world)
    world.rebuild({**SETTINGS, "commit_messages": {"run": "live", "repos": [REPO]}})
    unchecked = ["commit messages not checked yet"]
    assert blockers(world, run, snap, pr) == unchecked
    shas = [c["sha"] for c in disk.read(run.root / "commits.json")]
    messages = world.ctx.store.root / "commit-messages.json"
    disk.write(messages, {f"{REPO}@{shas[0]}": {"pr": 5, "issues": []}})
    assert blockers(world, run, snap, pr) == unchecked
    disk.write(messages, {f"{REPO}@{s}": {"pr": 5, "issues": []} for s in shas})
    assert blockers(world, run, snap, pr) == []
    world.rebuild({**SETTINGS, "commit_messages": {"run": "dry", "repos": [REPO]}})
    disk.write(messages, {})
    assert blockers(world, run, snap, pr) == []
    assert commit_messages.blocker(world.pipeline, snap, run) is None


def test_an_ack_names_what_the_description_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1"])
    forge = Forge()
    world = checking.bench(tmp_path, monkeypatch, SETTINGS, Agent(), github=forge)
    snap, run, pr = review(world)
    pr = dict(pr, body="Stores batches as sets.")
    issue = {
        "kind": "missing",
        "quote": "",
        "problem": "The head adds `Batch::id`.",
        "evidence": "a.rs:1",
    }
    disk.write(
        world.ctx.store.root / "descriptions.json",
        {
            snap.key: {
                "head": snap.head,
                "description": text.digest(claims.flat(pr["body"])),
                "at": OLD,
                "issues": [issue],
            }
        },
    )
    settings = {**SETTINGS, "description": {"run": "live", "repos": [REPO]}}
    pipeline = world.rebuild(settings)
    [point] = description.points(pipeline, snap, pr)
    (run.root / "head").mkdir(exist_ok=True)
    world.rebuild(settings, Agent({point["id"]: {"verdict": "open"}}))
    forge.head = snap.head
    acks.run(world.pipeline, [pr])
    [(_, data)] = forge.sent
    assert data["body"].startswith("ACK " + snap.head)
    assert (
        "The description is out of date:\n\n"
        "- Not mentioned: The head adds `Batch::id`. (`a.rs:1`)\n\n"
    ) in data["body"]


def test_a_requested_review_still_waits_for_a_quiet_head(world: Bench) -> None:
    snap, run, pr = review(world, pushed=NEW, seen=NEW)
    asked = dict(pr, requested_reviewers=[{"login": "reviewer-bot"}])
    assert blockers(world, run, snap, asked) == ["head not quiet yet"]


def requested_at(world: Bench, at: dt.datetime, who: str = "reviewer-bot") -> None:
    asked = {"event": "review_requested", "created_at": at.isoformat()}
    timeline = [{"event": "commented"}, asked | {"requested_reviewer": {"login": who}}]
    pages = world.github.pages
    world.github.pages = lambda path, field=None: (  # type: ignore[method-assign]
        timeline if path.endswith("/timeline") else pages(path, field)
    )


def test_a_request_made_after_the_review_asks_for_another(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap, run, pr = review(world, extra={"requested_reviewers": [{"login": "reviewer-bot"}]})
    reviewed = clock.parse(world.ctx.ledger.entry(snap.key)["reviewed_at"])
    later, earlier = reviewed + dt.timedelta(minutes=5), reviewed - dt.timedelta(minutes=5)
    requested_at(world, later)
    assert acks.asked_again(world.ctx, snap, pr)
    assert not acks.asked_again(world.ctx, snap, dict(pr, requested_reviewers=[]))
    requested_at(world, later, "someone")
    assert not acks.asked_again(world.ctx, snap, pr)
    requested_at(world, earlier)
    assert not acks.asked_again(world.ctx, snap, pr)
    # The review the request brought is newer than it, so it asks for no other.
    requested_at(world, later)
    after = (later + dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    monkeypatch.setattr(clock, "now", lambda: after)
    world.ctx.ledger.finish(snap, run.recipe, run.root, ledger.Status.CLEAN, mode=Mode.LIVE)
    assert not acks.asked_again(world.ctx, snap, pr)


def test_a_clean_review_asked_for_answers_the_request_once(world: Bench) -> None:
    asked = {"requested_reviewers": [{"login": "reviewer-bot"}]}
    snap, _, pr = review(world, extra=asked)
    forge = world.github
    forge.get = lambda path: pr | {"login": forge.user}  # type: ignore[method-assign]
    sent = forge.post

    def post(path: str, data: Any) -> Any:
        forge.reviews.append({"user": {"login": forge.user}, "body": data["body"]})
        return sent(path, data)

    forge.post = post  # type: ignore[method-assign]
    requested_at(world, dt.datetime.now(dt.UTC) - dt.timedelta(days=3))
    world.rebuild(SETTINGS, mode=Mode.DRY)
    assert acks.answer(world.pipeline, [pr]) == []
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    [(key, entry)] = acks.answer(world.pipeline, [pr])
    assert (key, entry["head"]) == (snap.key, snap.head)
    [(path, data)] = forge.sent
    assert (path, data["event"], data["commit_id"]) == (
        f"/repos/{REPO}/pulls/5/reviews",
        "COMMENT",
        HEAD,
    )
    assert data["body"].startswith("Reviewed `aaaaaaa`: nothing blocking.")
    assert acks.answer(world.pipeline, [pr]) == []
    # A request made after the review waits for the review it asks for.
    forge.reviews.clear()
    requested_at(world, dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5))
    assert acks.answer(world.pipeline, [pr]) == []
    assert len(forge.sent) == 1


def answered(world: Bench, pr: dict) -> str:
    """The body of the review that answers the bot's standing request on `pr`."""
    forge = world.github
    forge.get = lambda path: pr | {"login": forge.user}  # type: ignore[method-assign]
    requested_at(world, dt.datetime.now(dt.UTC) - dt.timedelta(days=3))
    [_] = acks.answer(world.pipeline, [pr])
    [(_, data)] = forge.sent
    assert data["event"] == "COMMENT"
    return data["body"]


ASKED = {"requested_reviewers": [{"login": "reviewer-bot"}]}


def test_an_answer_held_on_the_bots_side_says_only_that_the_review_is_not_complete(
    world: Bench,
) -> None:
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    _, run, pr = review(world, extra=ASKED)
    found = guard.Guard(entry_points=("build.rs",), identity=("commit 1234567 is not signed",))
    guard.record(run.root, found)
    disk.write(run.root / "verify.json", {"verdicts": [{"verdict": "inconclusive"}]})
    body = answered(world, pr)
    assert "nothing blocking" not in body
    assert body.startswith(f"Reviewed `aaaaaaa`: not cleared: {acks.INCOMPLETE}.\n")


def test_an_answer_says_nothing_of_what_the_guard_found(world: Bench) -> None:
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    _, run, pr = review(world, extra=ASKED)
    hit = guard.Hit("api.js", 3, "gap", "eval(atob(p))")
    guard.record(run.root, guard.Guard(entry_points=("build.rs",), hidden=(hit,)))
    assert answered(world, pr).startswith("Reviewed `aaaaaaa`: nothing blocking.\n")


def test_an_answer_to_a_cut_head_says_not_every_commit_was_reviewed(world: Bench) -> None:
    world.rebuild({**SETTINGS, "review": {"max_commits_per_pr": 1}}, mode=Mode.LIVE)
    _, _, pr = review(world, extra=ASKED)
    assert answered(world, pr).startswith(f"Reviewed `aaaaaaa`: not cleared: {acks.UNREVIEWED}.\n")


def test_an_answer_to_a_trivial_head_never_says_nothing_blocking(world: Bench) -> None:
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    snap, run, pr = review(world, extra=ASKED, deep=False)
    assert acks.TRIVIAL in blockers(world, run, snap, pr)
    assert answered(world, pr).startswith(f"Reviewed `aaaaaaa`: not cleared: {acks.TRIVIAL}.\n")


def test_an_answer_to_a_review_from_an_earlier_recipe_never_says_nothing_blocking(
    world: Bench,
) -> None:
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    snap, _, pr = review(world, extra=ASKED)
    with world.ctx.store.document("state").mutate({}) as data:
        data["reviewed"][snap.key]["adopted"] = {"from": ["0" * 64], "keeps_acks": False}
    assert answered(world, pr).startswith(f"Reviewed `aaaaaaa`: not cleared: {acks.INCOMPLETE}.\n")


def test_a_pull_request_the_bot_opened_gets_no_answer(world: Bench) -> None:
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    own = ASKED | {"user": {"login": "reviewer-bot"}}
    _, _, pr = review(world, extra=own)
    forge = world.github
    forge.get = lambda path: pr | {"login": forge.user}  # type: ignore[method-assign]
    requested_at(world, dt.datetime.now(dt.UTC) - dt.timedelta(days=3))
    assert acks.answer(world.pipeline, [pr]) == []
    assert forge.sent == []


def test_an_answer_waits_for_the_follow_up_or_says_it_did_not_run(world: Bench) -> None:
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    _, _, pr = review(world, extra=ASKED)
    (world.ctx.store.root / "followups.json").unlink()
    forge = world.github
    forge.get = lambda path: pr | {"login": forge.user}  # type: ignore[method-assign]
    requested_at(world, dt.datetime.now(dt.UTC) - dt.timedelta(days=3))
    assert acks.answer(world.pipeline, [pr]) == []
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    assert answered(world, pr).startswith("Reviewed `aaaaaaa`: nothing to add.\n")


def test_an_answer_waits_for_a_check_that_reads_a_thread_opened_after_it(world: Bench) -> None:
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    snap, _, pr = review(world, extra=ASKED)
    forge = world.github
    dave = {"login": "dave", "type": "User"}
    forge.inline = [{"id": 12, "user": dave, "body": "this leaks the handle", "path": "src/a.rs"}]
    forge.get = lambda path: pr | {"login": forge.user}  # type: ignore[method-assign]
    requested_at(world, dt.datetime.now(dt.UTC) - dt.timedelta(days=3))
    assert acks.answer(world.pipeline, [pr]) == []
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    assert answered(world, pr).startswith("Reviewed `aaaaaaa`: nothing to add.\n")
    # Once a check read it, the answer weighs what that check made of it.
    forge.sent.clear()
    with world.ctx.store.document("followups").mutate({}) as record:
        record[snap.key]["checked"] |= {"open": ["thread-12"], "read": ["thread-12"]}
    assert answered(world, pr).startswith("Reviewed `aaaaaaa`: not cleared: 1 review point open.\n")


def test_an_answer_names_the_review_points_left_open(world: Bench) -> None:
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    snap, _, pr = review(world, extra=ASKED)
    with world.ctx.store.document("followups").mutate({}) as record:
        record[snap.key]["checked"]["open"] = ["thread-9", "review-3"]
    assert answered(world, pr).startswith(
        "Reviewed `aaaaaaa`: not cleared: 2 review points open.\n"
    )


def test_resolving_the_bots_thread_and_asking_again_gets_no_nothing_blocking(
    world: Bench,
) -> None:
    # The author resolved the bot's thread and asked for a review; the new run dropped the same
    # finding as said before.
    world.rebuild({"ack": {"run": "off"}}, mode=Mode.LIVE)
    snap, run, pr = review(world, extra=ASKED)
    bot = {"login": "reviewer-bot", "type": "Bot"}
    forge = world.github
    forge.inline = [{"id": 9, "user": bot, "body": "the batch overflows", "path": "src/a.rs"}]
    forge.resolved, forge.resolvers = {9}, {9: "carol"}
    with world.ctx.store.document("followups").mutate({}) as record:
        record[snap.key]["checked"]["read"] = ["thread-9"]
    disk.write(run.root / "repeats.json", {"checked": ["f1"], "dropped": [{"repeats": 9}]})
    body = answered(world, pr)
    assert "nothing blocking" not in body
    assert body.startswith(f"Reviewed `aaaaaaa`: not cleared: {acks.REPEATED}.\n")


def test_a_covered_review_answers_only_when_what_it_held_back_was_said(world: Bench) -> None:
    snap, run, _ = review(world)
    world.ctx.ledger.finish(snap, run.recipe, run.root, ledger.Status.COVERED, mode=Mode.LIVE)
    publication = run.root / "publication.json"
    said = {"id": "a", "reason": publish.ALREADY_SAID}
    for reason in (
        "weekly question allowance spent",
        "question names nobody to ask",
        "reproduces private corpus text",
        publish.UNSENDABLE + "a credential",
    ):
        disk.write(publication, {"suppressed": [said, {"id": "b", "reason": reason}]})
        assert acks.withheld(world.ctx.ledger.entry(snap.key))
    disk.write(publication, {"suppressed": [said]})
    assert not acks.withheld(world.ctx.ledger.entry(snap.key))


def test_an_ack_names_a_request_for_changes_that_still_stands(world: Bench) -> None:
    config = world.ctx.config
    commits = [{"sha": "a" * 40}]
    plain = acks.body("a" * 40, commits, None, config=config)
    assert "request for changes" not in plain
    one = acks.body("a" * 40, commits, None, config=config, requested=["bob"])
    assert "The request for changes of bob still stands.\n\n" in one
    two = acks.body("a" * 40, commits, None, config=config, requested=["bob", "eve"])
    assert "The request for changes of bob, eve still stand.\n\n" in two
    counted = acks.body("a" * 40, commits, None, config=config, unreachable=2, blobs=1)
    assert "2 findings are real but shown unreachable in this head, and were not posted." in counted
    assert "One encoded blob this head changes decodes to bytes" in counted
    assert "read as data" not in plain and "unreachable" not in plain
    open_one = acks.body("a" * 40, commits, None, config=config, undecided=1)
    assert "One finding the review dropped was judged again, twice" in open_one
    assert "It holds nothing here.\n\n" in open_one and "judged again" not in plain
    snap, _run, _pr = review(world)
    request = {"id": 7, "user": {"login": "bob"}, "state": "CHANGES_REQUESTED"}
    world.github.reviews = [request | {"submitted_at": NEW, "body": "which backends?"}]
    assert acks.standing(world.ctx, snap) == ["bob"]


def test_a_request_for_changes_blocks_by_itself_only_when_it_says_nothing(world: Bench) -> None:
    snap, run, pr = review(world)
    forge = world.github
    request = {
        "id": 7,
        "user": {"login": "bob"},
        "state": "CHANGES_REQUESTED",
        "submitted_at": NEW,
    }
    unsaid = ["a reviewer requested changes without saying which"]
    forge.reviews = [request]
    assert blockers(world, run, snap, pr) == unsaid
    # With words to read, in the review or in its threads, it is an open point like any other.
    forge.reviews = [request | {"body": "which backends are tested?"}]
    assert blockers(world, run, snap, pr) == []
    forge.reviews = [request]
    forge.inline = [{"id": 1, "pull_request_review_id": 7}]
    assert blockers(world, run, snap, pr) == []
    forge.inline = []
    forge.reviews = [request, request | {"id": 8, "state": "APPROVED", "submitted_at": NEW + "1"}]
    assert blockers(world, run, snap, pr) == []


def test_a_head_first_seen_recently_is_not_quiet(world: Bench) -> None:
    snap, run, pr = review(world, seen=NEW)
    assert blockers(world, run, snap, pr) == ["head not quiet yet"]


def post(
    world: Bench,
    monkeypatch: pytest.MonkeyPatch,
    head: str,
    ids: list[str],
    *,
    mode: Mode = Mode.LIVE,
    live: str | None = None,
    **settings: Any,
) -> list[tuple[str, dict[str, Any]]]:
    patches(monkeypatch, ids)
    world.rebuild({**SETTINGS, **settings}, mode=mode)
    _, _, pr = review(world, head=head)
    world.github.head = live or head
    return acks.run(world.pipeline, [pr])


def test_a_push_after_the_queue_was_read_waits_for_the_next_tick(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert post(world, monkeypatch, HEAD, ["p1"], live="e" * 40) == []
    assert world.github.sent == []


def test_a_base_the_cache_lacks_is_fetched_before_the_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stacked pull request's base is the head of the one below it, which a force push there
    # leaves out of the cache; the ACK must not be skipped for it.
    fetched: list[str] = []

    class Git:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def git(self, *args: str) -> str:
            return ""

        def fetch(self, number: int | None = None, refs: tuple[str, ...] = ()) -> None:
            fetched.extend(refs)

        def merge_base(self, base: str, head: str) -> str:
            if base not in fetched:
                raise errors.Error(f"fatal: Not a valid commit name {base}")
            return "m"

        def patch_ids(self, base: str, head: str) -> dict[str, str]:
            return {"p1": "p1"}

    world.rebuild(SETTINGS, mode=Mode.LIVE)
    _, _, pr = review(world)
    monkeypatch.setattr(repository, "Repository", Git)
    world.github.head = HEAD
    assert len(acks.run(world.pipeline, [pr])) == 1
    assert BASE in fetched


def retargeted(world: Bench, monkeypatch: pytest.MonkeyPatch, held: list[str]) -> list:
    """The ACK check of a reviewed head whose pull request was aimed at another branch, and now
    holds the commits `held`."""
    patches(monkeypatch, held)
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    _, _, pr = review(world)
    world.github.head = HEAD
    pr["base"] = {"sha": "e" * 40, "ref": "release", "repo": {"full_name": REPO}}
    return acks.run(world.pipeline, [pr])


def test_a_moved_base_that_brought_unread_commits_gets_no_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert retargeted(world, monkeypatch, [HEAD, "f" * 40]) == []
    assert world.github.sent == []
    moved = Snapshot(REPO, 5, HEAD, "e" * 40, "release")
    assert not world.ctx.ledger.reviewed(moved, world.pipeline.recipe)


def test_a_moved_base_with_the_same_commits_keeps_the_review(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(retargeted(world, monkeypatch, [HEAD])) == 1
    assert len(world.github.sent) == 1


def test_one_ack_per_head_and_a_rebase_edits_it(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github
    post(world, monkeypatch, HEAD, ["p1", "p2"])
    assert forge.sent[0][1]["body"].startswith(
        "ACK " + "a" * 40 + ": nothing blocking (0 set aside)\n\n"
        f"<sub><code>oakagent · automated · {0:07x}..aaaaaaa · 2 commits</code></sub>\n"
        "<!-- oakagent:ack "
    )
    assert post(world, monkeypatch, HEAD, ["p1", "p2"]) == []
    post(world, monkeypatch, "c" * 40, ["p1", "p2"])
    assert (len(forge.sent), forge.edited[0][1]) == (1, "PATCH")
    assert "rebase of aaaaaaa · same 2 commits" in forge.edited[0][2]["body"]
    post(world, monkeypatch, "d" * 40, ["p1", "p3"])
    assert len(forge.sent) == 2
    assert len(world.document("acks")["acme/widget#5"]["history"]) == 2


def test_the_ack_counts_the_candidates_the_review_set_aside(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1"])
    world.rebuild(SETTINGS)
    _, run, pr = review(world)
    disk.write(run.root / "candidates.json", {"post": [{"id": "x"}, {"id": "y"}]})
    world.github.head = HEAD
    acks.run(world.pipeline, [pr])
    assert world.github.sent[0][1]["body"].startswith(
        "ACK " + "a" * 40 + ": nothing blocking (2 set aside)"
    )


def test_an_ack_github_took_though_its_answer_was_lost_is_never_posted_again(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        forge.comments.append({"id": 9, "user": {"login": forge.user}, "body": data["body"]})
        raise github.APIError("HTTP 502", status=502, delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(forge, "post", lost)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    _, _, pr = review(world)
    [(_, entry)] = acks.run(world.pipeline, [pr])
    assert (len(forge.sent), entry["posted"], entry["comment_id"]) == (1, True, 9)
    assert "sending" not in entry
    assert acks.run(world.pipeline, [pr]) == []


def test_an_ack_left_sending_at_an_older_head_is_recorded_only_if_it_landed(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        raise github.APIError("timed out", delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(once, "UNSEEN_AGE", 0)
    monkeypatch.setattr(once, "MISSES_APART", 0)
    monkeypatch.setattr(forge, "post", lost)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    monkeypatch.delattr(forge, "post")
    # One look that misses the older ACK does not settle it, since GitHub may list it later.
    assert post(world, monkeypatch, "c" * 40, ["p2"]) == []
    [(_, entry)] = post(world, monkeypatch, "c" * 40, ["p2"])
    assert len(forge.sent) == 2 and "ACK ccccccc" in forge.sent[1][1]["body"]
    assert entry["history"] == []


def test_an_ack_left_sending_is_only_looked_for_once_the_head_moved(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        raise github.APIError("timed out", delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(forge, "post", lost)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    monkeypatch.delattr(forge, "post")
    _, _, pr = review(world)
    forge.head = "e" * 40
    assert acks.run(world.pipeline, [pr]) == []
    assert len(forge.sent) == 1


def test_an_ack_left_sending_stays_in_once_the_head_is_blocked(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        raise github.APIError("timed out", delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(forge, "post", lost)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    monkeypatch.delattr(forge, "post")
    snapshot, _, pr = review(world)
    # The review of the head was set aside before the next tick.
    assert world.ctx.ledger.again(snapshot, {})
    assert acks.run(world.pipeline, [pr]) == []
    assert len(forge.sent) == 1


def test_an_ack_left_sending_whose_blockers_cannot_be_read_stays_in(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        raise github.APIError("timed out", delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(forge, "post", lost)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    monkeypatch.delattr(forge, "post")
    _, _, pr = review(world)

    def unread(*args: Any) -> list[str]:
        raise errors.Error("the base is not fetched")

    monkeypatch.setattr(acks, "blockers", unread)
    assert acks.run(world.pipeline, [pr]) == []
    assert len(forge.sent) == 1


def test_a_rebase_of_a_deleted_ack_posts_a_new_one(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github
    post(world, monkeypatch, HEAD, ["p1", "p2"])

    def deleted(path: str, method: str = "GET", data: Any = None) -> Any:
        raise github.APIError("not found", status=404)

    monkeypatch.setattr(forge, "request", deleted)
    [(_, entry)] = post(world, monkeypatch, "c" * 40, ["p1", "p2"])
    assert len(forge.sent) == 2 and "rebase of aaaaaaa" in forge.sent[1][1]["body"]
    assert entry["edited"] is False


def test_an_ack_names_the_threads_that_wait_for_their_reviewers(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = "- [`src/a.rs:3`](u) alice: fixed at the head, marked 👀 by the author"

    def settled(pipeline: Any, run: Run, snapshot: Snapshot, pr: Any, **_: Any) -> list[str]:
        with world.ctx.store.document("followups").mutate({}) as record:
            record[snapshot.key] = {"awaiting": {"head": snapshot.head, "lines": [waiting]}}
        return []

    monkeypatch.setattr(acks.followup, "check", settled)
    post(world, monkeypatch, HEAD, ["p1"])
    body = world.github.sent[0][1]["body"]
    assert body.startswith(
        "ACK " + "a" * 40 + ": nothing blocking (0 set aside)\n\n"
        "One thread settled at this head waits for its reviewer to resolve:\n\n"
        + waiting
        + "\n\n<sub>"
    )


def test_threads_named_at_an_earlier_head_stay_out_of_the_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stale(pipeline: Any, run: Run, snapshot: Snapshot, pr: Any, **_: Any) -> list[str]:
        with world.ctx.store.document("followups").mutate({}) as record:
            record[snapshot.key] = {"awaiting": {"head": "0" * 40, "lines": ["- old"]}}
        return []

    monkeypatch.setattr(acks.followup, "check", stale)
    post(world, monkeypatch, HEAD, ["p1"])
    assert "- old" not in world.github.sent[0][1]["body"]


def test_an_ack_is_never_a_tested_ack(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    post(world, monkeypatch, HEAD, ["p1"])
    assert world.document("acks")["acme/widget#5"]["kind"] == "ACK"
    assert world.github.sent[0][1]["body"].startswith(
        "ACK " + "a" * 40 + ": nothing blocking (0 set aside)\n"
    )
    assert "tests" not in world.github.sent[0][1]["body"]


def test_once_the_note_of_open_points_is_settled_the_ack_is_a_new_comment(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = {"posted": True, "comment_id": 77, "head": "0" * 40, "at": "2026-10-01T00:00:00Z"}
    disk.write(
        world.ctx.store.root / "followups.json",
        {"acme/widget#5": {"verdicts": {}, "note": note}},
    )
    post(world, monkeypatch, HEAD, ["p1"])
    # Posted, not edited into the note: the author is notified, and the note stays as the record.
    assert (len(world.github.sent), world.github.edited) == (1, [])
    assert "ACK aaaaaaa" in world.github.sent[0][1]["body"]
    record = world.document("followups")["acme/widget#5"]
    assert (record.get("note"), record["settled_note"]["comment_id"]) == (None, 77)


def test_an_ack_recorded_in_dry_mode_is_not_posted_once_posting_starts(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    [(_, recorded)] = post(world, monkeypatch, HEAD, ["p1"], mode=Mode.DRY)
    assert recorded["posted"] is False
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    assert world.github.sent == []
    [(_, entry)] = post(world, monkeypatch, "c" * 40, ["p1", "p2"])
    assert entry["posted"] is True
    assert len(world.github.sent) == 1


def test_acks_of_the_last_day_cap_the_next(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    capped = {"run": "live", "per_day": 1}

    def posted(at: str) -> None:
        entry = {"head": "f" * 40, "posted": True, "comment_id": 1, "at": at}
        disk.write(world.ctx.store.root / "acks.json", {f"{REPO}#90": entry})

    posted(moment(hours=23))
    assert post(world, monkeypatch, HEAD, ["p1"], ack=capped) == []
    assert world.github.sent == []
    posted(moment(hours=25))
    [(_, entry)] = post(world, monkeypatch, HEAD, ["p1"], ack=capped)
    assert entry["posted"] is True


def test_a_record_carrying_the_removed_vote_fields_still_loads(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {"head": "f" * 40, "posted": True, "comment_id": 1, "at": OLD, "probation": True}
    votes = {"up": False, "down": True, "wrong": True, "judged": True, "read_at": NEW}
    disk.write(world.ctx.store.root / "acks.json", {f"{REPO}#5": old | votes | {"held": False}})
    [(_, entry)] = post(world, monkeypatch, HEAD, ["p1"])
    assert entry["posted"] is True and "probation" not in entry


def test_the_acks_of_a_forgotten_pull_request_go_once_a_day_old(world: Bench) -> None:
    held = world.ctx.store
    record = {
        f"{REPO}#{100 + i}": {"head": HEAD, "posted": True, "comment_id": i, "at": at}
        for i, at in enumerate([moment(days=3), moment(hours=25), moment(hours=23)])
    }
    record[f"{REPO}#101"]["history"] = [{"at": moment(days=200)}]
    disk.write(held.root / "acks.json", record)
    disk.write(
        held.root / f"{acks.SEEN}.json", {f"{REPO}#100@{HEAD}": NEW, f"{REPO}#7@{HEAD}": NEW}
    )
    disk.write(held.root / f"{acks.REQUESTS}.json", {f"{REPO}#100": HEAD, f"{REPO}#7": HEAD})
    acks.forget(held, {f"{REPO}#7"})
    assert sorted(acks.ledger(held)) == [f"{REPO}#102"]
    assert list(held.document(acks.SEEN).read({})) == [f"{REPO}#7@{HEAD}"]
    assert list(held.document(acks.REQUESTS).read({})) == [f"{REPO}#7"]


def test_a_dry_run_records_without_posting(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    [(_, entry)] = post(world, monkeypatch, HEAD, ["p1"], mode=Mode.DRY)
    assert (world.github.sent, entry["posted"]) == ([], False)


def test_a_dry_ack_in_a_live_run_is_only_recorded(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    [(_, entry)] = post(world, monkeypatch, HEAD, ["p1"], ack={"run": "dry"})
    assert (world.github.sent, entry["posted"]) == ([], False)
    assert post(world, monkeypatch, HEAD, ["p1"], ack={"run": "dry"}) == []
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    assert world.github.sent == []


def test_a_requested_review_is_acked_first_and_only_per_tick_acks_go_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1"])
    forge = Forge()
    world = checking.bench(
        tmp_path,
        monkeypatch,
        SETTINGS | {"ack": {"run": "live", "per_tick": 1}},
        Agent(),
        github=forge,
    )
    _, _, first = review(world, head="a" * 40, number=5)
    _, _, second = review(
        world, head="b" * 40, number=6, extra={"requested_reviewers": [{"login": "reviewer-bot"}]}
    )
    forge.head = "b" * 40
    done = acks.run(world.pipeline, [first, second])
    assert [key for key, _ in done] == ["acme/widget#6"]


def test_the_points_of_every_pull_request_in_the_queue_are_read_in_one_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1"])
    forge = Forge()
    settings = SETTINGS | {"ack": {"run": "live", "per_tick": 9, "per_day": 9}}
    world = checking.bench(tmp_path, monkeypatch, settings, Agent(), github=forge)
    queue = [review(world, number=n)[2] for n in range(5, 10)]
    read: list[int] = []

    def check(pipeline: Any, run: Run, snapshot: Snapshot, pr: dict, **kw: Any) -> list[str]:
        budget = kw["budget"]
        read.append(snapshot.number)
        # Each pull request spends an analysis, as one with a changed point does.
        assert budget.analyses > 0
        budget.analyses -= 1
        return []

    monkeypatch.setattr(followup, "check", check)
    forge.head = HEAD
    acks.run(world.pipeline, queue)
    assert read == [5, 6, 7, 8, 9]


def test_a_failure_on_one_pull_request_does_not_stop_the_next(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, first = review(world, head="a" * 40, number=6)
    _, _, second = review(world, head="b" * 40, number=5)
    original = world.github.get

    def get(path: str) -> Any:
        if "/pulls/6" in path:
            raise errors.Error("unreachable")
        return original(path)

    monkeypatch.setattr(world.github, "get", get)
    world.github.head = "b" * 40
    done = acks.run(world.pipeline, [first, second])
    assert [key for key, _ in done] == ["acme/widget#5"]


def test_a_failure_after_the_checks_does_not_stop_the_next_pull_request(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, first = review(world, head=HEAD, number=6)
    _, _, second = review(world, head=HEAD, number=5)
    world.github.head = HEAD
    original = acks.standing

    def standing(ctx: Any, snapshot: Snapshot) -> list[str]:
        if snapshot.number == 6:
            raise errors.Error("unreachable")
        return original(ctx, snapshot)

    monkeypatch.setattr(acks, "standing", standing)
    done = acks.run(world.pipeline, [first, second])
    assert [key for key, _ in done] == ["acme/widget#5"]


def test_the_tick_deadline_and_bad_settings_end_the_whole_run(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, pr = review(world)

    def expired(path: str) -> Any:
        raise errors.Expired("deadline")

    monkeypatch.setattr(world.github, "get", expired)
    with pytest.raises(errors.Expired):
        acks.run(world.pipeline, [pr])


def test_a_token_that_is_not_the_bots_posts_nothing(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.github.user = "someone-else"
    with pytest.raises(errors.Error):
        post(world, monkeypatch, HEAD, ["p1"])
    assert world.github.sent == []


def test_disabled_acks_do_nothing(world: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    assert post(world, monkeypatch, HEAD, ["p1"], ack={"run": "off"}) == []
    assert world.github.sent == []


def test_the_summary_counts_what_was_posted_and_edited(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    post(world, monkeypatch, HEAD, ["p1"])
    post(world, monkeypatch, "c" * 40, ["p1"])
    assert acks.summary(world.ctx.store) == {
        "posted": 1,
        "recorded_only": 0,
        "rebase_edits": 1,
    }


def test_no_ack_for_a_head_whose_run_vanished(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    patches(monkeypatch, ["p1", "p2"])
    world.rebuild(SETTINGS)
    _, run, pr = review(world)
    world.github.head = HEAD
    shutil.rmtree(run.root)
    assert acks.run(world.pipeline, [pr]) == []
    assert world.github.sent == []


def test_the_bots_own_pull_request_is_never_acked(world: Bench) -> None:
    _, _, pr = review(world)
    world.github.head = HEAD
    own = dict(pr, user={"login": "reviewer-bot"})
    assert acks.run(world.pipeline, [own]) == []
    assert world.github.sent == []
    assert world.document(acks.WAITS)["acme/widget#5"]["reasons"] == [acks.OWN]


def test_why_a_queued_head_has_no_ack_is_recorded_until_it_gets_one(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rebuild(SETTINGS, mode=Mode.LIVE)
    _, _, pr = review(world, seen=NEW)
    world.github.head = HEAD
    assert acks.run(world.pipeline, [pr]) == []
    wait = world.document(acks.WAITS)["acme/widget#5"]
    assert (wait["head"], wait["reasons"]) == (HEAD, ["head not quiet yet"])
    post(world, monkeypatch, HEAD, ["p1"])
    assert "acme/widget#5" not in world.document(acks.WAITS)


def test_a_push_since_the_queue_was_read_is_recorded_as_the_wait(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    post(world, monkeypatch, HEAD, ["p1"], live="e" * 40)
    assert world.document(acks.WAITS)["acme/widget#5"]["reasons"] == [acks.PUSHED]


def test_a_push_during_the_follow_up_check_sends_no_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pushed(*args: Any, **kwargs: Any) -> list:
        world.github.head = "e" * 40
        return []

    monkeypatch.setattr(acks.followup, "check", pushed)
    assert post(world, monkeypatch, HEAD, ["p1"]) == []
    assert world.github.sent == []
    assert world.document(acks.WAITS)["acme/widget#5"]["reasons"] == [acks.PUSHED]


@pytest.mark.parametrize(
    ("limits", "reason"),
    [({"per_tick": 1}, acks.TICK_LIMIT), ({"per_tick": 5, "per_day": 1}, acks.DAY_LIMIT)],
)
def test_a_head_the_limit_left_unread_says_so(
    world: Bench, monkeypatch: pytest.MonkeyPatch, limits: dict[str, int], reason: str
) -> None:
    world.rebuild(SETTINGS | {"ack": {"run": "live", **limits}}, mode=Mode.LIVE)
    _, _, first = review(world, head="a" * 40, number=5)
    _, _, second = review(world, head="a" * 40, number=6)
    with world.ctx.store.document(acks.WAITS).mutate({}) as waits:
        waits["acme/widget#6"] = {"head": "a" * 40, "at": NEW, "reasons": ["head not quiet yet"]}
    world.github.head = "a" * 40
    assert [key for key, _ in acks.run(world.pipeline, [first, second])] == ["acme/widget#5"]
    assert world.document(acks.WAITS)["acme/widget#6"]["reasons"] == [reason]


def test_a_wait_is_forgotten_once_its_pull_request_leaves_the_queue(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    post(world, monkeypatch, HEAD, ["p1"], live="e" * 40)
    acks.run(world.pipeline, [])
    assert world.document(acks.WAITS) == {}


def test_a_scoped_pass_keeps_the_waits_of_other_pull_requests(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    post(world, monkeypatch, HEAD, ["p1"], live="e" * 40)
    waits = world.document(acks.WAITS)
    assert waits
    world.pipeline.scoped = True
    acks.run(world.pipeline, [])
    assert world.document(acks.WAITS) == waits


def repeating(
    world: Bench,
    monkeypatch: pytest.MonkeyPatch,
    *,
    resolver: str | None = None,
    verdict: dict[str, Any] | None = None,
    seen: str = HEAD,
    pull: int | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """A review whose only finding repeated the bot's thread 9, whose reply 10 it quoted, on
    `pull` when that is another pull request, and the follow-up's verdict on that thread, read at
    `seen`."""
    patches(monkeypatch, ["p1"])
    world.rebuild(SETTINGS)
    monkeypatch.setattr(acks.followup, "check", lambda *a, **kw: [])
    forge = world.github
    bot = {"login": "reviewer-bot", "type": "Bot"}
    forge.inline = [
        {"id": 9, "user": bot, "body": "the batch overflows", "path": "src/a.rs", "line": 3},
        {"id": 10, "user": bot, "body": "still overflows", "in_reply_to_id": 9},
    ]
    if resolver:
        forge.resolved, forge.resolvers = {9}, {9: resolver}
    _, run, pr = review(world)
    drop = {"repeats": 10, "pull": pull}
    disk.write(run.root / "repeats.json", {"checked": ["f1"], "dropped": [drop]})
    if verdict:
        disk.write(
            world.ctx.store.root / "followups.json",
            {"acme/widget#5": {"verdicts": {"thread-9": verdict | {"seen": [seen, []]}}}},
        )
    forge.head = HEAD
    return acks.run(world.pipeline, [pr])


FIXED = {"verdict": "implemented", "evidence": "src/a.rs:3", "backed": True}
ANSWERED = {"verdict": "answered", "reply": 11, "by": "dave"}


@pytest.mark.parametrize(
    ("resolver", "verdict"),
    [
        (None, None),
        ("carol", None),
        ("dave", None),
        ("reviewer-bot", None),
        (None, FIXED | {"backed": False}),
        (None, FIXED),
        (None, ANSWERED | {"by": "carol"}),
    ],
)
def test_a_finding_dropped_as_said_before_holds_the_ack_until_answered_at_the_head(
    world: Bench, monkeypatch: pytest.MonkeyPatch, resolver: str | None, verdict: Any
) -> None:
    # Found again at the head, the defect is there: no resolve, and no fix read there, settles it.
    assert repeating(world, monkeypatch, resolver=resolver, verdict=verdict) == []
    assert world.document("ack-waits")["acme/widget#5"]["reasons"] == [acks.REPEATED]


@pytest.mark.parametrize("resolver", ["reviewer-bot", "dave"])
def test_a_reverted_fix_holds_the_ack_whoever_resolved_its_thread(
    world: Bench, monkeypatch: pytest.MonkeyPatch, resolver: str
) -> None:
    # Fixed at an earlier head and resolved there, then reverted: the head's review found it again.
    assert repeating(world, monkeypatch, resolver=resolver, verdict=FIXED, seen="b" * 40) == []
    assert world.document("ack-waits")["acme/widget#5"]["reasons"] == [acks.REPEATED]


def test_a_thread_resolved_with_a_workflow_token_holds_the_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repeating(world, monkeypatch, resolver="github-actions[bot]") == []
    assert world.document("ack-waits")["acme/widget#5"]["reasons"] == [acks.REPEATED]


def test_an_answer_read_at_an_earlier_head_settles_no_finding_said_again(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repeating(world, monkeypatch, verdict=ANSWERED, seen="b" * 40) == []


def test_a_comment_said_again_from_a_pull_request_below_holds_the_ack(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert repeating(world, monkeypatch, resolver="dave", verdict=ANSWERED, pull=4) == []


@pytest.mark.parametrize("resolver", [None, "carol", "reviewer-bot", "dave"])
def test_a_finding_said_before_that_someone_else_answered_at_the_head_holds_nothing(
    world: Bench, monkeypatch: pytest.MonkeyPatch, resolver: str | None
) -> None:
    assert len(repeating(world, monkeypatch, resolver=resolver, verdict=ANSWERED)) == 1
    assert "ACK aaaaaaa" in world.github.sent[0][1]["body"]


# The constants of these modules that name no reason an ACK waits for.
NOT_REASONS = {
    acks: {"DOCUMENT", "SEEN", "REQUESTS", "KIND", "WAITS", "RETRIES", "PARTIES", "INCOMPLETE"},
    guard: {
        "RECORD",
        "CHECKSUMS",
        "BLANK",
        "BOM",
        "DECODES",
        "FETCHES",
        "SHELLS",
        "UNRUN",
    },
    recheck: {"STAGE", "NAME", "RECORD", "AGAIN", "OPEN", "TRIES"},
    defer: {"STAGE", "NAME", "RECORD", "NOTED", "FOLLOWED", "BLOCKING", "NOTES_OFF", "WHOLE_FILE"},
    description: {"KINDS", "DOCUMENT"},
    decisions: {"DOCUMENT"},
    commit_messages: {"DOCUMENT", "GUIDES"},
}


def test_every_reason_an_ack_waits_for_has_a_party_and_none_is_a_maintainer() -> None:
    named = {
        value
        for module, others in NOT_REASONS.items()
        for name, value in vars(module).items()
        if name.isupper() and isinstance(value, str) and name not in others
    }
    assert named == set(acks.PARTIES)
    assert {p.value for p in acks.Party} == {"agent", "author", "time", "never", "operator"}
    assert acks.party(acks.opened(1)) is acks.party(acks.opened(2)) is acks.Party.AUTHOR
    assert acks.party(acks.OWN) is acks.Party.NEVER
    assert acks.party(guard.ENTRY_POLICY) is acks.Party.OPERATOR
    assert acks.party("a reason from a later version") is acks.Party.AGENT


SWEEP = SETTINGS | {"followup": {"resolve": "live", "sweep": 1}}


def swept(world: Bench, monkeypatch: pytest.MonkeyPatch, queue: list[dict]) -> list[str]:
    read: list[str] = []

    def check(pipeline: Any, run: Run, snapshot: Snapshot, pr: dict, **kw: Any) -> list[str]:
        assert kw["note"] is False
        read.append(snapshot.key)
        return []

    monkeypatch.setattr(followup, "check", check)
    acks.run(world.pipeline, queue)
    return read


def test_a_pull_request_closed_since_the_tick_read_the_queue_gets_no_ack(world: Bench) -> None:
    _, _, pr = review(world)
    world.github.head, world.github.state = HEAD, "closed"
    assert acks.run(world.pipeline, [pr]) == [] and not world.github.sent


def test_a_held_head_gets_its_threads_read_without_a_note(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rebuild(SWEEP, mode=Mode.LIVE)
    snap, _, pr = review(world, seen=NEW)
    world.ctx.ledger.published(snap, 70, "<!-- m -->", [{"id": "f1", "path": "src/a.rs"}])
    assert swept(world, monkeypatch, [pr]) == ["acme/widget#5"]
    world.rebuild(
        SWEEP | {"github": {"owner": "acme", "no_post_authors": ["carol"]}}, mode=Mode.LIVE
    )
    assert swept(world, monkeypatch, [pr]) == []


def test_the_sweep_reads_the_pull_request_read_longest_ago_and_only_with_bot_posts(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rebuild(SWEEP, mode=Mode.LIVE)
    queue = []
    for number, at in ((5, "2026-12-01T00:00:00+00:00"), (6, "2026-11-01T00:00:00+00:00"), (7, "")):
        snap, _, pr = review(world, seen=NEW, number=number)
        with world.ctx.store.document("followups").mutate({}) as record:
            record[snap.key]["checked"]["at"] = at
        if number != 7:
            world.ctx.ledger.published(snap, 70 + number, f"<!-- m{number} -->", [{"id": "f1"}])
        queue.append(pr)
    assert swept(world, monkeypatch, queue) == ["acme/widget#6"]


@pytest.mark.parametrize("settings", [{"sweep": 0}, {"resolve": "off"}])
def test_the_sweep_is_off_without_a_count_or_resolving(
    world: Bench, monkeypatch: pytest.MonkeyPatch, settings: dict
) -> None:
    world.rebuild(SETTINGS | {"followup": {"resolve": "live", "sweep": 1} | settings})
    snap, _, pr = review(world, seen=NEW)
    world.ctx.ledger.published(snap, 70, "<!-- m -->", [{"id": "f1"}])
    assert swept(world, monkeypatch, [pr]) == []


def test_the_sweep_leaves_a_head_the_review_has_not_reached(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rebuild(SWEEP, mode=Mode.LIVE)
    snap, _, pr = review(world, seen=NEW)
    world.ctx.ledger.published(snap, 70, "<!-- m -->", [{"id": "f1"}])
    pr["head"]["sha"] = "b" * 40
    assert swept(world, monkeypatch, [pr]) == []


def test_the_ack_says_how_the_review_threads_were_settled(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def settled(pipeline: Any, run: Run, snapshot: Snapshot, pr: Any, **_: Any) -> list[str]:
        with world.ctx.store.document("followups").mutate({}) as record:
            record[snapshot.key] = {
                "verdicts": {"thread-1": {"verdict": "implemented"}},
                "checked": {"head": snapshot.head, "open": [], "read": ["thread-1"]},
            }
        return []

    monkeypatch.setattr(acks.followup, "check", settled)
    post(world, monkeypatch, HEAD, ["p1"])
    assert world.github.sent[0][1]["body"].startswith(
        "ACK " + "a" * 40 + ": nothing blocking (0 set aside)\n\n"
        "Review threads: 1 fixed; none open.\n\n<sub>"
    )


def test_every_reason_on_the_agent_has_a_step_that_ends_it_or_one_second_review() -> None:
    mine = {reason for reason, who in acks.PARTIES.items() if who is acks.Party.AGENT}
    assert mine == (acks.STEPPED | acks.RETRY) & mine
    assert not acks.STEPPED & acks.RETRY
    # After the second review nothing of `RETRY` stays the agent's.
    spent = acks.parties(sorted(acks.RETRY), spent=True)
    assert set(spent.values()) == {"operator"}
    assert set(acks.parties(sorted(acks.RETRY)).values()) == {"agent"}


def test_a_head_held_for_a_reason_only_a_review_ends_is_reviewed_once_more(world: Bench) -> None:
    snap, run, pr = review(world)
    entry = world.ctx.ledger.entry(snap.key)
    with world.ctx.store.document("state").mutate(ledger.empty()) as data:
        data["reviewed"][snap.key]["adopted"] = {"from": ["c" * 64], "keeps_acks": False}
    assert blockers(world, run, snap, pr) == [acks.EARLIER]
    waits: dict[str, Any] = {}
    acks.waiting(waits, snap, [acks.EARLIER])
    with world.ctx.store.document(acks.WAITS).mutate({}) as kept:
        kept.update(waits)
    assert waits[snap.key]["party"] == {acks.EARLIER: "agent"}
    (done,) = retried.run(world.pipeline, [pr])
    assert done == (snap.key, {"head": snap.head, "reasons": [acks.EARLIER]})
    assert world.ctx.ledger.entry(snap.key)["status"] == "outdated"
    assert not ledger.done(world.ctx.ledger.entry(snap.key), snap.head, run.recipe)
    # The second review ends as the first: the head is not set aside again, and the reason
    # waits on the operator.
    world.ctx.ledger.finish(snap, run.recipe, run.root, ledger.Status.CLEAN, mode=Mode.LIVE)
    assert retried.run(world.pipeline, [pr]) == []
    assert acks.retried(world.ctx.store, snap)
    again: dict[str, Any] = {}
    acks.waiting(again, snap, [acks.EARLIER, acks.UNQUIET], spent=True)
    assert again[snap.key]["party"] == {acks.EARLIER: "operator", acks.UNQUIET: "time"}
    assert entry["status"] == "clean"


def test_a_wait_for_the_author_or_on_another_head_sets_no_review_aside(world: Bench) -> None:
    snap, _run, pr = review(world)
    for head, reasons in ((snap.head, [acks.POSTED, acks.UNQUIET]), ("d" * 40, [acks.EARLIER])):
        with world.ctx.store.document(acks.WAITS).mutate({}) as kept:
            kept[snap.key] = {"head": head, "reasons": reasons}
        assert retried.run(world.pipeline, [pr]) == []
    assert world.ctx.ledger.entry(snap.key)["status"] == "clean"
