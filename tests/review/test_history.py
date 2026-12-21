import subprocess
from pathlib import Path
from typing import Any, cast

import pytest

from oakagent import config, findings, ledger
from oakagent.basis import clock, disk, errors, identity, store, text
from oakagent.basis.repository import Repository
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.review import history, run
from oakagent.review.context import Context
from oakagent.snapshot import Snapshot

BOT = identity.Token("reviewer-bot", "synthetic-secret")
MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}


def git(where: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(where), "-c", "user.name=alice", "-c", "user.email=a@example.org", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


class Judge:
    """Stands in for the verifier: answers every pair with the verdict it is given."""

    def __init__(self, verdict: Any = "same") -> None:
        self.verdict = verdict
        self.pairs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kwargs: Any):
        self.pairs = disk.read(inputs / "pairs.json")
        self.calls.append((stage, prompt))
        decide = self.verdict if callable(self.verdict) else lambda p: self.verdict
        pairs = [{"id": p["id"], "verdict": decide(p), "reason": "lineage"} for p in self.pairs]
        return validate({"pairs": pairs}, inputs), inputs


class Forge:
    def __init__(self, default: str = "main", tips: dict[str, str] | None = None) -> None:
        self.default = default
        self.tips = tips or {}
        self.open: list[dict[str, Any]] = []
        self.fail = False

    def get(self, path: str) -> Any:
        if self.fail:
            raise errors.Error("unreachable")
        if path == "/repos/acme/widget":
            return {"default_branch": self.default}
        return {"sha": self.tips[path.rsplit("/", 1)[1]]}

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        assert path.endswith("/pulls?state=open")
        return self.open


def pull(number: int, base: str, ref: str, sha: str, fork: str | None = None) -> dict[str, Any]:
    return {
        "number": number,
        "base": {"ref": base, "repo": {"full_name": "acme/widget"}},
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": fork or "acme/widget"}},
    }


class World:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.work = root / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        self.commit("README", "start\n", "Start the project")
        self.start = git(self.work, "rev-parse", "HEAD")
        self.forge = Forge()
        self.judge = Judge()

    def commit(self, name: str, content: str, subject: str) -> str:
        (self.work / name).write_text(content)
        git(self.work, "add", name)
        git(self.work, "commit", "-qm", subject)
        return git(self.work, "rev-parse", "HEAD")

    def branch(self, name: str, at: str | None = None) -> None:
        git(self.work, "checkout", "-qb", name, at or "HEAD")

    def context(self) -> Context:
        store_ = store.Disk(self.root / "home" / "state")
        return Context(
            home=self.root / "home",
            config=config.parse(MINIMAL),
            store=store_,
            ledger=ledger.Ledger(store_),
            github=cast(Any, self.forge),
            identity=BOT,
            agent=cast(Agent, self.judge),
            deadline=clock.Deadline(60),
            references=None,
            mode=Mode.LIVE,
        )

    def repository(self, pulls: dict[int, str] | None = None) -> Repository:
        bare = self.root / "remote/acme/widget"
        bare.parent.mkdir(parents=True, exist_ok=True)
        if bare.exists():
            git(bare, "fetch", "-q", str(self.work), "+refs/heads/*:refs/heads/*")
        else:
            git(self.work, "clone", "-q", "--bare", str(self.work), str(bare))
        for number, sha in (pulls or {}).items():
            git(bare, "update-ref", f"refs/pull/{number}/head", sha)
        shas = git(self.work, "rev-list", "--all").split()
        repository = Repository(
            self.root / "home/cache/repos",
            "acme/widget",
            BOT,
            clock.Deadline(60),
            remote=f"file://{self.root / 'remote'}",
        )
        repository.fetch(refs=tuple(shas))
        return repository

    def started(self, snapshot: Snapshot) -> run.Run:
        return run.start(self.context(), snapshot, "recipe")

    def candidates(
        self, snapshot: Snapshot, tip: str, pulls: dict[int, str] | None = None
    ) -> tuple[list[dict[str, Any]], run.Run]:
        started = self.started(snapshot)
        repository = self.repository(pulls)
        pool = started.root / "evidence"
        found = history.candidates(self.context(), started, repository, snapshot, pool, tip)
        return found, started


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_labels_never_read_as_numbers() -> None:
    assert history.branch("feature-x") == "`feature-x`"
    assert history.branch("release-2") is None
    assert history.short("1234567890abcdef") == "1234567890a"
    assert history.short("abcdef0123456789") == "abcdef0"


