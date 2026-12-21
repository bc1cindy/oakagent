from typing import Any

import pytest

import checking
from checking import Bench, Forge
from checks import test_acks as acked
from oakagent.basis import disk, github
from oakagent.checks import acks, deferred
from oakagent.config import Mode
from oakagent.review import defer
from oakagent.review.run import Run

LIVE = {**acked.SETTINGS, "ackloop": {"run": "live", "post_notes": True}}
QUIET = {**acked.SETTINGS, "ackloop": {"run": "live"}}
FINDING = {
    "id": "f1",
    "path": "a.rs",
    "line": 3,
    "side": "RIGHT",
    "title": "Negation overflows",
    "body": "`-point` overflows at `i64::MIN`; use `checked_neg`.",
    "category": "correctness",
}
BLOCKING = {"id": "f1", "outcome": defer.BLOCKING, "proof": "no ground", "finding": FINDING}
NOTED = {
    "id": "f2",
    "outcome": defer.NOTED,
    "proof": "`cargo check` of the head finds the expectation at a.rs:1 fulfilled",
    "live_when": "a caller of `payoff`",
    "finding": FINDING | {"id": "f2", "body": "The curve is never scaled."},
}


@pytest.fixture
def world(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Bench:
    acked.patches(monkeypatch, ["p1"])
    return checking.bench(tmp_path, monkeypatch, LIVE, acked.Agent(), github=Forge())


def reviewed(world: Bench, *outcomes: dict[str, Any]) -> tuple[Run, dict[str, Any]]:
    _, run, pr = acked.review(world)
    acked.deferred(run, *outcomes)
    world.github.head = acked.HEAD
    return run, pr


def record(run: Run) -> dict[str, Any]:
    return disk.read(run.root / defer.RECORD)


def test_a_blocking_finding_is_posted_on_its_line_and_a_noted_one_as_a_note(
    world: Bench,
) -> None:
    run, pr = reviewed(world, BLOCKING, NOTED)
    assert deferred.run(world.pipeline, [pr]) == [
        ("acme/widget#5", {"head": acked.HEAD, "posted": 2})
    ]
    (path, finding), (_, note) = world.github.sent
    assert path == "/repos/acme/widget/pulls/5/comments"
    assert {k: finding[k] for k in ("commit_id", "path", "line", "side")} == {
        "commit_id": acked.HEAD,
        "path": "a.rs",
        "line": 3,
        "side": "RIGHT",
    }
    assert finding["body"].startswith("**Negation overflows**\n\n`-point` overflows")
    assert "<!-- oakagent:defer " in finding["body"]
    assert note["body"].startswith(
        "Not blocking: real, but unreachable now (`cargo check` of the head finds the expectation"
        " at a.rs:1 fulfilled). It becomes live with a caller of `payoff`.\n\n"
    )
    assert record(run)["posts"]["f1"]["comment_id"] == 7
    assert defer.held(run.root) == [acks.FOUND]
    # Each finding goes once per head.
    assert deferred.run(world.pipeline, [pr]) == []
    assert len(world.github.sent) == 2


@pytest.mark.parametrize(
    ("settings", "mode"), [({"ackloop": {"run": "dry"}}, Mode.LIVE), ({}, Mode.DRY)]
)
def test_dry_posts_nothing(world: Bench, settings: dict[str, Any], mode: Mode) -> None:
    world.rebuild(LIVE | settings, mode=mode)
    _, pr = reviewed(world, BLOCKING)
    assert deferred.run(world.pipeline, [pr]) == []
    assert world.github.sent == []


def test_a_post_whose_answer_was_lost_is_found_again_and_not_sent_twice(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = world.github

    def lost(path: str, data: Any) -> Any:
        forge.sent.append((path, data))
        forge.inline.append({"id": 9, "user": {"login": forge.user}, "body": data["body"]})
        raise github.APIError("HTTP 502", status=502, delivery=github.Delivery.UNKNOWN)

    monkeypatch.setattr(forge, "post", lost)
    run, pr = reviewed(world, BLOCKING)
    assert deferred.run(world.pipeline, [pr]) == []
    assert "f1" in record(run)["sending"]
    assert deferred.run(world.pipeline, [pr]) == [
        ("acme/widget#5", {"head": acked.HEAD, "posted": 1})
    ]
    assert len(forge.sent) == 1
    assert record(run)["posts"]["f1"]["comment_id"] == 9 and record(run)["sending"] == {}


def test_a_finding_the_bot_already_said_is_not_said_again(world: Bench) -> None:
    said = {"id": 4, "path": "a.rs", "user": {"login": world.github.user}, "body": FINDING["body"]}
    world.github.inline.append(said)
    run, pr = reviewed(world, BLOCKING)
    assert deferred.run(world.pipeline, [pr]) == []
    assert world.github.sent == []
    assert record(run)["posts"]["f1"] == {"comment_id": 4, "url": None, "repeats": True}


@pytest.mark.parametrize(
    ("refusing", "where", "lead"),
    [
        (lambda data: "line" in data, "/pulls/5/comments", "**Negation overflows**"),
        (lambda data: "path" in data, "/issues/5/comments", "`a.rs`\n\n**Negation overflows**"),
    ],
)
def test_a_finding_github_refuses_on_its_line_goes_on_its_file_then_in_the_conversation(
    world: Bench, monkeypatch: pytest.MonkeyPatch, refusing: Any, where: str, lead: str
) -> None:
    forge = world.github
    sent = forge.post

    def refused(path: str, data: Any) -> Any:
        if refusing(data):
            raise github.APIError("HTTP 422", status=422, delivery=github.Delivery.REJECTED)
        return sent(path, data)

    monkeypatch.setattr(forge, "post", refused)
    _, pr = reviewed(world, BLOCKING)
    deferred.run(world.pipeline, [pr])
    [(path, data)] = forge.sent
    assert path == f"/repos/acme/widget{where}" and data["body"].startswith(lead)
    if where.startswith("/pulls"):
        assert (data["path"], data["subject_type"], "line" in data) == ("a.rs", "file", False)


def test_a_finding_placed_on_no_line_goes_on_its_whole_file(world: Bench) -> None:
    whole = BLOCKING | {"finding": FINDING | {defer.WHOLE_FILE: True}}
    _, pr = reviewed(world, whole)
    deferred.run(world.pipeline, [pr])
    [(path, data)] = world.github.sent
    assert path == "/repos/acme/widget/pulls/5/comments"
    assert (data["path"], data["subject_type"], "line" in data) == ("a.rs", "file", False)


def test_a_finding_the_bot_said_in_the_conversation_is_not_said_again(world: Bench) -> None:
    said = {"id": 4, "user": {"login": world.github.user}, "body": f"`a.rs:3`\n\n{FINDING['body']}"}
    world.github.comments.append(said)
    run, pr = reviewed(world, BLOCKING)
    assert deferred.run(world.pipeline, [pr]) == []
    assert world.github.sent == []
    assert record(run)["posts"]["f1"]["repeats"] is True


def test_a_finding_on_the_whole_pull_request_goes_in_the_conversation(world: Bench) -> None:
    whole = BLOCKING | {
        "finding": {k: FINDING[k] for k in ("id", "title", "body")} | {"scope": "pr"}
    }
    _, pr = reviewed(world, whole)
    deferred.run(world.pipeline, [pr])
    [(path, _)] = world.github.sent
    assert path == "/repos/acme/widget/issues/5/comments"


def test_a_finding_that_would_show_private_text_is_withheld(world: Bench) -> None:
    class Leaky:
        def leaks(self, words: str) -> bool:
            return "never scaled" in words

    world.pipeline.__dict__["secret"] = Leaky()
    run, pr = reviewed(world, NOTED)
    assert deferred.run(world.pipeline, [pr]) == []
    assert record(run)["posts"]["f2"] == {"withheld": deferred.LEAKS}
    assert defer.held(run.root) == [] and defer.noted(run.root) == 0


def test_without_post_notes_a_noted_finding_stays_in_the_record_and_the_ack_counts_it(
    world: Bench,
) -> None:
    world.rebuild(QUIET)
    run, pr = reviewed(world, NOTED)
    assert deferred.run(world.pipeline, [pr]) == []
    assert record(run)["posts"]["f2"] == {"withheld": defer.NOTES_OFF}
    assert defer.held(run.root) == [] and (defer.noted(run.root), defer.kept(run.root)) == (0, 1)
    acks.run(world.pipeline, [pr])
    said = world.github.sent[-1][1]["body"]
    assert said.startswith("ACK " + "a" * 40 + ": nothing blocking (0 set aside)")
    assert "One finding is real but shown unreachable in this head, and was not posted." in said


def test_the_ack_counts_the_noted_findings_posted(world: Bench) -> None:
    _, pr = reviewed(world, NOTED)
    deferred.run(world.pipeline, [pr])
    acks.run(world.pipeline, [pr])
    assert world.github.sent[-1][1]["body"].startswith(
        "ACK " + "a" * 40 + ": nothing blocking (0 set aside, 1 deferred finding noted)"
    )
