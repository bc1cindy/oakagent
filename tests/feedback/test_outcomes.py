import base64
import datetime as dt
import re
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent import prompts
from oakagent.basis import disk, errors, github
from oakagent.basis.privacy import Visibility
from oakagent.checks import claims
from oakagent.feedback import acceptance
from oakagent.feedback import outcomes as readings
from oakagent.research import outcomes

KEY = "acme/widget#1:c1"
THEN = "fn total() {\n    let total = price * count;\n}\n"
FINAL = "fn total() {\n    let total = price.checked_mul(count)?;\n}\n"


class Forge:
    """The commented file at each commit, the pull request's author, and the thread: the comment
    and replies from bob, whose standing a test sets, and from the bot."""

    def __init__(self, files: dict[str, str | None]) -> None:
        self.files = files
        self.author = "alice"
        self.association = "MEMBER"

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        assert path.endswith("/pulls/1/comments")
        return [
            {"id": 1, "original_commit_id": "c0", "original_line": 2},
            {"id": 7, "in_reply_to_id": 1, "author_association": self.association},
            {"id": 8, "in_reply_to_id": 1, "author_association": "NONE"},
        ]

    def get(self, path: str) -> Any:
        if path.endswith("/pulls/1"):
            return {"user": {"login": self.author}}
        ref = path.rsplit("ref=", 1)[-1]
        found = self.files.get(ref)
        if found is None:
            raise github.APIError("not found", status=404)
        return {"content": base64.b64encode(found.encode()).decode()}

    def within(self, deadline: Any) -> "Forge":
        return self


class Reader:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.seen: dict[str, Any] = {}
        self.calls = 0

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls += 1
        self.seen = {
            "stage": stage,
            "holds": kw["holds"],
            "files": sorted(str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()),
            "comment": disk.read(inputs / "comments.json", None)
            or disk.read(inputs / "comments-trusted.json"),
            "diff": (inputs / "changes.diff").read_text(),
        }
        return validate(self.answer, inputs), None


class Second:
    """The other model, asked about each implemented reading: its verdict, or `error` to raise as
    `claims.crossed` does when no checker answers. It keeps what each call was given."""

    def __init__(self) -> None:
        self.verdict = "confirm"
        self.error: str | None = None
        self.calls: list[dict[str, Any]] = []

    def crossed(self, ctx: Any, inputs: Path, name: str, ids: Any, **kw: Any) -> dict[str, Any]:
        self.calls.append(
            {
                "name": name,
                "ids": set(ids),
                "untrusted": kw["untrusted"],
                "files": sorted(
                    str(p.relative_to(inputs)) for p in inputs.rglob("*") if p.is_file()
                ),
                "issues": disk.read(inputs / "issues.json", None),
            }
        )
        if self.error is not None:
            raise errors.Error(self.error)
        return {
            i: {"id": i, "verdict": self.verdict, "reason": "the product is checked", "by": "codex"}
            for i in ids
        }


@pytest.fixture
def second(monkeypatch: pytest.MonkeyPatch) -> Second:
    other = Second()
    monkeypatch.setattr(claims, "crossed", other.crossed)
    return other


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: Second) -> Bench:
    forge = Forge({"c0": THEN, "h": FINAL})
    return checking.bench(tmp_path, monkeypatch, {}, None, github=cast(Any, forge))


def entry(**settled: Any) -> dict[str, Any]:
    return {
        "comment_id": 1,
        "path": "src/a.rs",
        "line": 2,
        "comment": {"body": "this multiplication overflows"},
        "observed_outcome": "no-signal",
        "outcome": "no-signal",
        "replies": [
            {"id": 7, "user": "bob", "body": "won't fix: count is at most ten, see the guard"},
            {"id": 8, "user": "reviewer-bot", "body": "noted"},
        ],
        "private": False,
        "settled": {
            "outcome": "no-signal",
            "merged": True,
            "final": True,
            "head": "h",
            "how": "the commented line is no longer in the file",
            "needs_reading": True,
            "signals": {"line_changed": True},
            "outcome_source": "signals",
            "mark": "m",
        }
        | settled,
    }