def test_open_pull_requests_stacked_at_any_depth_are_found() -> None:
    prs = [
        pull(1, "main", "a", "x"),
        pull(2, "a", "b", "x"),
        pull(3, "b", "c", "x"),
        pull(4, "main", "d", "x"),
    ]
    assert history.above(prs, 1) == {2, 3}
    assert history.above(prs, 4) == set()


def test_a_fork_s_branch_named_like_the_base_stacks_nothing() -> None:
    prs = [pull(1, "main", "main", "x", fork="carol/widget"), pull(2, "main", "d", "x")]
    assert history.above(prs, 1) == set()


def test_an_identical_copy_is_found_without_asking_the_verifier(world: World) -> None:
    world.branch("old", world.start)
    stale = world.commit("p.rs", "payoff\n", "Add payoff curve")
    world.branch("trunk", world.start)
    world.commit("bump.rs", "bump\n", "Bump version")
    landed = world.commit("p.rs", "payoff\n", "Add payoff curve")
    world.branch("topic", stale)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    [found], started = world.candidates(snapshot, landed)
    assert world.judge.calls == []
    assert found["scope"] == "pr"
    assert found["id"] == text.digest(found["evidence"]["claim"])
    assert set(found) == {"id", "scope", "body", "category", "numeric_claims", "evidence"}
    assert found["evidence"]["kind"] == "history"
    assert history.short(landed) in found["body"]
    assert "an identical copy" in found["body"]
    pooled = started.root / found["evidence"]["artifact"]
    assert f"{stale} -> {landed}" in found["evidence"]["claim"]
    assert "BASE PATCH" in pooled.read_text()
    fresh = disk.read(started.root / "freshness.json")
    assert fresh["base_tip"] == landed
    assert fresh["pairs"] == [{"pr_sha": stale, "base_sha": landed, "method": "exact"}]


def test_a_newer_version_judged_the_same_is_a_likely_older_copy(world: World) -> None:
    world.branch("newer", world.start)
    landed = world.commit("b.rs", "newer\n", "Evaluate a payoff curve")
    world.branch("wallet", world.start)
    world.commit("a.rs", "new\n", "Evaluate a payoff curve")
    stale = world.commit("b.rs", "older\n", "Evaluate a payoff curve")
    snapshot = Snapshot("acme/widget", 1, stale, world.start, "main")
    [found], started = world.candidates(snapshot, landed)
    assert [c[0] for c in world.judge.calls] == ["review-fuzzy"]
    assert world.judge.pairs[0]["pr_sha"] == stale
    assert "pr_patch" in world.judge.pairs[0]
    assert history.short(landed) in found["body"]
    assert "likely an older version" in found["body"]
    assert (started.root / "stages/supersession/input/pairs.json").exists()
    fresh = disk.read(started.root / "freshness.json")
    assert fresh["pairs"][0]["method"] == "heuristic"
    assert fresh["missing"] == [landed]


def test_a_pair_judged_different_is_no_notice(world: World) -> None:
    world.judge = Judge("different")
    world.branch("newer", world.start)
    landed = world.commit("b.rs", "newer\n", "Evaluate a payoff curve")
    world.branch("wallet", world.start)
    stale = world.commit("b.rs", "older\n", "Evaluate a payoff curve")
    snapshot = Snapshot("acme/widget", 1, stale, world.start, "main")
    found, started = world.candidates(snapshot, landed)
    assert found == []
    assert disk.read(started.root / "freshness.json")["pairs"] == []
    assert not history.failed(started.root)


def test_an_invalid_verdict_leaves_the_pair_unjudged_and_records_the_failure(world: World) -> None:
    world.judge = Judge("maybe")
    world.branch("newer", world.start)
    landed = world.commit("b.rs", "newer\n", "Evaluate a payoff curve")
    world.branch("wallet", world.start)
    stale = world.commit("b.rs", "older\n", "Evaluate a payoff curve")
    snapshot = Snapshot("acme/widget", 1, stale, world.start, "main")
    found, started = world.candidates(snapshot, landed)
    assert found == []
    fresh = disk.read(started.root / "freshness.json")
    assert fresh["pairs"] == [] and "invalid supersession pair" in fresh["failed"]["supersession"]
    assert history.failed(started.root)


