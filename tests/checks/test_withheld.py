"""A defect a review confirmed or left open, and did not post, never lets its head be acked."""

import dataclasses
import datetime as dt
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import stages
import world as worlds
from oakagent.basis import clock, disk, errors
from oakagent.checks import acks, backfilled
from oakagent.review import crosscheck, defer, gate, guard, pack, recheck, reconcile

REPO = "acme/widget"
ACK = {"ack": {"run": "live", "quiet_hours": 0}}
COVERED = {**ACK, "review": {"coverage": True, "coverage_chunk_files": 50}}


def tick(w: worlds.World) -> list[str]:
    """One pass over the pull request, whose follow-up read every thread. Returns what the ACKs
    posted."""
    pr = w.github.get(f"/repos/{REPO}/pulls/1")
    before = len(w.github.sent)
    w.rebuild()
    backfilled.run(w.pipeline, [pr])
    acks.run(w.pipeline, [pr])
    return [sent["body"] for sent in w.github.sent[before:]]


def reasons(w: worlds.World) -> list[str]:
    entry = w.ctx.ledger.entry(w.snapshot.key)
    return acks.held(w.ctx, entry, Path(entry["run_dir"]), w.snapshot.head)


def later(w: worlds.World, **ago: int) -> None:
    """Moves the last failed try of the checks back in time."""
    path = w.latest() / recheck.TRIES
    record = disk.read(path)
    due = clock.parse(record["retry_at"]) - dt.timedelta(**ago)
    disk.write(path, record | {"retry_at": due.isoformat()})


def counting(w: worlds.World) -> None:
    """The sample says 4 bytes, and the verifier measures 8 of them."""

    def sample(work: Path, prompt: str) -> dict[str, Any]:
        value = worlds.Reviewer.sample(work, prompt)
        value["post"][0] |= {
            "body": "Reads 4 bytes past the end of the buffer",
            "numeric_claims": [{"id": "over", "claimed": "4", "description": "bytes past the end"}],
        }
        return value

    def verify(work: Path, prompt: str) -> dict[str, Any]:
        check = {"id": "over", "observed": "8", "relation": "eq", "artifact": "evidence/proof.txt"}
        return {
            "verdicts": [
                stages.confirm(c)
                | {
                    "numeric_checks": [
                        check | {"claimed": n["claimed"]} for n in c.get("numeric_claims", [])
                    ]
                }
                for c in disk.read(work / "candidates.json")
            ]
        }

    w.agent.script |= {"review-commit": sample, "review-verify": verify}


def rewording(body: str) -> Callable[[Path, str], Any]:
    return lambda work, prompt: {
        "rewrites": [{"id": c["id"], "body": body} for c in disk.read(work / "candidates.json")]
    }


def test_a_defect_with_a_wrong_number_is_reworded_with_the_measured_one_and_posted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worlds.build(tmp_path, monkeypatch, ACK)
    counting(w)
    w.agent.script["review-rewrite"] = rewording("Reads 8 bytes past the end of the buffer")
    w.pipeline.review(REPO, 1)
    [posted] = w.final()["post"]
    assert posted["body"] == "Reads 8 bytes past the end of the buffer"
    assert reasons(w) == [acks.FOUND]


@pytest.mark.parametrize("on", [True, False])
def test_a_defect_whose_wrong_number_stays_holds_the_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    w = worlds.build(tmp_path, monkeypatch, {**ACK, "review": {"rewrite_wording": on}})
    counting(w)
    w.agent.script["review-rewrite"] = rewording("Reads 4 bytes past the end")
    w.pipeline.review(REPO, 1)
    assert [x["cause"] for x in w.final()["suppressed"]] == ["unmeasured"]
    assert reasons(w) == [acks.UNWORDED]
    assert not any(body.startswith("ACK") for body in tick(w))


def left_open(w: worlds.World) -> None:
    w.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [
            {"id": c["id"], "verdict": "inconclusive", "reason": "no toolchain"}
            for c in disk.read(work / "candidates.json")
        ]
    }