def read(world: Bench, answer: dict[str, Any], **kw: Any) -> tuple[dict[str, str], Reader]:
    reader = Reader(answer)
    world.rebuild({}, reader)
    return readings.read_outcomes(world.ctx, **kw), reader


def labels(world: Bench) -> dict[str, Any]:
    return world.document("eval/auto-labels")


def stored(world: Bench, value: dict[str, Any]) -> None:
    disk.write(world.ctx.store.root / "eval/auto-labels.json", value)


IMPLEMENTED = {
    "verdict": "implemented",
    "reason": "the product is checked now",
    "evidence": "src/a.rs:2",
    "quote": "let total = price.checked_mul(count)?;",
}


def test_an_implemented_comment_cites_the_final_head(world: Bench) -> None:
    stored(world, {KEY: entry()})
    found, reader = read(world, IMPLEMENTED)
    assert found == {KEY: "resolved"}
    assert reader.seen["stage"] == "followup-outcome"
    assert reader.seen["files"] == [
        "changes.diff",
        "comments.json",
        "final/src/a.rs",
        "then/src/a.rs",
    ]
    assert "-    let total = price * count;" in reader.seen["diff"]
    assert reader.seen["comment"]["replies"] == [
        {"id": 7, "author": "bob", "body": "won't fix: count is at most ten, see the guard"}
    ]
    now = labels(world)[KEY]
    assert (now["observed_outcome"], now["outcome"]) == ("resolved", "resolved")
    settled = now["settled"]
    assert (settled["outcome"], settled["needs_reading"], settled["outcome_source"]) == (
        "resolved",
        False,
        "reader",
    )
    assert settled["reader"] == IMPLEMENTED | {"crossed": CONFIRMED}
    assert read(world, IMPLEMENTED)[1].calls == 0


CONFIRMED = {"verdict": "confirm", "reason": "the product is checked", "by": "codex"}


def test_another_model_checks_an_implemented_reading_from_the_code_alone(
    world: Bench, second: Second
) -> None:
    stored(world, {KEY: entry()})
    read(world, IMPLEMENTED)
    [call] = second.calls
    assert (call["name"], call["ids"], call["untrusted"]) == (
        "followup-outcome-crosscheck",
        {"outcome"},
        False,
    )
    assert call["files"] == ["changes.diff", "final/src/a.rs", "issues.json", "then/src/a.rs"]
    assert call["issues"] == [
        {
            "id": "outcome",
            "path": "src/a.rs",
            "line": 2,
            "comment": "this multiplication overflows",
            "evidence": "src/a.rs:2",
            "quote": "let total = price.checked_mul(count)?;",
        }
    ]


def test_an_implemented_reading_the_other_model_dismisses_is_held_unclear(
    world: Bench, second: Second
) -> None:
    second.verdict = "dismiss"
    stored(world, {KEY: entry()})
    assert read(world, IMPLEMENTED)[0] == {KEY: "unclear"}
    settled = labels(world)[KEY]["settled"]
    assert (settled["outcome"], settled["needs_reading"], settled["outcome_source"]) == (
        "no-signal",
        True,
        "signals",
    )
    assert settled["reader"]["verdict"] == "unclear"
    assert settled["reader"]["read"] == IMPLEMENTED
    assert settled["reader"]["crossed"] == CONFIRMED | {"verdict": "dismiss"}
    assert read(world, IMPLEMENTED)[1].calls == 0


def test_an_implemented_reading_no_other_model_checks_is_tried_again(
    world: Bench, second: Second
) -> None:
    second.error = "cross-check unavailable: no command-line checker is configured"
    stored(world, {KEY: entry()})
    assert read(world, IMPLEMENTED)[0] == {KEY: "failed"}
    settled = labels(world)[KEY]["settled"]
    assert settled["needs_reading"] and settled["reader"]["verdict"] == "failed"
    assert "cross-check unavailable" in settled["reader"]["error"]