def test_a_failed_look_for_other_work_is_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(path: str) -> Any:
        raise errors.ProviderError("GitHub is down")

    monkeypatch.setattr(world.forge, "get", refused)
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    found, started = world.candidates(snapshot, world.start)
    assert found == [] and history.failed(started.root)


def test_the_true_pair_is_judged_first_among_many_same_file_commits(world: World) -> None:
    world.branch("base", world.start)
    for i in range(5):
        world.commit("Cargo.toml", f"version = {i}\n", f"Bump release {i}")
    world.commit("f.rs", "fn f() -> u8 { 2 }\n", "Add feature flag handling")
    landed = world.commit("Cargo.toml", "version = 4\nfeature = true\n", "Document the feature")
    world.branch("pr", world.start)
    world.commit("Cargo.toml", "version = 0\n", "Tweak metadata")
    stale = world.commit("f.rs", "fn f() -> u8 { 1 }\n", "Add feature flag handling")
    snapshot = Snapshot("acme/widget", 1, stale, world.start, "main")
    world.judge = Judge(lambda p: "same" if p["pr_sha"] == stale else "different")
    world.candidates(snapshot, landed)
    assert world.judge.pairs[0]["pr_sha"] == stale
    assert len(world.judge.pairs) <= history.RANKED


def test_old_copies_below_many_new_commits_are_found(world: World) -> None:
    world.branch("payoff", world.start)
    world.commit("p.rs", "fn payoff() {}\n", "Add payoff curve")
    old = world.commit("p.rs", "fn payoff() {}\n// zero duration\n", "Handle zero duration")
    world.branch("wallet")
    for i in range(7):
        world.commit("w.rs", f"step {i}\n", f"Wallet step {i}")
    head = git(world.work, "rev-parse", "HEAD")
    git(world.work, "checkout", "-q", "payoff")
    (world.work / "p.rs").write_text("fn payoff() {}\n// zero duration fixed\n")
    git(world.work, "commit", "-q", "--amend", "-am", "Handle zero duration")
    landed = git(world.work, "rev-parse", "HEAD")
    world.judge = Judge(lambda p: "same" if p["pr_sha"] == old else "different")
    snapshot = Snapshot("acme/widget", 1, head, landed, "main")
    [found], _ = world.candidates(snapshot, landed)
    assert (old, landed) in {(p["pr_sha"], p["base_sha"]) for p in world.judge.pairs}
    assert found["body"].count(history.short(landed)) == 1


def test_a_branch_with_nothing_missing_has_no_notice(world: World) -> None:
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    found, started = world.candidates(snapshot, world.start)
    assert found == []
    assert not (started.root / "freshness.json").exists()


def other_work(world: World) -> dict[str, str]:
    world.branch("cost-fn-payoff", world.start)
    payoff = world.commit("p.rs", "payoff\n", "Add payoff curve")
    world.branch("remote-main", world.start)
    landed = world.commit("CONTRIBUTING.md", "rules\n", "Add contributing docs")
    world.branch("cost-fn-decision-tree")
    tree = world.commit("tree.rs", "tree\n", "Add decision tree")
    world.branch("cost-fn-wallet")
    wallet = world.commit("w.rs", "wallet\n", "Add wallet state")
    world.branch("cost-fn-effective-cost")
    child = world.commit("e.rs", "cost\n", "Add effective cost")
    return {"payoff": payoff, "landed": landed, "tree": tree, "wallet": wallet, "child": child}