def overclaiming(w: worlds.World) -> None:
    w.agent.supported = False


# What the review does with a finding, and the reason its ACK waits for, by the cause of the drop.
HELD: dict[str, tuple[Callable[[worlds.World], None], str]] = {
    "unverified": (left_open, acks.INCONCLUSIVE),
    "overclaimed": (overclaiming, acks.UNWORDED),
    "unmeasured": (counting, acks.UNWORDED),
}


@pytest.mark.parametrize("cause", HELD)
def test_a_drop_the_blind_judge_is_not_asked_about_holds_the_ack_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    script, reason = HELD[cause]
    w = worlds.build(tmp_path, monkeypatch, {**ACK, "review": {"rewrite_wording": False}})
    w.github.body = "This is intended."
    script(w)
    w.pipeline.review(REPO, 1)
    assert [x["cause"] for x in w.final()["suppressed"]] == [cause]
    assert w.agent.count("review-recheck") == 0
    assert reasons(w) == [reason]


def test_every_code_kept_from_the_blind_judge_holds_the_ack_or_was_refuted_without_talk() -> None:
    assert {*HELD, gate.Cause.REFUTED.value} == recheck.MECHANICAL


def test_the_crosscheck_that_refutes_a_finding_reads_no_discussion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = stages.World(tmp_path)
    said = "the author says this is intended"
    disk.write(w.run.root / "description.json", {"title": said, "body": said})
    disk.write(w.run.root / "comments.json", {"inline": [{"body": said}]})
    given: list[str] = []

    class Reading(stages.Checking):
        def invoke(self, work: Path, prompt: str, session: Any) -> Any:
            files = [p for p in work.rglob("*") if p.is_file()]
            given.extend([prompt, *(p.read_text(errors="replace") for p in files)])
            return super().invoke(work, prompt, session)

    def refute(candidates: list[dict[str, Any]]) -> Any:
        return {"verdicts": [stages.dismiss(c, "") for c in candidates]}

    monkeypatch.setattr(crosscheck.shutil, "which", lambda name, path=None: f"/fixture/{name}")
    checker = crosscheck.Checker(Reading("codex", refute), "codex", None)
    monkeypatch.setattr(crosscheck, "configured", lambda settings: [checker])
    w.agent.script["review-verify"] = lambda work, prompt: {
        "verdicts": [stages.confirm(c) for c in disk.read(work / "candidates.json")]
    }
    final = reconcile.run(w.context(), w.run, w.run.snapshot, w.candidates())
    assert [x["code"] for x in final["suppressed"]] == ["refuted"]
    assert given and not any(said in text for text in given)


@pytest.mark.parametrize(
    ("dropped", "expected"),
    [
        ({"cause": "unquoted", "elsewhere": True}, [acks.UNPLACED]),
        ({"cause": "over_budget"}, [acks.INCONCLUSIVE]),
        ({"cause": "not_actionable"}, []),
    ],
)
def test_a_drop_no_verifier_weighed_holds_the_ack(
    tmp_path: Path, dropped: dict[str, Any], expected: list[str]
) -> None:
    disk.write(tmp_path / "final.json", {"post": [], "suppressed": [dropped | {"id": "a"}]})
    disk.write(tmp_path / guard.RECORD, {})
    disk.write(tmp_path / recheck.RECORD, {"verdicts": []})
    assert acks.doubts(tmp_path) == expected


@pytest.mark.parametrize("cause", ["unquoted", "over_budget", "not_actionable", "cosmetic"])
def test_a_drop_that_holds_nothing_goes_to_the_blind_judge(cause: str) -> None:
    assert recheck.steerable({"id": "a", "cause": cause, "code": cause})


def nothing(work: Path, prompt: str) -> dict[str, Any]:
    return {"commit_sha": disk.read(work / "meta.json")["commit_sha"], "post": [], "suppressed": []}


