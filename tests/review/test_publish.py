import dataclasses
import datetime as dt
import hashlib
import time
from pathlib import Path
from typing import Any, cast

import pytest

import stages
from fake_github import FakeGitHub
from oakagent import config, ledger
from oakagent.basis import clock, disk, errors, github, once, store, text
from oakagent.basis.stage import Agent
from oakagent.config import Mode
from oakagent.ledger import Status
from oakagent.memory.privacy import Private
from oakagent.review import coverage, guard, publish
from oakagent.review.context import Context
from oakagent.review.publish import Outcome
from oakagent.review.run import Run
from oakagent.runtimes import upkeep
from oakagent.snapshot import Snapshot

SNAP = stages.SNAPSHOT
FOOTER = "<sub><code>oakagent · automated · aaaaaaa</code></sub>"


def finding(claim: str = "bad result", **extra: Any) -> dict[str, Any]:
    return stages.finding(claim, **extra)


def notice(claim: str, body: str) -> dict[str, Any]:
    found = finding(claim, scope="pr", body=body)
    for key in ("path", "line", "side"):
        found.pop(key)
    return found


class Fixture:
    """A validated review waiting at the head the forge reports, ready to publish."""

    def __init__(self, root: Path, settings: dict[str, Any] | None = None, **forge: Any) -> None:
        self.home = root / "home"
        held = store.Disk(self.home / "state")
        self.github = FakeGitHub(SNAP, **forge)
        self.settings = settings or {}
        self.weights: dict[str, Any] | None = None
        self.ctx = Context(
            home=self.home,
            config=config.parse({**stages.MINIMAL, **self.settings}),
            store=held,
            ledger=ledger.Ledger(held),
            github=cast(Any, self.github),
            identity=stages.BOT,
            agent=cast(Agent, None),
            deadline=clock.Deadline(60),
            references=None,
            mode=Mode.LIVE,
        )
        self.budget = publish.Budget()
        self.secret: Private | None = None
        self.root = self.home / "runs/acme-widget-pr1/run"
        (self.root / "evidence").mkdir(parents=True)
        name = hashlib.sha256(stages.PROOF).hexdigest()
        (self.root / "evidence" / f"{name}.txt").write_bytes(stages.PROOF)
        (self.root / "diff.patch").write_text(stages.PATCH)
        self.run = Run(self.root, SNAP, "recipe")
        self.set([finding()])

    def set(self, items: list[dict[str, Any]], root: Path | None = None) -> dict[str, Any]:
        root = root or self.root
        pr = {"repo": SNAP.repo, "number": SNAP.number, "head_sha": SNAP.head}
        final = {"pr": pr, "post": items, "suppressed": []}
        disk.write(root / "final.json", final)
        disk.write(
            root / "manifest.json",
            {
                "snapshot": SNAP.as_dict(),
                "recipe": self.run.recipe,
                "run_id": root.name,
                "final_digest": text.digest(final),
            },
        )
        self.ctx.ledger.finish(SNAP, self.run.recipe, root, Status.PENDING, mode=Mode.LIVE)
        return final

    def publish(self, root: Path | None = None) -> Outcome:
        root = root or self.root
        return self.release(self.ctx, Run(root, SNAP, self.run.recipe), self.final(root))

    def release(self, ctx: Context, run: Run, final: dict[str, Any]) -> Outcome:
        return publish.release(
            ctx, run, final, recipe=self.run.recipe, budget=self.budget, secret=self.secret
        )

    def final(self, root: Path | None = None) -> dict[str, Any]:
        return disk.read((root or self.root) / "final.json")

    def entry(self) -> dict[str, Any]:
        return self.ctx.ledger.entry(SNAP.key)

    def reviewed(self) -> bool:
        return self.ctx.ledger.reviewed(SNAP, self.run.recipe)

    def new_tick(self) -> None:
        self.budget = publish.Budget()

    def several(self) -> None:
        self.set(
            [finding("first defect"), finding("second defect"), finding("third defect", scope="pr")]
        )


@pytest.fixture
def world(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path, {"tick": {"max_findings": 1}})