def test_commits_from_other_work_name_where_they_belong(world: World) -> None:
    c = other_work(world)
    world.forge = Forge("main", {"main": c["landed"]})
    world.forge.open = [
        pull(75, "main", "cost-fn-decision-tree", c["tree"]),
        pull(38, "cost-fn-wallet", "cost-fn-effective-cost", c["child"]),
        pull(37, "cost-fn-payoff", "cost-fn-wallet", c["wallet"]),
    ]
    snapshot = Snapshot("acme/widget", 37, c["wallet"], c["payoff"], "cost-fn-payoff")
    pulls = {75: c["tree"], 38: c["child"], 37: c["wallet"]}
    [found], _ = world.candidates(snapshot, c["payoff"], pulls)
    body = found["body"]
    for part in (
        "`cost-fn-payoff`",
        c["landed"][:7],
        "`main`, where they already landed",
        c["tree"][:7],
        "#75 (`cost-fn-decision-tree`)",
    ):
        assert part in body
    for part in (c["wallet"][:7], "#38", c["child"][:7]):
        assert part not in body
    assert findings.body_numbers(body) == []
    clean = Snapshot("acme/widget", 37, c["wallet"], c["tree"], "cost-fn-decision-tree")
    assert world.candidates(clean, c["tree"], pulls)[0] == []


def test_a_listing_saved_in_the_run_is_used_over_the_api(world: World) -> None:
    c = other_work(world)
    world.forge = Forge("main", {"main": c["landed"]})
    snapshot = Snapshot("acme/widget", 37, c["wallet"], c["payoff"], "cost-fn-payoff")
    started = world.started(snapshot)
    disk.write(
        started.root / "open-prs.json", [pull(75, "main", "cost-fn-decision-tree", c["tree"])]
    )
    world.forge.open = []
    repository = world.repository({75: c["tree"]})
    [found] = history.foreign(
        world.context(), started, repository, snapshot, started.root / "evidence", c["payoff"]
    )
    assert "#75" in found["body"]


def test_a_pull_request_stacked_on_this_one_is_not_other_work(world: World) -> None:
    world.branch("feat-a", world.start)
    world.commit("a1.rs", "a1\n", "Add helper")
    world.commit("a2.rs", "a2\n", "Add feature A")
    world.branch("feat-c")
    upper = world.commit("c.rs", "c\n", "Add feature C")
    git(world.work, "checkout", "-q", "feat-a")
    head = world.commit("a3.rs", "a3\n", "Handle an edge case")
    world.forge = Forge("main", {"main": world.start})
    world.forge.open = [pull(10, "main", "feat-a", head), pull(11, "feat-a", "feat-c", upper)]
    snapshot = Snapshot("acme/widget", 10, head, world.start, "main")
    found, _ = world.candidates(snapshot, world.start, {10: head, 11: upper})
    assert found == []


def test_a_stale_base_is_reported_on_the_pull_request_that_carries_it(world: World) -> None:
    world.judge = Judge("different")
    world.branch("feat-a", world.start)
    world.commit("parser.rs", "parser\n", "Add parser")
    lower = world.commit("a.rs", "a\n", "Add feature A")
    world.branch("feat-c")
    upper = world.commit("c.rs", "c\n", "Add feature C")
    world.branch("trunk", world.start)
    world.commit("bump.rs", "bump\n", "Bump version")
    landed = world.commit("parser.rs", "parser\n", "Add parser")
    world.forge = Forge("main", {"main": world.start})
    world.forge.open = []
    assert len(world.candidates(Snapshot("acme/widget", 10, lower, landed, "main"), landed)[0]) == 1
    assert world.candidates(Snapshot("acme/widget", 11, upper, lower, "feat-a"), lower)[0] == []
    world.branch("feat-a-rebased", landed)
    rebased = world.commit("a.rs", "a\n", "Add feature A")
    [found], _ = world.candidates(Snapshot("acme/widget", 11, upper, rebased, "feat-a"), rebased)
    assert "rebase onto `feat-a`" in found["body"]


def test_open_work_under_a_default_base_is_a_dependency(world: World) -> None:
    world.branch("feat-y", world.start)
    needed = world.commit("y.rs", "y\n", "Add parser")
    world.branch("feat-x")
    head = world.commit("x.rs", "x\n", "Use parser")
    world.forge = Forge("main", {"main": world.start})
    world.forge.open = [pull(19, "main", "feat-y", needed), pull(20, "main", "feat-x", head)]
    snapshot = Snapshot("acme/widget", 20, head, world.start, "main")
    [found], _ = world.candidates(snapshot, world.start, {19: needed, 20: head})
    assert "Setting its base to `feat-y`" in found["body"]
    assert "rebase onto `main`" not in found["body"]