def sampled(w: worlds.World) -> set[str]:
    """The files the samples of every run of the pull request read a change of."""
    return {
        line.removeprefix("+++ b/")
        for run in w.runs()
        for patch in (run / "stages").glob("*/input/diff.patch")
        if patch.parent.parent.name.startswith(("commit-", "coverage-"))
        for line in patch.read_text().splitlines()
        if line.startswith("+++ b/")
    }


def test_the_newest_commits_of_a_list_github_cut_are_the_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack, "LISTED", 12, raising=False)
    changes = (*({"a.rs": f"v{i}\n"} for i in range(20)), {"evil.rs": "bad\n"})
    w = worlds.build(tmp_path, monkeypatch, COVERED, changes=changes)
    w.github.commits = w.github.commits[:12]
    w.agent.script["review-commit"] = nothing
    for _ in range(3):
        w.pipeline.review(REPO, 1)
    listed = disk.read(w.runs()[0] / "commits.json")
    assert len(listed) == 21 and listed[-1]["sha"] == w.snapshot.head
    assert {"a.rs", "evil.rs"} <= sampled(w)


def test_a_commit_github_left_out_of_the_list_keeps_its_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pack, "LISTED", 2)
    w = worlds.build(tmp_path, monkeypatch, changes=tuple({"a.rs": f"v{i}\n"} for i in range(4)))
    alice = {"author": {"login": "alice"}, "commit": {"verification": {"verified": True}}}
    w.github.compared = [commit | alice for commit in w.github.commits]
    listed = [commit["sha"] for commit in w.github.commits]
    w.github.commits = w.github.compared[:2]
    w.pipeline.review(REPO, 1)
    kept = disk.read(w.latest() / "commits.json")
    assert [commit["sha"] for commit in kept] == listed
    assert all(commit["author"] == {"login": "alice"} for commit in kept)


@pytest.mark.parametrize("order", ["--topo-order", "--date-order"])
@pytest.mark.parametrize("strategy", [(), ("-s", "ours")])
def test_every_file_no_sample_read_is_owed_after_a_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, strategy: tuple[str, ...]
) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    older = tuple({f"main{i}.rs": "m\n"} for i in range(8))
    w = worlds.build(tmp_path, monkeypatch, COVERED, changes=older)
    work, bare = tmp_path / "work", tmp_path / "remote/acme/widget"
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-02T00:00:00Z")
    worlds.git(work, "checkout", "-qb", "topic", "main")
    worlds.commit(work, tuple({f"topic{i}.rs": "t\n"} for i in range(5)))
    worlds.git(work, "checkout", "-q", "feature")
    worlds.git(work, "merge", "-q", "--no-ff", *strategy, "-m", "merge", "topic")
    worlds.git(work, "push", "-qf", str(bare), "HEAD:refs/pull/1/head")
    head = worlds.git(work, "rev-parse", "HEAD")
    w.snapshot = w.github.snapshot = dataclasses.replace(w.snapshot, head=head)
    listed = worlds.git(work, "rev-list", "--reverse", order, "main..HEAD").split()
    w.github.commits = [{"sha": sha} for sha in listed]
    w.agent.script["review-commit"] = nothing
    for _ in range(3):
        w.pipeline.review(REPO, 1)
    changed = set(worlds.git(work, "diff", "--name-only", "main...HEAD").splitlines())
    assert changed <= sampled(w)
    assert acks.UNREVIEWED not in reasons(w)