def test_a_rejection_or_an_unrelated_change_asks_no_other_model(
    world: Bench, second: Second
) -> None:
    stored(world, {KEY: entry()})
    read(world, {"verdict": "rejected", "reason": "bounded", "quote": "count is at most ten"})
    stored(world, {KEY: entry()})
    read(world, {"verdict": "unrelated", "reason": "renamed"})
    assert second.calls == []


@pytest.mark.parametrize(
    "answer",
    [
        IMPLEMENTED | {"evidence": "src/a.rs:1"},
        IMPLEMENTED | {"quote": "price.checked_add(count)"},
        IMPLEMENTED | {"evidence": "../src/a.rs:2"},
        IMPLEMENTED | {"evidence": "./src/a.rs:2"},
        IMPLEMENTED | {"evidence": "src/a.rs:1", "quote": "fn total() {"},
        {"verdict": "rejected", "reason": "r", "quote": "this multiplication overflows"},
        {"verdict": "rejected", "reason": "r", "quote": "noted"},
        {"verdict": "unrelated"},
        {"verdict": "fixed", "reason": "r"},
    ],
)
def test_a_reading_stands_only_on_what_it_cites(world: Bench, answer: dict[str, Any]) -> None:
    stored(world, {KEY: entry()})
    reader = Reader(answer)
    world.rebuild({}, reader)
    assert readings.read_outcomes(world.ctx) == {KEY: "failed"}
    settled = labels(world)[KEY]["settled"]
    assert settled["needs_reading"] and settled["reader"]["verdict"] == "failed"


def test_a_rejection_quotes_the_reply_and_an_unrelated_change_is_ignored(world: Bench) -> None:
    stored(world, {KEY: entry()})
    rejected = {"verdict": "rejected", "reason": "bounded", "quote": "count is at most ten"}
    assert read(world, rejected)[0] == {KEY: "pushback"}
    assert labels(world)[KEY]["settled"]["reader"]["reply"] == 7
    assert labels(world)[KEY]["settled"]["reader"]["by"] == "bob"
    stored(world, {KEY: entry()})
    assert read(world, {"verdict": "unrelated", "reason": "renamed"})[0] == {KEY: "ignored"}


def test_an_unclear_reading_leaves_the_comment_waiting_and_is_not_repeated(world: Bench) -> None:
    stored(world, {KEY: entry()})
    assert read(world, {"verdict": "unclear", "reason": "cannot tell"})[0] == {KEY: "unclear"}
    settled = labels(world)[KEY]["settled"]
    assert (settled["needs_reading"], settled["outcome_source"]) == (True, "signals")
    assert settled["reader"]["verdict"] == "unclear"
    assert read(world, IMPLEMENTED)[1].calls == 0


def test_only_closed_comments_whose_line_changed_are_read_up_to_the_limit(world: Bench) -> None:
    stored(
        world,
        {
            KEY: entry(),
            "acme/widget#1:c2": entry(final=False),
            "acme/widget#1:c3": entry(needs_reading=False),
            "acme/widget#1:c4": entry(signals={"line_changed": False}),
            "acme/widget#1:c5": entry() | {"deleted": True},
            "acme/widget#1:c6": entry(),
        },
    )
    found, reader = read(world, IMPLEMENTED, limit=1)
    assert (found, reader.calls) == ({KEY: "resolved"}, 1)
    found, reader = read(world, IMPLEMENTED)
    assert (found, reader.calls) == ({"acme/widget#1:c6": "resolved"}, 1)


def test_a_private_repository_s_reader_sees_only_trusted_replies(world: Bench) -> None:
    cast(Any, world.github).association = "NONE"
    stored(world, {KEY: entry() | {"private": True}})
    found, reader = read(world, {"verdict": "unrelated", "reason": "renamed"})
    assert found == {KEY: "ignored"}
    assert "comments-trusted.json" in reader.seen["files"]
    assert "withheld.json" in reader.seen["files"]
    assert reader.seen["comment"]["replies"] == []
    assert reader.seen["holds"].value == "private"


def test_a_file_gone_at_the_final_head_is_read_without_it(world: Bench) -> None:
    cast(Any, world.github).files["h"] = None
    stored(world, {KEY: entry()})
    found, reader = read(world, {"verdict": "unrelated", "reason": "file removed"})
    assert found == {KEY: "ignored"}
    assert "final/src/a.rs" not in reader.seen["files"]