@pytest.fixture
def plain(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def test_finding_cap_preserves_remaining_and_distinct_same_anchor_claims(world: Fixture) -> None:
    world.several()
    original = world.final()
    for index in range(3):
        world.new_tick()
        assert world.publish() is Outcome.PUBLISHED
        assert world.budget.findings == 1
        assert world.entry()["posted"] == index + 1
        assert world.reviewed() == (index == 2)
        assert world.publish() is Outcome.PENDING
        world.github.inline.append(
            {"path": "a.rs", "line": 1, "side": "RIGHT", "pull_request_review_id": index + 1}
        )
    assert len(world.github.sent) == 3
    assert len({p["marker"] for p in world.ctx.ledger.publications()}) == 3
    assert world.final() == original
    assert len(list((world.root / "publications").glob("*.json"))) == 3


def test_a_lost_partial_publication_recovers_before_next_batch(
    world: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.several()
    post = world.github.post

    def lost(path: str, payload: Any) -> Any:
        post(path, payload)
        raise github.APIError("response lost", delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(world.github, "post", lost)
    with pytest.raises(github.APIError):
        world.publish()
    monkeypatch.setattr(world.github, "post", post)
    assert len(world.github.reviews) == 1
    assert world.budget.findings == 1
    assert world.publish() is Outcome.PENDING
    world.new_tick()
    assert world.publish() is Outcome.PUBLISHED
    assert len(world.github.sent) == 1
    assert disk.read(world.root / "publications/1.json")["review_id"] == 1
    assert not world.reviewed()
    assert world.budget.findings == 1
    world.new_tick()
    assert world.publish() is Outcome.PUBLISHED
    assert len(world.github.sent) == 2


def test_a_lost_publication_is_recovered_though_the_head_moved_since(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    plain.github.fail = False
    landed = {"id": 1, "body": plain.github.sent[0]["body"], "user": {"login": "reviewer-bot"}}
    plain.github.reviews.append(landed)
    plain.github.changed = True
    plain.new_tick()
    assert plain.publish() is Outcome.PUBLISHED
    assert [p["review_id"] for p in plain.ctx.ledger.publications()] == [1]


def lost_then_pushed(plain: Fixture, *, landed: bool) -> Snapshot:
    """A post whose answer was lost, then a push that started a review of a new head."""
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    plain.github.fail = False
    if landed:
        body = plain.github.sent[0]["body"]
        plain.github.reviews.append({"id": 1, "body": body, "user": {"login": "reviewer-bot"}})
    moved = dataclasses.replace(SNAP, head="b" * 40)
    later = plain.home / "runs/acme-widget-pr1/run2"
    later.mkdir(parents=True)
    plain.ctx.ledger.finish(moved, "recipe", later, Status.PENDING, mode=Mode.LIVE)
    return moved


def test_a_post_that_landed_before_a_push_is_recorded_at_the_next_tick(plain: Fixture) -> None:
    moved = lost_then_pushed(plain, landed=True)
    attempt = plain.root / "publication-attempt.json"
    disk.write(attempt, disk.read(attempt) | {"at": "2026-01-01T00:00:00+00:00"})
    publish.orphans(plain.ctx)
    [post] = plain.ctx.ledger.publications()
    assert (post["review_id"], post["run_dir"], post["key"]) == (1, str(plain.root), SNAP.key)
    assert post["at"] == "2026-01-01T00:00:00+00:00"
    assert disk.read(plain.root / "publications/1.json")["review_id"] == 1
    entry = plain.entry()
    assert (entry["snapshot"], entry["status"]) == (moved.as_dict(), "pending")
    publish.orphans(plain.ctx)
    assert len(plain.ctx.ledger.publications()) == 1


def aged(path: Path) -> None:
    """Makes the attempt at `path`, and the reads that missed it, old enough to settle it."""
    attempt = disk.read(path)
    old = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=once.UNSEEN_AGE)
    misses = [old.isoformat(timespec="seconds") for _ in attempt.get("misses", [])]
    disk.write(path, attempt | {"at": old.isoformat(timespec="seconds"), "misses": misses})


def test_a_post_that_never_landed_lets_its_run_go_after_two_reads(plain: Fixture) -> None:
    lost_then_pushed(plain, landed=False)
    attempt = plain.root / "publication-attempt.json"
    aged(attempt)
    publish.orphans(plain.ctx)
    assert "unposted" not in disk.read(attempt)
    publish.orphans(plain.ctx)
    assert "unposted" not in disk.read(attempt)
    aged(attempt)
    publish.orphans(plain.ctx)
    assert plain.ctx.ledger.publications() == []
    assert disk.read(attempt)["unposted"]


def test_a_lost_post_is_sent_again_only_after_two_reads_apart(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    plain.github.fail = False
    assert plain.ctx.ledger.deferred(SNAP)
    plain.new_tick()
    assert plain.publish() is Outcome.PENDING
    plain.new_tick()
    assert plain.publish() is Outcome.PENDING
    assert len(plain.github.sent) == 1
    aged(plain.root / "publication-attempt.json")
    plain.new_tick()
    assert plain.publish() is Outcome.PUBLISHED
    assert len(plain.github.sent) == 2


def test_a_lost_post_listed_late_is_recorded_not_sent_again(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    plain.github.fail = False
    aged(plain.root / "publication-attempt.json")
    assert plain.publish() is Outcome.PENDING
    landed = {"id": 1, "body": plain.github.sent[0]["body"], "user": {"login": "reviewer-bot"}}
    plain.github.reviews.append(landed)
    aged(plain.root / "publication-attempt.json")
    plain.new_tick()
    assert plain.publish() is Outcome.PUBLISHED
    assert len(plain.github.sent) == 1
    assert [p["review_id"] for p in plain.ctx.ledger.publications()] == [1]


def test_an_unknown_delivery_backs_off_without_counting_as_a_failure(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    entry = plain.entry()
    assert entry["status"] == "pending" and not entry.get("failures")
    assert plain.ctx.ledger.deferred(SNAP)
    waits = [round(entry["retry_after"] - time.time(), -1)]
    for _ in range(4):
        waits.append(round(plain.ctx.ledger.unknown(SNAP) - time.time(), -1))
    assert waits == [900, 1800, 3600, 7200, 7200]
    assert plain.entry()["status"] == "pending" and not plain.entry().get("failures")
    plain.github.fail = False
    landed = {"id": 1, "body": plain.github.sent[0]["body"], "user": {"login": "reviewer-bot"}}
    plain.github.reviews.append(landed)
    plain.new_tick()
    assert plain.publish() is Outcome.PUBLISHED
    assert not plain.ctx.ledger.deferred(SNAP)
    assert "retry_after" not in plain.entry()


def test_a_recorded_post_is_settled_and_never_asked_about_again(plain: Fixture) -> None:
    assert plain.publish() is Outcome.PUBLISHED
    assert not upkeep.unsettled(plain.root)
    with plain.ctx.store.document("state").mutate({}) as data:
        data["publications"] = []
    publish.orphans(plain.ctx)
    assert plain.ctx.ledger.publications() == []


def test_a_forgotten_post_stays_forgotten(plain: Fixture) -> None:
    then = time.time() - 40 * 86400
    root = plain.home / "runs/acme-widget-pr1" / f"{int(then * 1000):012x}7{'0' * 19}"
    plain.root.rename(root)
    plain.set([finding()], root)
    assert plain.publish(root) is Outcome.PUBLISHED
    old = dt.datetime.fromtimestamp(then, dt.UTC).isoformat(timespec="seconds")
    with plain.ctx.store.document("state").mutate({}) as data:
        data["reviewed"][SNAP.key]["reviewed_at"] = old
        for post in data["publications"]:
            post["at"] = old
    plain.ctx.ledger.listed([SNAP.repo], [])
    upkeep.forget(plain.home, 30)
    publish.orphans(plain.ctx)
    assert (plain.ctx.ledger.publications(), root.exists()) == ([], False)


def test_the_pending_result_s_own_attempt_is_left_to_its_retry(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    publish.orphans(plain.ctx)
    assert "unposted" not in disk.read(plain.root / "publication-attempt.json")


def test_finding_budget_counts_across_reviews(world: Fixture) -> None:
    assert world.publish() is Outcome.PUBLISHED
    other = world.root.parent / "other"
    (other / "evidence").mkdir(parents=True)
    for path in (world.root / "evidence").iterdir():
        (other / "evidence" / path.name).write_bytes(path.read_bytes())
    (other / "diff.patch").write_text(stages.PATCH)
    world.set([finding("another defect")], other)
    assert world.publish(other) is Outcome.PENDING
    assert len(world.github.sent) == 1


def test_failed_post_stays_pending_and_retry_posts_once(plain: Fixture) -> None:
    plain.github.fail = True
    with pytest.raises(github.APIError):
        plain.publish()
    assert not plain.reviewed()
    assert plain.ctx.ledger.publications() == []
    plain.github.fail = False
    assert plain.publish() is Outcome.PENDING
    aged(plain.root / "publication-attempt.json")
    plain.publish()
    plain.publish()
    assert len(plain.github.sent) == 2
    assert len(plain.ctx.ledger.publications()) == 1


def test_earlier_bot_comment_blocks_rephrased_repeat_on_outdated_anchor(plain: Fixture) -> None:
    plain.github.inline = [
        {
            "path": "a.rs",
            "line": None,
            "body": "Bad result here",
            "user": {"login": "reviewer-bot"},
            "pull_request_review_id": 99,
        }
    ]
    assert plain.publish() is Outcome.COVERED
    assert plain.entry()["status"] == "covered"
    assert disk.read(plain.root / "publication.json")["status"] == "covered"
    plain.github.inline[0]["user"] = {"login": "bob"}
    plain.ctx.ledger.finish(SNAP, plain.run.recipe, plain.root, Status.PENDING, mode=Mode.LIVE)
    assert plain.publish() is Outcome.PUBLISHED


def test_a_comment_by_a_previous_login_of_the_home_blocks_the_repeat(tmp_path: Path) -> None:
    moved = Fixture(tmp_path, {"identity": {"login": "reviewer-bot", "previous_logins": ["old"]}})
    moved.github.inline = [
        {
            "path": "a.rs",
            "line": 1,
            "body": "Bad result here",
            "user": {"login": "old"},
            "pull_request_review_id": 99,
        }
    ]
    assert moved.publish() is Outcome.COVERED


def test_an_earlier_bot_comment_compares_without_its_signature(plain: Fixture) -> None:
    signed = "Bad result here\n\n<sub><code>oakagent · automated · abc1234</code></sub>"
    plain.github.inline = [
        {
            "path": "a.rs",
            "line": 1,
            "body": signed,
            "user": {"login": "reviewer-bot"},
            "pull_request_review_id": 99,
        }
    ]
    assert plain.publish() is Outcome.COVERED


def shared_pull(plain: Fixture, monkeypatch: pytest.MonkeyPatch, comments: list[dict]) -> None:
    """Pull request 2 carries this one's commits and holds these comments."""
    original = plain.github.pages

    def pages(path: str, field: str | None = None) -> list[Any]:
        if path.endswith("/pulls/2/comments"):
            return comments
        return original(path, field)

    monkeypatch.setattr(plain.github, "pages", pages)
    disk.write(plain.root / "sharing.json", [2])


SAID_THERE = {
    "id": 30,
    "path": "a.rs",
    "line": 1,
    "body": "Bad result here",
    "user": {"login": "reviewer-bot"},
    "pull_request_review_id": 98,
}


def test_a_bot_comment_on_a_pull_request_sharing_commits_blocks_the_repeat(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pull requests carrying the same commits need one comment on them.
    shared_pull(plain, monkeypatch, [SAID_THERE])
    assert plain.publish() is Outcome.COVERED


def test_a_reply_or_a_person_on_a_pull_request_sharing_commits_covers_nothing(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = {**SAID_THERE, "in_reply_to_id": 7}
    person = {**SAID_THERE, "id": 32, "user": {"login": "bob"}}
    shared_pull(plain, monkeypatch, [reply, person])
    assert plain.publish() is Outcome.PUBLISHED


def test_an_earlier_bot_comment_on_another_defect_at_the_anchor_does_not_cover_it(
    plain: Fixture,
) -> None:
    body = "Re-running `assemble` into an existing `out` never removes files from an earlier run."
    plain.github.inline = [
        {
            "path": "a.rs",
            "line": 1,
            "side": "RIGHT",
            "user": {"login": "reviewer-bot"},
            "pull_request_review_id": 99,
            "body": body,
        }
    ]
    assert plain.publish() is Outcome.PUBLISHED


def test_a_person_s_comment_on_another_point_at_the_anchor_does_not_cover_it(
    plain: Fixture,
) -> None:
    # Whether a person's comment covers a finding is the curator's call, made with a quote of it.
    plain.github.inline = [
        {
            "path": "a.rs",
            "line": 2,
            "side": "RIGHT",
            "user": {"login": "bob"},
            "pull_request_review_id": 99,
            "body": "The PR that adds this might be a better link.",
        }
    ]
    assert plain.publish() is Outcome.PUBLISHED


EARLIER = (
    "I think you meant to rebase onto `main`: this branch carries `aaaaaaa`, a copy of `bbbbbbb`."
)


def test_earlier_rebase_notice_blocks_a_new_one(plain: Fixture) -> None:
    claim = "branch carries superseded work: " + "a" * 40 + " -> " + "b" * 40
    plain.set([notice(claim, "This branch carries older copies; rebase onto `main`.")])
    plain.github.reviews = [{"id": 7, "body": EARLIER, "user": {"login": "reviewer-bot"}}]
    assert plain.publish() is Outcome.COVERED
    assert not plain.github.sent


def test_a_history_notice_naming_a_new_commit_is_not_a_repeat(plain: Fixture) -> None:
    claim = (
        "branch carries superseded work: "
        + ("a" * 40 + " -> " + "b" * 40)
        + ", "
        + ("c" * 40 + " -> " + "d" * 40)
    )
    plain.set([notice(claim, "Two stale copies remain; rebase onto the base branch.")])
    plain.github.reviews = [{"id": 7, "body": EARLIER, "user": {"login": "reviewer-bot"}}]
    assert plain.publish() is Outcome.PUBLISHED


def test_finding_cap_prefers_approved_weight(tmp_path: Path) -> None:
    weights = {"default": 1, "weights": {"acme/widget": {"api-contract": {"w": 1.5}}}}
    disk.write(tmp_path / "home/state/eval/acceptance-weights.json", weights)
    world = Fixture(tmp_path, {"tick": {"max_findings": 1}})
    second = finding("second defect", category="api-contract")
    world.set([finding("first defect"), second])
    assert world.publish() is Outcome.PUBLISHED
    comments = world.github.sent[0]["comments"]
    assert [c["body"].split("\n")[0] for c in comments] == ["second defect"]
    assert comments[0]["body"].endswith(FOOTER)


def test_a_finding_ends_with_its_head_and_names_no_model(plain: Fixture) -> None:
    work = plain.root / "stages/verify/attempt-1"
    work.mkdir(parents=True)
    disk.write(work / "execution.json", {"model": "test/model-a", "name": "test/model-a"})
    checker = {"tool": "codex", "requested": "test/model-b", "model": "test/model-b"}
    disk.write(plain.root / "crosscheck.json", {"verdicts": [], "checker": checker})
    plain.set([finding("a defect")])
    assert plain.publish() is Outcome.PUBLISHED
    body = plain.github.sent[0]["comments"][0]["body"]
    assert body.endswith(FOOTER)
    assert "model" not in body


def test_a_configured_footer_signs_the_finding(tmp_path: Path) -> None:
    own = Fixture(tmp_path, {"signature": {"footer": "acme reviewer"}})
    assert own.publish() is Outcome.PUBLISHED
    body = own.github.sent[0]["comments"][0]["body"]
    assert body.endswith("<sub><code>acme reviewer · aaaaaaa</code></sub>")


def test_a_title_heads_its_finding(plain: Fixture) -> None:
    plain.set([finding("a defect", title="Empty batch panics")])
    assert plain.publish() is Outcome.PUBLISHED
    body = plain.github.sent[0]["comments"][0]["body"]
    assert body.startswith("**Empty batch panics**\n\na defect\n\n<sub>")


def test_a_finding_mentions_no_one_and_links_nowhere(plain: Fixture) -> None:
    zw = "\u200b"
    said = "Ask @carol, see [the guide](https://t.example) and #12; `@x` stays."
    plain.set(
        [
            finding("inline", title="Ping @dave", body=said),
            notice("history", "Like https://github.com/acme/widget/pull/3, @erin."),
        ]
    )
    assert plain.publish() is Outcome.PUBLISHED
    sent = plain.github.sent[0]
    assert sent["comments"][0]["body"].startswith(
        f"**Ping @{zw}dave**\n\nAsk @{zw}carol, see the guide and #{zw}12; `@x` stays."
    )
    assert sent["body"].startswith(
        f"Like https{zw}://github{zw}.com/acme/widget/pull/3, @{zw}erin."
    )
    assert said in [c["body"] for c in plain.ctx.ledger.publications()[0]["comments"]]


def test_definite_rejection_backs_off_instead_of_blocking_every_tick(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rejected(path: str, payload: Any) -> Any:
        raise github.APIError("GitHub POST: HTTP 422", status=422)

    monkeypatch.setattr(plain.github, "post", rejected)
    with pytest.raises(github.APIError):
        plain.publish()
    assert plain.entry()["status"] == "failed"
    assert plain.ctx.ledger.deferred(SNAP)
    assert plain.ctx.ledger.priority(SNAP) != 0


def test_private_corpus_text_never_reaches_a_comment(plain: Fixture, tmp_path: Path) -> None:
    secret = tmp_path / "private-notes.md"
    secret.write_text(
        "the team decided the relay must drop fragments older than one epoch always\n"
    )
    leaked = "Per the plan, the relay must drop fragments older than one epoch always here."
    plain.set([finding("bad result", body=leaked)])
    plain.secret = Private([secret])
    assert plain.publish() is Outcome.COVERED
    assert not plain.github.sent
    reason = disk.read(plain.root / "publication.json")["suppressed"][0]["reason"]
    assert reason == "reproduces private corpus text"


@pytest.mark.parametrize("where", ["title", "test"])
def test_private_corpus_text_reaches_no_title_or_shown_test(tmp_path: Path, where: str) -> None:
    shown = Fixture(tmp_path, {"review": {"show_failing_tests": True}})
    secret = tmp_path / "private-notes.md"
    secret.write_text("the relay must drop fragments older than one epoch always\n")
    item = finding("bad result", body="drop fragments older than one epoch always.")
    if where == "title":
        item["title"] = "The relay must"
    else:
        item["body"] = "The relay keeps stale fragments."
        test = "// the relay must drop fragments older than one epoch always"
        disk.write(
            shown.root / "candidates.json",
            {"post": [item | {"repro": {"test": test, "command": "cargo test"}}]},
        )
    shown.set([item])
    shown.secret = Private([secret])
    assert shown.publish() is Outcome.COVERED
    assert not shown.github.sent


CITED = {
    "repo": SNAP.repo,
    "sha": SNAP.head,
    "path": "docs/spec.md",
    "line": 3,
    "end": 3,
    "text": "the relay must drop fragments older than one epoch always",
}


@pytest.mark.parametrize("shown", [False, True])
def test_a_citation_is_shown_above_the_failing_test_only_when_switched_on(
    tmp_path: Path, shown: bool
) -> None:
    review = {"show_failing_tests": True, "show_citations": shown}
    fixture = Fixture(tmp_path, {"review": review})
    item = finding("bad result")
    repro = {"test": "assert!(false);", "command": "cargo test"}
    disk.write(
        fixture.root / "candidates.json",
        {"post": [item | {"citations": [CITED], "repro": repro}]},
    )
    fixture.set([item])
    assert fixture.publish() is Outcome.PUBLISHED
    body = fixture.github.sent[-1]["comments"][0]["body"]
    quoted = "> the relay must drop fragments older than one epoch always"
    link = f"(https://github.com/{SNAP.repo}/blob/{SNAP.head}/docs/spec.md#L3)"
    assert (quoted in body and link in body) is shown
    assert "<details><summary>Test that fails" in body
    if shown:
        assert body.index(quoted) < body.index("<details>")


def test_a_citation_of_private_corpus_text_is_left_out(tmp_path: Path) -> None:
    fixture = Fixture(tmp_path, {"review": {"show_citations": True}})
    secret = tmp_path / "private-notes.md"
    secret.write_text("the relay must drop fragments older than one epoch always\n")
    item = finding("The relay keeps stale fragments.")
    disk.write(fixture.root / "candidates.json", {"post": [item | {"citations": [CITED]}]})
    fixture.set([item])
    fixture.secret = Private([secret])
    assert fixture.publish() is Outcome.PUBLISHED
    body = fixture.github.sent[-1]["comments"][0]["body"]
    assert "older than one epoch" not in body and "The relay keeps stale fragments." in body


def test_a_comment_with_a_citation_is_not_said_again(tmp_path: Path) -> None:
    fixture = Fixture(tmp_path, {"review": {"show_citations": True}})
    item = finding("The relay keeps stale fragments.")
    disk.write(fixture.root / "candidates.json", {"post": [item | {"citations": [CITED]}]})
    fixture.set([item])
    _, comments = publish.compose(fixture.ctx.config, fixture.run, [item])
    assert "> the relay" in comments[0]["body"]
    earlier = {"user": {"login": "reviewer-bot"}, "path": "a.rs", "body": comments[0]["body"]}
    fixture.github.inline = [earlier]
    assert fixture.publish() is Outcome.COVERED


def test_dry_run_remains_pending(plain: Fixture) -> None:
    dry = dataclasses.replace(plain.ctx, mode=Mode.DRY)
    assert plain.release(dry, plain.run, plain.final()) is Outcome.PENDING
    assert not plain.github.sent
    assert not plain.reviewed()


def test_base_change_blocks_publication(plain: Fixture) -> None:
    plain.github.changed = True
    assert plain.publish() is Outcome.DEFERRED
    assert not plain.github.sent
    assert plain.entry()["status"] == "outdated"


def test_head_change_defers_publication(plain: Fixture) -> None:
    plain.github.snapshot = dataclasses.replace(SNAP, head="c" * 40)
    assert plain.publish() is Outcome.DEFERRED
    assert not plain.github.sent
    assert plain.entry()["status"] == "outdated"
    assert not (plain.root / "publication-attempt.json").exists()


def test_a_changed_pull_request_below_defers_publication(plain: Fixture) -> None:
    below = dataclasses.replace(SNAP, number=2, head="d" * 40)
    disk.write(plain.root / "stack.json", [below.as_dict()])
    assert plain.publish() is Outcome.DEFERRED
    assert not plain.github.sent
    assert plain.entry()["status"] == "outdated"


def test_a_covered_finding_does_not_create_fingerprint(plain: Fixture) -> None:
    plain.github.inline = [
        {
            "path": "a.rs",
            "line": 1,
            "side": "RIGHT",
            "body": "Bad result here",
            "user": {"login": "reviewer-bot"},
            "pull_request_review_id": 99,
        }
    ]
    assert plain.publish() is Outcome.COVERED
    assert plain.ctx.ledger.publications() == []


def test_cap_defers_without_marking_reviewed(plain: Fixture) -> None:
    plain.budget.posts = plain.ctx.config.tick.max_posts
    assert plain.publish() is Outcome.PENDING
    assert plain.entry()["status"] == "pending"


def test_editing_final_cannot_bypass_verification(plain: Fixture) -> None:
    final = plain.final()
    final["post"][0]["body"] = "changed claim"
    with pytest.raises(errors.Error, match=f"{plain.root} is not the validated"):
        plain.release(plain.ctx, plain.run, final)
    assert not plain.github.sent


def test_identity_mismatch_publishes_nothing(tmp_path: Path) -> None:
    world = Fixture(tmp_path, login="mallory")
    assert world.publish() is Outcome.FAILED
    assert world.github.sent == []
    entry = world.entry()
    assert entry["status"] == Status.FAILED.value
    assert "mallory" in entry["error"] and "reviewer-bot" in entry["error"]
    assert entry["retry_after"] == pytest.approx(time.time() + ledger.BASE_DELAY, abs=30)


def test_a_deadline_during_publication_is_not_a_failure(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def expired(path: str) -> Any:
        raise errors.Expired("the tick deadline passed")

    monkeypatch.setattr(plain.github, "get", expired)
    with pytest.raises(errors.Expired):
        plain.publish()
    assert plain.github.sent == []
    assert plain.entry()["status"] == Status.PENDING.value


def test_a_question_beyond_the_weekly_allowance_is_not_asked(tmp_path: Path) -> None:
    world = Fixture(tmp_path, {"ask": {"per_week": 1}})
    question = finding("why this?", body="@alice why is the limit fixed?", category="question")
    world.set([question])
    assert world.publish() is Outcome.PUBLISHED
    posted = world.github.sent[0]["comments"][0]["body"]
    assert posted.startswith("Why is the limit fixed?")
    assert world.ctx.ledger.publications()[0]["comments"][0]["asks"] == ["alice"]
    again = finding("why that?", body="@alice why is the step fixed?", category="question")
    world.set([again])
    assert world.publish() is Outcome.COVERED
    reason = disk.read(world.root / "publication.json")["suppressed"][0]["reason"]
    assert reason == "weekly question allowance spent"


def test_a_question_that_names_nobody_is_held_for_that_not_for_the_allowance(
    tmp_path: Path,
) -> None:
    world = Fixture(tmp_path, {"ask": {"per_week": 1}})
    world.set([finding("why this?", body="Why is the limit fixed?", category="question")])
    assert world.publish() is Outcome.COVERED
    reason = disk.read(world.root / "publication.json")["suppressed"][0]["reason"]
    assert reason == "question names nobody to ask"


def test_an_author_who_asked_for_no_comments_gets_none(tmp_path: Path) -> None:
    world = Fixture(tmp_path, {"github": {"owner": "acme", "no_post_authors": ["alice"]}})
    assert world.publish() is Outcome.COVERED
    assert not world.github.sent
    # The result is settled, so no later tick comes back to post it.
    assert world.entry()["status"] == "covered" and world.reviewed()
    [drop] = disk.read(world.root / "publication.json")["suppressed"]
    assert drop["reason"] == publish.NO_POSTS


def test_a_result_from_an_older_recipe_is_outdated(plain: Fixture) -> None:
    run = Run(plain.root, SNAP, plain.run.recipe)
    outcome = publish.release(plain.ctx, run, plain.final(), recipe="newer", budget=plain.budget)
    assert outcome is Outcome.DEFERRED
    assert plain.entry()["status"] == "outdated"
    assert not plain.github.sent


@pytest.mark.parametrize(
    "marked",
    [{"kind": "experiment"}, {"kind": "backfill", "publishable": False}],
)
def test_an_experiment_or_replay_is_never_published(plain: Fixture, marked: dict[str, Any]) -> None:
    manifest = disk.read(plain.root / "manifest.json")
    disk.write(plain.root / "manifest.json", {**manifest, **marked})
    with pytest.raises(errors.Error, match="experimental"):
        plain.publish()
    assert not plain.github.sent


def test_the_marker_names_the_batch(plain: Fixture) -> None:
    assert plain.publish() is Outcome.PUBLISHED
    body = plain.github.sent[0]["body"]
    marker = plain.ctx.ledger.publications()[0]["marker"]
    assert marker in body
    assert marker.startswith("<!-- oakagent:review ") and marker.endswith(" -->")


def test_findings_per_review_come_from_the_config(tmp_path: Path) -> None:
    world = Fixture(tmp_path, {"review": {"max_findings_per_review": 2}})
    world.several()
    assert world.publish() is Outcome.PUBLISHED
    assert world.budget.findings == 2
    assert world.entry()["posted"] == 2


NAMES = "abcd"


def capped_world(tmp_path: Path, cap: int | None, *, before: int = 2) -> Fixture:
    world = Fixture(tmp_path, {"review": {"max_findings_per_pr": cap}})
    old = [finding(f"old defect {NAMES[n]}") for n in range(before)]
    earlier = dataclasses.replace(SNAP, head="b" * 40)
    world.ctx.ledger.finish(earlier, world.run.recipe, world.root, Status.PENDING, mode=Mode.LIVE)
    world.ctx.ledger.published(earlier, 7, "<!-- oakagent:review old -->", old)
    world.set([finding(f"new defect {NAMES[n]}") for n in range(4)])
    return world


def test_cap_counts_every_head_of_the_pull_request(tmp_path: Path) -> None:
    world = capped_world(tmp_path, 3)
    assert publish.given(world.ctx.ledger, SNAP) == 2
    assert world.publish() is Outcome.PUBLISHED
    assert len(world.github.sent[0]["comments"]) == 1
    out = disk.read(world.root / "publication.json")["suppressed"]
    assert [x["cause"] for x in out] == ["over_budget"] * 3
    assert disk.read(world.root / "final.json")["suppressed"] == []
    assert not world.ctx.ledger.deferred(SNAP)


def test_cap_keeps_the_best_ordered(tmp_path: Path) -> None:
    world = Fixture(tmp_path, {"review": {"max_findings_per_pr": 1}})
    world.set([finding("line defect"), finding("notice defect", scope="pr")])
    assert world.publish() is Outcome.PUBLISHED
    assert "notice defect" in world.github.sent[0]["body"]
    assert not world.github.sent[0]["comments"]
    out = disk.read(world.root / "publication.json")["suppressed"]
    assert [x["finding"] for x in out] == [finding("line defect")["body"]]


def test_a_spent_cap_covers_the_snapshot(tmp_path: Path) -> None:
    world = capped_world(tmp_path, 2)
    assert world.publish() is Outcome.COVERED
    assert not world.github.sent
    assert len(disk.read(world.root / "publication.json")["suppressed"]) == 4


def test_no_cap_posts_as_before(tmp_path: Path) -> None:
    world = capped_world(tmp_path, None)
    assert world.publish() is Outcome.PUBLISHED
    assert len(world.github.sent[0]["comments"]) == 4
    assert not (world.root / "publication.json").exists()


def test_the_cap_is_validated() -> None:
    for bad in (0, 21):
        with pytest.raises(errors.ConfigError, match=r"review\.max_findings_per_pr"):
            config.parse({**stages.MINIMAL, "review": {"max_findings_per_pr": bad}})


def test_over_budget_is_the_gate_cause() -> None:
    from oakagent.review.gate import Cause

    assert Cause.OVER_BUDGET.value == "over_budget"
    assert publish.capped([{"id": "a"}, {"id": "b"}], 1, 2) == ([{"id": "a"}], [{"id": "b"}])


CUT = (
    "<sub>Reviewed the 6 newest of 104 commits; "
    "the rest of the pull request will be reviewed in the next cycles.</sub>"
)


def cut_head(tmp_path: Path, **settings: Any) -> Fixture:
    world = Fixture(tmp_path, settings)
    disk.write(world.root / "commits.json", [{"sha": f"{i:040x}"} for i in range(104)])
    return world


def body(sent: dict[str, Any]) -> str:
    """The posted body without its marker."""
    return sent["body"].rpartition("\n")[0]


def test_the_first_post_on_a_cut_head_says_how_much_was_read(tmp_path: Path) -> None:
    world = cut_head(tmp_path, review={"coverage": True})
    assert world.publish() is Outcome.PUBLISHED
    assert body(world.github.sent[0]) == CUT
    [publication] = world.ctx.ledger.publications()
    assert world.entry()["coverage"]["note"] == {
        "commits": 104,
        "sampled": 6,
        "full": False,
        "review_id": 1,
        "marker": publication["marker"],
    }
    assert disk.read(world.root / "publication-attempt.json")["note"]["commits"] == 104


def test_without_coverage_the_first_post_on_a_cut_head_says_what_was_left_out(
    tmp_path: Path,
) -> None:
    world = cut_head(tmp_path, tick={"max_findings": 1})
    world.several()
    for _ in range(2):
        world.new_tick()
        assert world.publish() is Outcome.PUBLISHED
    first, second = [body(sent) for sent in world.github.sent]
    assert first.endswith(
        "<sub>Reviewed the 6 newest of 104 commits; the older ones were not reviewed.</sub>"
        f"\n\n{FOOTER}"
    )
    assert "newest of" not in second


def test_a_review_of_code_that_was_not_run_says_nothing_of_the_bots_sandbox(
    tmp_path: Path,
) -> None:
    world = Fixture(tmp_path, {})
    guard.record(world.root, guard.Guard(entry_points=("build.rs",)))
    assert world.publish() is Outcome.PUBLISHED
    assert guard.UNRUN not in world.github.sent[0]["body"]


def test_a_head_within_the_cut_gets_no_note(tmp_path: Path) -> None:
    world = Fixture(tmp_path, {"review": {"coverage": True}})
    disk.write(world.root / "commits.json", [{"sha": f"{i:040x}"} for i in range(6)])
    assert world.publish() is Outcome.PUBLISHED
    assert "newest of" not in world.github.sent[0]["body"]


def test_only_the_first_post_on_a_head_carries_the_note(tmp_path: Path) -> None:
    world = cut_head(tmp_path, review={"coverage": True}, tick={"max_findings": 1})
    world.several()
    for _ in range(3):
        world.new_tick()
        assert world.publish() is Outcome.PUBLISHED
    first, *rest = [body(sent) for sent in world.github.sent]
    assert first.endswith(CUT + "\n\n" + FOOTER)
    assert all("newest of" not in b for b in rest)
    assert world.entry()["coverage"]["note"]["review_id"] == 1


def test_a_first_post_after_full_coverage_says_so(tmp_path: Path) -> None:
    world = cut_head(tmp_path, review={"coverage": True})
    done = {"b.rs": {"digest": "d", "done": True}}
    world.ctx.ledger.cover(SNAP, {"files": done, "version": coverage.VERSION})
    assert world.publish() is Outcome.PUBLISHED
    assert body(world.github.sent[0]).startswith("<sub>Reviewed the pull request in full")
    assert world.entry()["coverage"]["note"]["full"] is True


def test_a_note_lost_with_its_response_is_recorded_on_recovery(tmp_path: Path) -> None:
    world = cut_head(tmp_path, review={"coverage": True})
    world.github.fail = True
    with pytest.raises(github.APIError):
        world.publish()
    world.github.fail = False
    landed = {"id": 1, "body": world.github.sent[0]["body"], "user": {"login": "reviewer-bot"}}
    world.github.reviews.append(landed)
    world.new_tick()
    assert world.publish() is Outcome.PUBLISHED
    assert len(world.github.sent) == 1
    assert world.entry()["coverage"]["note"]["review_id"] == 1


class Judge:
    """Answers the comment-said stage with `said`, or fails it."""

    def __init__(self, said: list[dict[str, Any]] | None = None) -> None:
        self.said, self.seen = said, []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any) -> Any:
        self.seen.append(disk.read(inputs / "comments-trusted.json"))
        if self.said is None:
            raise errors.ContractError("no result")
        return validate({"said": self.said}, inputs), inputs


READ = {"id": 7, "path": "b.rs", "line": 2, "user": {"login": "bob"}, "body": "Earlier."}
ASKED = "Doesn't this pass even without the check?"


def judged(plain: Fixture, judge: Judge, later: list[dict[str, Any]]) -> Outcome:
    plain.ctx = dataclasses.replace(plain.ctx, agent=cast(Agent, judge))
    plain.github.inline = [READ, *later]
    disk.write(plain.root / "comments.json", {"inline": [READ], "conversation": [], "reviews": []})
    return plain.publish()


def later(body: str = ASKED, association: str = "MEMBER") -> dict[str, Any]:
    return {
        "id": 8,
        "path": "a.rs",
        "line": 4,
        "user": {"login": "bob"},
        "author_association": association,
        "body": body,
    }


def test_a_finding_a_person_said_after_the_run_read_the_comments_is_not_posted(
    plain: Fixture,
) -> None:
    (found,) = plain.final()["post"]
    said = [{"id": found["id"], "comment": 8, "quote": "pass even without the check"}]
    judge = Judge(said)
    assert judged(plain, judge, [later()]) is Outcome.COVERED
    assert [c["id"] for c in judge.seen[0]["inline"]] == [8]
    (dropped,) = disk.read(plain.root / "publication.json")["suppressed"]
    assert (dropped["reason"], dropped["covered_by"]["comment"]) == (publish.SAID_SINCE, "8")


def test_the_weighing_of_newer_comments_leaves_the_publication_lock_free(
    plain: Fixture,
) -> None:
    (found,) = plain.final()["post"]
    held = plain.ctx.store

    class Holding(Judge):
        """Takes the publication lock during its model call, as another publisher would; it
        raises `errors.Busy` if the publication being weighed holds the lock."""

        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any) -> Any:
            with held.lock("publication"):
                return super().run(inputs, stage, prompt, validate, **kw)

    said = [{"id": found["id"], "comment": 8, "quote": "pass even without the check"}]
    assert judged(plain, Holding(said), [later()]) is Outcome.COVERED


def test_a_comment_made_while_the_newer_ones_were_weighed_defers_the_publication(
    plain: Fixture,
) -> None:
    forge = plain.github

    class Talking(Judge):
        """Answers like `Judge`, and each time a person comments again meanwhile, so the comments
        it weighed are never the ones the publication reads next."""

        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any) -> Any:
            forge.inline.append(later() | {"id": 100 + len(self.seen)})
            return super().run(inputs, stage, prompt, validate, **kw)

    judge = Talking([])
    assert judged(plain, judge, [later()]) is Outcome.PENDING
    assert len(judge.seen) == 2


def test_a_cover_that_does_not_quote_its_comment_is_discarded(plain: Fixture) -> None:
    (found,) = plain.final()["post"]
    said = [{"id": found["id"], "comment": 8, "quote": "words nobody wrote"}]
    assert judged(plain, Judge(said), [later()]) is Outcome.PUBLISHED


def test_a_cover_quoting_fewer_than_three_words_is_discarded(plain: Fixture) -> None:
    (found,) = plain.final()["post"]
    said = [{"id": found["id"], "comment": 8, "quote": "the check"}]
    assert judged(plain, Judge(said), [later()]) is Outcome.PUBLISHED


def test_a_stranger_s_later_comment_is_never_weighed(plain: Fixture) -> None:
    (found,) = plain.final()["post"]
    said = [{"id": found["id"], "comment": 8, "quote": "pass even without the check"}]
    judge = Judge(said)
    assert judged(plain, judge, [later(association="NONE")]) is Outcome.PUBLISHED
    assert judge.seen == []


def test_a_later_comment_on_another_point_lets_the_finding_through(plain: Fixture) -> None:
    assert judged(plain, Judge([]), [later("Rename this?")]) is Outcome.PUBLISHED


def test_the_post_waits_when_newer_comments_cannot_be_weighed(plain: Fixture) -> None:
    assert judged(plain, Judge(None), [later()]) is Outcome.PENDING
    assert plain.github.sent == []


def test_comments_the_run_read_are_left_to_the_curator(plain: Fixture) -> None:
    judge = Judge(None)
    assert judged(plain, judge, []) is Outcome.PUBLISHED
    assert judge.seen == []


def strict(plain: Fixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes the forge turn away what the real client would not send."""
    send = plain.github.post

    def post(path: str, data: Any) -> Any:
        if reason := github.refused(data):
            raise github.APIError(f"refusing to post {reason}")
        return send(path, data)

    monkeypatch.setattr(plain.github, "post", post)


@pytest.mark.parametrize(
    "body",
    [
        'The tag `<img src="https://cdn.example/a.png">` has no alt text.',
        "The badge `![ci](https://img.example/x.svg)` points at the old name.",
        'The tag `<script src="https://cdn.example/a.js">` has no integrity.',
    ],
)
def test_a_finding_that_quotes_markup_is_posted(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    strict(plain, monkeypatch)
    plain.set([finding("one") | {"body": body}, finding("two", scope="pr") | {"body": body}])
    assert plain.publish() is Outcome.PUBLISHED
    [sent] = plain.github.sent
    assert body in sent["comments"][0]["body"] and body in sent["body"]


def test_a_finding_the_client_refuses_is_dropped_and_the_others_are_posted(
    plain: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    strict(plain, monkeypatch)
    leaks = finding("one", id="leak") | {"body": "The key is `ghp_" + "a" * 36 + "`."}
    plain.set([leaks, finding("two", id="kept")])
    assert plain.publish() is Outcome.PUBLISHED
    [sent] = plain.github.sent
    assert len(sent["comments"]) == 1
    [drop] = disk.read(plain.root / "publication.json")["suppressed"]
    assert (drop["id"], drop["reason"]) == ("leak", publish.UNSENDABLE + "a credential")
    plain.new_tick()
    assert plain.publish() is Outcome.SKIPPED


def test_a_review_whose_only_finding_is_refused_ends_covered(plain: Fixture) -> None:
    plain.set([finding("one") | {"body": "The key is `ghp_" + "a" * 36 + "`."}])
    assert plain.publish() is Outcome.COVERED
    assert plain.entry()["status"] == Status.COVERED.value and not plain.github.sent