@pytest.mark.parametrize("most", [2, 50], ids=["cut", "whole"])
def test_a_merge_that_undoes_a_change_of_the_base_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, most: int
) -> None:
    settings = COVERED | {"review": COVERED["review"] | {"max_commits_per_pr": most}}
    w = worlds.build(tmp_path, monkeypatch, settings, changes=({"a.rs": "a\n"},))
    work, bare = tmp_path / "work", tmp_path / "remote/acme/widget"
    worlds.git(work, "checkout", "-q", "main")
    worlds.commit(work, ({"auth.rs": "one\ntwo\nSECURITY FIX\n"},))
    base = worlds.git(work, "rev-parse", "HEAD")
    worlds.git(work, "checkout", "-q", "feature")
    worlds.git(work, "merge", "-q", "--no-ff", "-s", "ours", "-m", "merge", "main")
    worlds.commit(work, ({"b.rs": "b\n"}, {"auth.rs": "one\n"}, {"c.rs": "c\n"}))
    worlds.git(work, "push", "-qf", str(bare), "main", "HEAD:refs/pull/1/head")
    head = worlds.git(work, "rev-parse", "HEAD")
    w.snapshot = w.github.snapshot = dataclasses.replace(w.snapshot, head=head, base=base)
    listed = worlds.git(work, "rev-list", "--reverse", "--topo-order", "main..HEAD").split()
    w.github.commits = [{"sha": sha} for sha in listed]
    read = []

    def reading(place: Path, prompt: str) -> dict[str, Any]:
        read.extend(p.read_text() for p in place.rglob("*.patch") if p.is_file())
        return nothing(place, prompt)

    w.agent.script["review-commit"] = reading
    for _ in range(3):
        w.pipeline.review(REPO, 1)
    assert any("-SECURITY FIX" in patch for patch in read)


def dismissing(work: Path, prompt: str) -> dict[str, Any]:
    offered = disk.read(work / "candidates.json")["post"]
    return {
        "pr": disk.read(work / "meta.json"),
        "post": [],
        "suppressed": [
            {"id": c["id"], "finding": c["body"], "reason": "said", "code": "intended"}
            for c in offered
        ],
    }


def confirming(work: Path, prompt: str) -> dict[str, Any]:
    real = {"verdict": "confirm", "reason": "real", "evidence": "a.rs:1"}
    return {"verdicts": [{"id": f["id"]} | real for f in disk.read(work / "findings.json")]}


def down(work: Path, prompt: str) -> Any:
    raise errors.ProviderError("rate limited")


def dismissed(w: worlds.World, judge: Callable[[Path, str], Any]) -> None:
    w.github.body = "This is intended."
    w.agent.script |= {"review-curate": dismissing, "review-recheck": judge}
    w.pipeline.review(REPO, 1)


def test_a_judge_that_could_not_run_is_asked_again_until_it_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worlds.build(tmp_path, monkeypatch, ACK)
    dismissed(w, down)
    assert defer.held(w.latest()) == [recheck.UNJUDGED]
    assert acks.party(recheck.UNJUDGED) is acks.Party.AGENT
    tick(w)
    assert w.agent.count("review-recheck") == 2
    # The next try waits, and the one after that waits longer.
    tick(w)
    assert w.agent.count("review-recheck") == 2
    later(w, hours=1)
    w.agent.script["review-recheck"] = lambda work, prompt: {
        "verdicts": [
            {"id": f["id"], "verdict": "dismiss", "reason": "no defect"}
            for f in disk.read(work / "findings.json")
        ]
    }
    tick(w)
    assert defer.held(w.latest()) == []
    assert not (w.latest() / recheck.TRIES).exists()


def test_a_judge_that_keeps_failing_leaves_the_wait_to_the_operator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worlds.build(tmp_path, monkeypatch, ACK)
    dismissed(w, down)
    for _ in range(recheck.ATTEMPTS):
        assert defer.held(w.latest()) == [recheck.UNJUDGED]
        tick(w)
        later(w, days=2)
    assert defer.held(w.latest()) == [recheck.DISMISSED]
    assert acks.party(recheck.DISMISSED) is acks.Party.OPERATOR


def test_a_confirmed_finding_no_live_loop_decides_waits_on_the_operator_and_is_not_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = worlds.build(tmp_path, monkeypatch, ACK)
    dismissed(w, confirming)
    tick(w)
    held = reasons(w)
    assert held == [recheck.DISMISSED] and w.agent.count("review-recheck") == 1
    assert acks.parties(held) == {recheck.DISMISSED: "operator"}
    assert acks.held_text(held) == f"not cleared: {acks.INCOMPLETE}."