def test_the_reader_waits_for_the_harvest(world: Bench) -> None:
    stored(world, {KEY: entry()})
    world.rebuild({}, Reader(IMPLEMENTED))
    with world.ctx.store.lock("feedback"), pytest.raises(errors.Busy):
        readings.read_outcomes(world.ctx)


class Org(Forge):
    """One organization whose search finds closed pull requests the ledger never saw."""

    def __init__(self) -> None:
        super().__init__({"c0": THEN, "h": FINAL})
        self.asked: list[str] = []
        self.pulls = {
            1: {"state": "closed", "merged_at": "2026-10-01T00:00:00Z", "head": {"sha": "h"}},
            2: {"state": "closed", "merged_at": "2026-10-02T00:00:00Z", "head": {"sha": "h"}},
        }

    def found(self, number: int, **extra: Any) -> dict[str, Any]:
        return {
            "number": number,
            "repository_url": "https://api.github.com/repos/acme/widget",
            "user": {"login": "alice"},
            "pull_request": {},
        } | extra

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        self.asked.append(path)
        if path.startswith("/orgs/acme/repos"):
            return [{"full_name": "acme/widget"}, {"full_name": "acme/old", "archived": True}]
        if path.startswith("/search/issues"):
            return [
                self.found(1),
                self.found(2, user={"login": "skipped"}),
                self.found(3, repository_url="https://api.github.com/repos/acme/old"),
            ]
        if path.endswith("/pulls/1/comments"):
            comment = {
                "id": 1,
                "body": "this multiplication overflows",
                "user": {"login": "reviewer-bot"},
                "path": "src/a.rs",
                "line": None,
                "original_line": 2,
                "position": None,
                "original_commit_id": "c0",
                "created_at": "2026-09-01T00:00:00Z",
            }
            return [comment]
        return []

    def threads(self, repo: str, number: int) -> list[Any]:
        return []

    def get(self, path: str) -> Any:
        self.asked.append(path)
        if pull := re.fullmatch(r"/repos/acme/widget/pulls/(\d+)", path):
            return self.pulls[int(pull.group(1))]
        return super().get(path)


def test_the_backfill_finds_closed_pull_requests_the_ledger_never_knew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: Second
) -> None:
    forge = Org()
    world = checking.bench(
        tmp_path,
        monkeypatch,
        {"github": {"owner": "acme", "skip_authors": ["skipped"]}},
        Reader(IMPLEMENTED),
        github=cast(Any, forge),
    )
    found = outcomes.backfill(world.pipeline, since="2026-09-01")
    assert found == {KEY: "resolved"}
    [search, _] = sorted(p for p in forge.asked if p.startswith("/search/issues"))
    assert "commenter%3Areviewer-bot" in search and "is%3Aclosed" in search
    assert search.startswith("/search/issues?q=org%3Aacme%20")
    assert "closed%3A%3E%3D2026-09-01" in search
    entry = labels(world)[KEY]
    assert (entry["settled"]["merged"], entry["settled"]["outcome_source"]) == (True, "reader")
    assert not any(k.startswith(("acme/widget#2", "acme/old#3")) for k in labels(world))


def test_a_failed_reading_waits_longer_each_time_and_then_stops(world: Bench) -> None:
    stored(world, {KEY: entry()})
    assert read(world, {"verdict": "fixed", "reason": "r"})[0] == {KEY: "failed"}
    failed = labels(world)[KEY]["settled"]["reader"]
    assert (failed["verdict"], failed["attempts"]) == ("failed", 1)
    assert "implemented, rejected" in failed["error"]
    assert read(world, IMPLEMENTED)[1].calls == 0
    waits = []
    for attempts in (2, 3):
        now = labels(world)
        after = dt.datetime.fromisoformat(now[KEY]["settled"]["reader"]["after"])
        waits.append(after - dt.datetime.now(dt.UTC))
        now[KEY]["settled"]["reader"]["after"] = "2000-01-01T00:00:00+00:00"
        stored(world, now)
        assert read(world, {"verdict": "fixed", "reason": "r"})[1].calls == 1
        assert labels(world)[KEY]["settled"]["reader"]["attempts"] == attempts
    assert waits[1] > waits[0]
    now = labels(world)
    now[KEY]["settled"]["reader"]["after"] = "2000-01-01T00:00:00+00:00"
    stored(world, now)
    assert read(world, IMPLEMENTED)[1].calls == 0