def test_another_pull_request_pushed_since_the_listing_is_compared_as_it_is_now(
    world: World,
) -> None:
    world.branch("feat-y", world.start)
    needed = world.commit("y.rs", "y\n", "Add parser")
    world.branch("feat-x")
    head = world.commit("x.rs", "x\n", "Use parser")
    world.forge = Forge("main", {"main": world.start})
    world.forge.open = [pull(19, "main", "feat-y", "f" * 40), pull(20, "main", "feat-x", head)]
    snapshot = Snapshot("acme/widget", 20, head, world.start, "main")
    [found], started = world.candidates(snapshot, world.start, {19: needed, 20: head})
    assert "#19" in found["body"] and not history.failed(started.root)


def test_a_base_too_far_ahead_to_compare_fails_the_check_and_not_the_review(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.branch("newer", world.start)
    landed = world.commit("b.rs", "newer\n", "Evaluate a payoff curve")
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")

    def whole(self: Repository, base: str, head: str) -> dict[str, str]:
        raise errors.TooLarge("git wrote more than 256 MB of output")

    monkeypatch.setattr(Repository, "patch_ids", whole)
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    found, started = world.candidates(snapshot, landed)
    assert found == [] and history.failed(started.root)


def test_a_failed_foreign_check_is_skipped(world: World) -> None:
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")
    world.forge.fail = True
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    assert world.candidates(snapshot, world.start)[0] == []


def test_an_expired_run_is_not_absorbed(world: World) -> None:
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")

    def expire(path: str) -> Any:
        raise errors.Expired("out of time")

    world.forge.get = expire  # type: ignore[method-assign]
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    with pytest.raises(errors.Expired):
        world.candidates(snapshot, world.start)


@pytest.mark.parametrize("error", [errors.ConfigError("bad"), errors.Expired("late")])
def test_a_judge_that_cannot_continue_is_not_absorbed(world: World, error: Exception) -> None:
    world.branch("newer", world.start)
    landed = world.commit("b.rs", "newer\n", "Evaluate a payoff curve")
    world.branch("wallet", world.start)
    stale = world.commit("b.rs", "older\n", "Evaluate a payoff curve")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise error

    world.judge.run = refuse  # type: ignore[method-assign]
    pair = {"id": "x", "pr_sha": stale, "base_sha": landed, "files": [], "score": (0.0, 0.0)}
    snapshot = Snapshot("acme/widget", 1, stale, world.start, "main")
    started = world.started(snapshot)
    with pytest.raises(type(error)):
        history._judged(world.context(), started, world.repository(), [pair])


def test_a_configuration_error_in_the_foreign_check_is_not_skipped(world: World) -> None:
    world.branch("topic", world.start)
    head = world.commit("w.rs", "wallet\n", "Add wallet state")

    def broken(path: str) -> Any:
        raise errors.ConfigError("bad")

    world.forge.get = broken  # type: ignore[method-assign]
    snapshot = Snapshot("acme/widget", 1, head, world.start, "main")
    with pytest.raises(errors.ConfigError):
        world.candidates(snapshot, world.start)


def test_several_copies_are_listed_three_at_a_time(world: World) -> None:
    repository = world.repository()
    shas = ["a1" + "0" * 38, "b2" + "0" * 38, "c3" + "0" * 38, "d4" + "0" * 38]
    pairs = [{"pr_sha": s, "base_sha": s[::-1], "method": "exact"} for s in shas]
    body = history.rebase_notice("main", pairs, repository)
    assert "copies of commits that landed there" in body
    assert body.count("→") == 3
    assert ", among others" in body
    assert "older" not in body
    likely = [dict(p, method="heuristic") for p in pairs[:2]]
    assert "likely older versions of" in history.rebase_notice("main", likely, repository)


def test_a_branch_name_with_digits_is_not_quoted(world: World) -> None:
    repository = world.repository()
    group = {"branch": "release-2", "number": 5, "shas": [world.start]}
    body = history.foreign_notice("v2", [group], repository, "v2")
    assert "release-2" not in body
    assert "the branch of #5" in body
    assert "this PR's base branch" not in body or "v2" not in body
    landed = {"branch": "dev-3", "shas": [world.start]}
    assert "the default branch, where they already landed" in history.foreign_notice(
        "main", [landed], repository
    )