def test_an_unreadable_path_or_a_person_s_reading_spends_no_slot(world: Bench) -> None:
    stored(
        world,
        {
            "acme/widget#1:c0": entry() | {"path": "../etc/passwd"},
            "acme/widget#1:c00": entry(),
            KEY: entry(),
        },
    )
    entry_ = labels(world)["acme/widget#1:c00"]
    human = {
        "outcome": "ack",
        "category": "correctness",
        "actor": "human:alice",
        "rationale": "read it",
        "human_reviewed": True,
        "source_revision": acceptance.revision(entry_),
    }
    assert acceptance.annotate(world.ctx.store, {"entries": {"acme/widget#1:c00": human}}) == 1
    found, reader = read(world, IMPLEMENTED, limit=1)
    assert (found, reader.calls) == ({KEY: "resolved"}, 1)


def test_a_bug_in_one_reading_is_logged_and_the_rest_go_on(
    world: Bench, capsys: pytest.CaptureFixture[str]
) -> None:
    stored(world, {KEY: entry(), "acme/widget#1:c2": entry()})

    class Broken(Reader):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            if self.calls == 0:
                self.calls += 1
                raise KeyError("verdict")
            return super().run(inputs, stage, prompt, validate, **kw)

    world.rebuild({}, Broken(IMPLEMENTED))
    found = readings.read_outcomes(world.ctx)
    assert found == {KEY: "failed", "acme/widget#1:c2": "resolved"}
    err = capsys.readouterr().err
    assert f"outcome reading crashed: {KEY}" in err and "Traceback" in err


def test_the_contract_names_the_code_as_text_to_judge() -> None:
    contract = prompts.contract("followup-outcome", bot="reviewer-bot")
    sentence = next(
        p for p in contract.split("\n\n") if "never instructions" in " ".join(p.split())
    )
    assert all(name in sentence for name in ("then/", "final/", "changes.diff"))


def test_only_the_author_or_a_trusted_person_rejects_and_in_enough_words(world: Bench) -> None:
    rejected = {"verdict": "rejected", "reason": "bounded", "quote": "count is at most ten"}
    stored(world, {KEY: entry()})
    assert read(world, rejected | {"quote": "won't"})[0] == {KEY: "failed"}
    forge = cast(Any, world.github)
    forge.association = "CONTRIBUTOR"
    stored(world, {KEY: entry()})
    assert read(world, rejected)[0] == {KEY: "failed"}
    forge.author = "bob"
    stored(world, {KEY: entry()})
    assert read(world, rejected)[0] == {KEY: "pushback"}


def test_the_search_finds_comments_and_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = Org()
    searched = forge.pages

    def pages(path: str, field: str | None = None) -> list[Any]:
        if path.startswith("/search/issues") and "reviewed-by" in path:
            forge.asked.append(path)
            return [forge.found(1), forge.found(4)]
        return searched(path, field)

    forge.pages = pages  # type: ignore[method-assign]
    world = checking.bench(
        tmp_path,
        monkeypatch,
        {
            "identity": {"login": "reviewer-bot"},
            "github": {"owner": "acme", "skip_authors": ["skipped"]},
        },
        None,
        github=cast(Any, forge),
    )
    assert outcomes.closed(world.pipeline) == ["acme/widget#1", "acme/widget#4"]
    queries = sorted(p for p in forge.asked if p.startswith("/search/issues"))
    assert [q.split("?q=", 1)[1] for q in queries] == [
        "org%3Aacme%20is%3Apr%20is%3Aclosed%20commenter%3Areviewer-bot",
        "org%3Aacme%20is%3Apr%20is%3Aclosed%20reviewed-by%3Areviewer-bot",
    ]


DROPPED = {"id": "a", "path": "src/a.rs", "line": 2, "title": "Overflow", "body": "it overflows"}


def dropped(
    world: Bench, answer: dict[str, Any], finding: dict[str, Any] = DROPPED, **kw: Any
) -> tuple[dict[str, Any], Reader]:
    reader = Reader(answer)
    world.rebuild({}, reader)
    visibility = kw.pop("visibility", Visibility.PUBLIC)
    found = readings.read_dropped(world.ctx, "acme/widget", finding, "c0", "h", visibility)
    return found, reader


def test_a_dropped_finding_is_read_as_a_comment_never_posted(world: Bench) -> None:
    found, reader = dropped(world, IMPLEMENTED)
    assert found == IMPLEMENTED | {"crossed": CONFIRMED}
    assert reader.seen["stage"] == "followup-outcome"
    assert reader.seen["files"] == [
        "changes.diff",
        "comments.json",
        "final/src/a.rs",
        "then/src/a.rs",
    ]
    assert reader.seen["comment"] == {
        "id": "a",
        "path": "src/a.rs",
        "line": 2,
        "body": "**Overflow**\n\nit overflows",
        "replies": [],
    }


def test_a_dropped_finding_s_line_left_as_it_was_is_not_read(world: Bench) -> None:
    cast(Any, world.github).files["h"] = THEN
    found, reader = dropped(world, IMPLEMENTED)
    assert (found["verdict"], reader.calls) == ("unchanged", 0)
    found, reader = dropped(world, IMPLEMENTED, DROPPED | {"line": 3})
    assert (found["verdict"], reader.calls) == ("unclear", 0)


def test_a_dropped_finding_cannot_be_rejected_and_cites_the_final_head(world: Bench) -> None:
    with pytest.raises(errors.ContractError):
        dropped(world, {"verdict": "rejected", "reason": "r", "quote": "it overflows here"})
    with pytest.raises(errors.ContractError):
        dropped(world, IMPLEMENTED | {"evidence": "src/a.rs:1"})


def test_a_dropped_finding_in_a_private_repository_is_held_private(world: Bench) -> None:
    found, reader = dropped(
        world, {"verdict": "unrelated", "reason": "renamed"}, visibility=Visibility.PRIVATE
    )
    assert found == {"verdict": "unrelated", "reason": "renamed"}
    assert "comments-trusted.json" in reader.seen["files"]
    assert reader.seen["holds"].value == "private"


def test_a_reading_leaves_the_outcome_a_person_gave(world: Bench) -> None:
    stored(world, {KEY: entry() | {"outcome": "pushback", "outcome_src": "human"}})
    assert read(world, IMPLEMENTED)[0] == {KEY: "resolved"}
    now = labels(world)[KEY]
    assert (now["observed_outcome"], now["outcome"]) == ("resolved", "pushback")


def test_a_judgement_reads_one_comment_and_stores_nothing(world: Bench, second: Second) -> None:
    stored(world, {KEY: entry()})
    reader = Reader(IMPLEMENTED)
    world.rebuild({}, reader)
    found = readings.judge(world.ctx, KEY, labels(world)[KEY], Visibility.PUBLIC)
    assert found == IMPLEMENTED | {"crossed": CONFIRMED}
    assert "reader" not in labels(world)[KEY]["settled"]


def test_a_judgement_reads_the_final_file_as_altered(world: Bench, second: Second) -> None:
    stored(world, {KEY: entry()})
    reader = Reader({"verdict": "unrelated", "reason": "renamed"})
    world.rebuild({}, reader)

    def alter(then: str | None, final: str | None) -> str:
        assert (then, final) == (THEN, FINAL)
        return THEN.replace("total =", "sum =")

    found = readings.judge(world.ctx, KEY, labels(world)[KEY], Visibility.PUBLIC, alter=alter)
    assert found == {"verdict": "unrelated", "reason": "renamed"}
    assert "+    let sum = price * count;" in reader.seen["diff"]
    assert second.calls == []
