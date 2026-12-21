import dataclasses
import datetime as dt
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import stages
from oakagent import config, ledger
from oakagent.basis import clock, disk, store
from oakagent.checks import acks
from oakagent.review import coverage
from oakagent.runtimes import reviewed, tick

SETTINGS = config.parse({**stages.MINIMAL, "mode": "live"})
NOW = dt.datetime(2026, 11, 24, 12, tzinfo=dt.UTC)
HEAD = "1" * 40


def test_reviews_come_newest_first_with_their_ack_and_no_body(tmp_path: Path) -> None:
    def entry(number: int, at: str, status: str) -> dict:
        snapshot = {"repo": "acme/widget", "number": number, "head": f"{number}" * 40}
        return {"snapshot": snapshot, "status": status, "reviewed_at": at, "run_dir": "/x"}

    disk.write(
        tmp_path / "state.json",
        {
            "reviewed": {
                "acme/widget#1": entry(1, "2026-11-01T00:00:00+00:00", "clean"),
                "acme/widget#2": entry(2, "2026-11-02T00:00:00+00:00", "published"),
                "acme/widget#3": entry(3, "2026-10-30T00:00:00+00:00", "failed"),
            },
        },
    )
    ack = {"kind": "ACK", "head": "1" * 40, "body": "ACK 1111111", "posted": True, "held": False}
    disk.write(tmp_path / "acks.json", {"acme/widget#1": ack})
    disk.write(
        tmp_path / "queue.json",
        [{"repo": "acme/widget", "number": 4, "created_at": "2026-11-03T00:00:00Z", "draft": True}],
    )

    found = reviewed.listing(tmp_path, 2, SETTINGS)

    assert [item["number"] for item in found["reviews"]] == [2, 1]
    assert found["total"] == 3
    assert found["queue"] == [
        {"repo": "acme/widget", "number": 4, "draft": True, "head": None, "author": None}
        | {"created_at": "2026-11-03T00:00:00Z", "reason": "unknown", "retry_after": None}
    ]
    first = found["reviews"][1]
    assert first["head"] == "1" * 40 and found["reviews"][0]["ack"] is None
    assert first["ack"]["posted"] and "body" not in first["ack"]
    assert "acme/widget#1 1111111: clean" in reviewed.summary(found)
    # A queue recorded alone left out nothing it kept.
    assert found["skipped"] == [] and found["open"]["total"] == 1
    assert set(found["open"]["skipped_by"].values()) == {0}


def test_a_review_carries_why_its_head_has_no_ack(tmp_path: Path) -> None:
    snapshot = {"repo": "acme/widget", "number": 1, "head": "1" * 40}
    entry = {"snapshot": snapshot, "status": "clean", "reviewed_at": "2026-11-01T00:00:00+00:00"}
    disk.write(tmp_path / "state.json", {"reviewed": {"acme/widget#1": entry}})
    wait = {"head": "1" * 40, "at": "2026-11-02T00:00:00+00:00", "reasons": ["trivial diff"]}
    disk.write(tmp_path / "ack-waits.json", {"acme/widget#1": wait})
    [found] = reviewed.listing(tmp_path, 5, SETTINGS)["reviews"]
    assert found["ack_wait"] == wait | {"party": {"trivial diff": "never"}}
    assert reviewed.review(entry, None)["ack_wait"] is None


def test_a_wait_keeps_the_party_the_tick_recorded(tmp_path: Path) -> None:
    snapshot = {"repo": "acme/widget", "number": 1, "head": HEAD}
    disk.write(tmp_path / "state.json", {"reviewed": {"acme/widget#1": {"snapshot": snapshot}}})
    disk.write(tmp_path / "queue.json", {"queue": [snapshot]})
    reason = next(iter(acks.RETRY))
    # After the head's second review the reason is the operator's, which only the record says.
    party = acks.parties([reason], spent=True)
    assert party != acks.parties([reason])
    wait = {"head": HEAD, "at": "2026-11-02T00:00:00+00:00", "reasons": [reason], "party": party}
    disk.write(tmp_path / "ack-waits.json", {"acme/widget#1": wait})

    found = reviewed.listing(tmp_path, 5, SETTINGS)

    assert found["ack_waits"][0]["party"] == party
    assert found["reviews"][0]["ack_wait"]["party"] == party


def test_a_review_counts_its_attempts_and_how_long_its_run_took(tmp_path: Path) -> None:
    root = tmp_path / "runs" / "r1"
    for attempt in ("verify/attempt-1", "verify/attempt-2", "curator/attempt-1"):
        (root / "stages" / attempt).mkdir(parents=True)
    (root / "stages" / "verify" / "attempt-1.egress.jsonl").write_text("{}\n")
    disk.write(root / "manifest.json", {"created_at": "2026-11-01T00:00:00+00:00"})
    disk.write(root / "final.json", {"post": []})
    finished = dt.datetime(2026, 11, 1, 0, 15, tzinfo=dt.UTC).timestamp()
    os.utime(root / "final.json", (finished, finished))
    snapshot = {"repo": "acme/widget", "number": 1, "head": "1" * 40}
    found = reviewed.review({"snapshot": snapshot, "run_dir": str(root)}, None)
    assert (found["attempts"], found["took_secs"]) == (3, 900)
    (root / "final.json").unlink()
    assert reviewed.effort(root) == (3, None)
    gone = reviewed.review({"snapshot": snapshot, "run_dir": str(tmp_path / "gone")}, None)
    assert (gone["attempts"], gone["took_secs"]) == (None, None)


def test_an_empty_home_has_no_reviews(tmp_path: Path) -> None:
    assert reviewed.listing(tmp_path, 5, SETTINGS) == {
        "reviews": [],
        "total": 0,
        "queue": [],
        "queue_order": "execution",
        "open": {
            "at": None,
            "total": 0,
            "reviewed": 0,
            "needs_review": 0,
            "actionable": 0,
            "waiting": 0,
            "skipped": 0,
            "by_reason": dict.fromkeys(reviewed.REASONS, 0),
            "skipped_by": dict.fromkeys(reviewed.LEFT_OUT, 0),
        },
        "skipped": [],
        "ack_waits": [],
        "day": {"reviews": 0, "published": 0, "comments": 0, "acks": 0, "failed": 0, "deferred": 0},
        "acceptance": {"generated": None, "level": None, "groups": []},
    }


def test_acceptance_comes_from_the_last_report_without_its_comments(tmp_path: Path) -> None:
    group = {"repo": "acme/widget", "category": "uncategorized", "total": 9, "decided": 4}
    group |= {"positive": 3, "acceptance": 0.75, "acceptance_interval": [0.3, 0.97], "prs": 3}
    group |= {"source_keys": ["acme/widget#1:c1"], "by_pr": {"acme/widget#1": [1, 1]}}
    disk.write(
        tmp_path / "eval" / "acceptance-report.json",
        {"generated": "2026-11-23T00:00:00+00:00", "groups": [group], "comments": [{}]},
    )
    found = reviewed.listing(tmp_path, 5, SETTINGS)["acceptance"]
    assert found["generated"] == "2026-11-23T00:00:00+00:00"
    [kept] = found["groups"]
    assert kept["acceptance_interval"] == [0.3, 0.97] and kept["settled"] is None
    # The report predates the weekly counts.
    assert kept["weeks"] == {}
    assert "source_keys" not in kept and "by_pr" not in kept


def at(hours: float) -> str:
    return (NOW - dt.timedelta(hours=hours)).isoformat(timespec="seconds")


def entry(status: str, **fields: object) -> dict:
    snapshot = {"repo": "acme/widget", "number": 1, "head": HEAD}
    return {"snapshot": snapshot, "status": status, "recipe": "r", "dry_run": False} | fields


ITEM = {"repo": "acme/widget", "number": 1, "head": HEAD, "recipe": "r"}
SETTLED = reviewed.Records(seen={f"acme/widget#1@{HEAD}": at(10)})
LATER = NOW.timestamp() + 600


@pytest.mark.parametrize(
    ("given", "records", "settings", "expected"),
    [
        ({}, SETTLED, {}, "new"),
        ({}, reviewed.Records(), {"tick": {"settle_minutes": 30}}, "settling"),
        ({}, SETTLED, {"tick": {"settle_minutes": 30}}, "new"),
        (
            {},
            reviewed.Records(requests={"acme/widget#1": HEAD}),
            {"tick": {"settle_minutes": 30}},
            "new",
        ),
        (
            {},
            reviewed.Records(settling={"acme/widget#1": at(3)}),
            {"tick": {"settle_minutes": 30}},
            "new",
        ),
        (entry("clean"), reviewed.Records(), {}, "reviewed"),
        (entry("pending"), SETTLED, {}, "pending-post"),
        (entry("failed", failures=8, retry_after=0), SETTLED, {}, "exhausted"),
        (entry("failed", failures=1, retry_after=NOW.timestamp() - 1), SETTLED, {}, "new-head"),
        (
            {},
            reviewed.Records(billed=10, seen=SETTLED.seen),
            {"limits": {"max_tokens_per_day": 10}},
            "budget",
        ),
        (
            entry("pending"),
            reviewed.Records(billed=10),
            {"limits": {"max_tokens_per_day": 10}},
            "pending-post",
        ),
        (entry("clean", recipe="old"), SETTLED, {}, "recipe-cap"),
        (
            entry("clean", recipe="old"),
            SETTLED,
            {"tick": {"max_recipe_reviews_per_day": 1}},
            "new-head",
        ),
        (entry("clean", snapshot={"head": "0" * 40}), SETTLED, {}, "new-head"),
        ({}, reviewed.Records(cut={"acme/widget#1": {"head": HEAD, "times": 1}}), {}, "cut"),
    ],
)
def test_a_queued_pull_request_says_why_it_waits(
    given: dict, records: reviewed.Records, settings: dict, expected: str
) -> None:
    chosen = config.parse({**stages.MINIMAL, "mode": "live", **settings})
    assert reviewed.turn(ITEM, given, records, chosen, NOW) == (expected, None)


def test_a_failed_head_backs_off_until_its_retry_time() -> None:
    failed = entry("failed", failures=1, retry_after=LATER)
    expected = dt.datetime.fromtimestamp(LATER, dt.UTC).isoformat(timespec="seconds")
    assert reviewed.turn(ITEM, failed, SETTLED, SETTINGS, NOW) == ("backoff", expected)
    held = entry("pending", retry_after=LATER)
    assert reviewed.turn(ITEM, held, SETTLED, SETTINGS, NOW)[0] == "backoff"
    busy = dataclasses.replace(SETTLED, busy={"acme/widget#1": {"head": HEAD, "until": LATER}})
    assert reviewed.turn(ITEM, {}, busy, SETTINGS, NOW) == ("backoff", expected)
    other = {"acme/widget#1": {"head": "0" * 40, "until": LATER}}
    assert reviewed.turn(ITEM, {}, dataclasses.replace(SETTLED, busy=other), SETTINGS, NOW)[0] == (
        "new"
    )


def test_a_head_reviewed_in_parts_owes_the_rest() -> None:
    found = reviewed.turn(ITEM, entry("covered"), reviewed.Records(), SETTINGS, NOW, owed=True)
    assert found == ("coverage-owed", None)


def test_a_head_holding_its_recipe_place_goes_on_its_turn() -> None:
    places = {"taken": {f"acme/widget#1@{HEAD}": NOW.timestamp() - 60}}
    records = dataclasses.replace(SETTLED, places=places)
    old = entry("clean", recipe="old")
    tick = {"tick": {"max_recipe_reviews_per_day": 1}}
    chosen = config.parse({**stages.MINIMAL, "mode": "live", **tick})
    assert reviewed.turn(ITEM, old, records, chosen, NOW)[0] == "new-head"
    other = {"taken": {"acme/widget#2@x": NOW.timestamp() - 60}}
    full = dataclasses.replace(SETTLED, places=other)
    assert reviewed.turn(ITEM, old, full, chosen, NOW)[0] == "recipe-cap"
    spread = config.parse({**stages.MINIMAL, "tick": {"max_recipe_reviews_per_day": 4}})
    assert reviewed.turn(ITEM, old, full, spread, NOW)[0] == "recipe-cap"
    earlier = {"taken": {"acme/widget#2@x": NOW.timestamp() - 6 * 3600}}
    opened = dataclasses.replace(SETTLED, places=earlier)
    assert reviewed.turn(ITEM, old, opened, spread, NOW)[0] == "new-head"


def test_the_listed_queue_reads_the_ledger_beside_it(tmp_path: Path) -> None:
    disk.write(tmp_path / "state.json", {"reviewed": {"acme/widget#1": entry("clean")}})
    disk.write(
        tmp_path / "queue.json", [ITEM | {"author": "alice", "created_at": "t", "draft": False}]
    )
    [item] = reviewed.listing(tmp_path, 5, SETTINGS)["queue"]
    assert (item["head"], item["author"], item["reason"]) == (HEAD, "alice", "reviewed")
    assert "recipe" not in item


def test_the_open_pull_requests_add_up_to_the_queued_and_the_left_out(tmp_path: Path) -> None:
    disk.write(tmp_path / "state.json", {"reviewed": {"acme/widget#1": entry("clean")}})
    shown = {"author": "alice", "created_at": "t", "draft": False}
    bot = {"repo": "acme/widget", "number": 9, "head": "9" * 40, "author": "dependabot[bot]"}
    bot |= {"created_at": "t", "draft": False, "reason": "skip-author"}
    disk.write(
        tmp_path / "queue.json",
        {
            "at": "2026-11-24T11:00:00+00:00",
            "queue": [ITEM | shown, ITEM | shown | {"number": 2}],
            "skipped": [bot],
        },
    )
    found = reviewed.listing(tmp_path, 5, SETTINGS)
    assert found["skipped"] == [bot]
    opened = found["open"]
    assert (opened["at"], opened["total"], opened["skipped"]) == (
        "2026-11-24T11:00:00+00:00",
        3,
        1,
    )
    assert (opened["reviewed"], opened["needs_review"]) == (1, 1)
    assert opened["by_reason"] == dict.fromkeys(reviewed.REASONS, 0) | {"reviewed": 1, "new": 1}
    assert opened["skipped_by"] == {
        "skip-author": 1,
        "untrusted": 0,
        "excluded-repo": 0,
        "private": 0,
        "other": 0,
    }


def test_every_queued_pull_request_shows_its_ack_wait(tmp_path: Path) -> None:
    disk.write(
        tmp_path / "queue.json",
        [ITEM | {"draft": True}, ITEM | {"number": 2, "draft": False}],
    )
    waits = {
        "acme/widget#1": {"head": HEAD, "at": at(2), "reasons": ["head not quiet yet"]},
        "acme/widget#2": {"head": "2" * 40, "at": at(1), "reasons": ["trivial diff"]},
        "acme/widget#3": {"head": "3" * 40, "at": at(1), "reasons": ["closed"]},
    }
    disk.write(tmp_path / "ack-waits.json", waits)
    found = reviewed.listing(tmp_path, 5, SETTINGS)
    # No review is listed, and still every queued pull request's wait is.
    assert found["reviews"] == []
    assert found["ack_waits"] == [
        {"repo": "acme/widget", "number": 2, "head": "2" * 40, "at": at(1)}
        | {"reasons": ["trivial diff"], "party": {"trivial diff": "never"}}
        | {"draft": False, "current": False},
        {"repo": "acme/widget", "number": 1, "head": HEAD, "at": at(2)}
        | {"reasons": ["head not quiet yet"], "party": {"head not quiet yet": "time"}}
        | {"draft": True, "current": True},
    ]


def test_the_day_counts_every_run_and_publication_not_the_last_review(tmp_path: Path) -> None:
    state, runs = tmp_path / "state", tmp_path / "runs"
    now = dt.datetime.now(dt.UTC)

    def ago(hours: float) -> str:
        return (now - dt.timedelta(hours=hours)).isoformat(timespec="seconds")

    def ended(name: str, record: str, hours: float, kind: str | None = None) -> None:
        disk.write(runs / "acme-widget-pr1" / name / record, {"kind": kind} if kind else {})
        moment = (now - dt.timedelta(hours=hours)).timestamp()
        os.utime(runs / "acme-widget-pr1" / name / record, (moment, moment))

    ended("01", "final.json", 1)
    ended("02", "final.json", 3)
    ended("03", "failure.json", 2)
    ended("04", "final.json", 30)
    ended("06", "failure.json", 1, "busy")
    ended("07", "failure.json", 1, "outage")
    ended("08", "failure.json", 1, "failed")
    (runs / "acme-widget-pr1" / "05").mkdir()
    posts = [
        {"key": "acme/widget#1", "at": ago(1), "comments": [{}, {}]},
        {"key": "acme/widget#1", "at": ago(3), "comments": [{}]},
        {"key": "acme/widget#2", "at": ago(30), "comments": [{}, {}, {}]},
    ]
    disk.write(state / "state.json", {"reviewed": {}, "publications": posts})
    earlier = {"head": "0" * 40, "at": ago(5), "posted": True}
    old = {"head": "9" * 40, "at": ago(40), "posted": True}
    acked = {
        "acme/widget#1": {"head": HEAD, "at": ago(1), "posted": True, "history": [old, earlier]},
        "acme/widget#2": {"head": HEAD, "at": ago(1), "posted": False},
    }
    disk.write(state / "acks.json", acked)
    found = reviewed.listing(state, 5, SETTINGS)["day"]
    assert found == {
        "reviews": 4,
        "published": 2,
        "comments": 3,
        "acks": 2,
        "failed": 2,
        "deferred": 2,
    }


# The reasons on which the tick picks the pull request.
PICKED = {"pending-post", "cut", "coverage-owed", "new-head", "new"}
BOT = "reviewer-bot"
BASE = {"base": "b" * 40, "base_ref": "main"}
SETTLE = {"tick": {"settle_minutes": 30}}
# The tick reads the clock, so these times are set from it.
SOON = dt.datetime.now(dt.UTC).timestamp() + 3600


def ago(hours: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")


SEEN = {acks.SEEN: {f"acme/widget#1@{HEAD}": ago(10)}}


def ledgered(status: str, **fields: object) -> dict:
    return entry(status, **({"snapshot": entry("")["snapshot"] | BASE} | fields))


@pytest.mark.parametrize(
    ("given", "documents", "settings", "billed", "owed", "requested"),
    [
        ({}, {}, {}, 0, False, False),
        ({}, {}, SETTLE, 0, False, False),
        ({}, SEEN, SETTLE, 0, False, False),
        ({}, {acks.REQUESTS: {"acme/widget#1": HEAD}}, SETTLE, 0, False, True),
        ({}, {"settling": {"acme/widget#1": ago(3)}}, SETTLE, 0, False, False),
        (ledgered("clean"), {}, {}, 0, False, False),
        (ledgered("clean"), {}, SETTLE, 0, True, False),
        (ledgered("clean"), SEEN, SETTLE, 0, True, False),
        (ledgered("covered"), {}, {}, 0, True, False),
        (ledgered("pending"), {}, {}, 0, False, False),
        (ledgered("pending"), {}, {"limits": {"max_tokens_per_day": 10}}, 10, False, False),
        (ledgered("pending", retry_after=SOON), {}, {}, 0, False, False),
        (ledgered("failed", failures=8, retry_after=0), {}, {}, 0, False, False),
        (ledgered("failed", failures=1, retry_after=SOON), {}, {}, 0, False, False),
        (ledgered("failed", failures=1, retry_after=SOON - 7200), {}, {}, 0, False, False),
        ({}, {}, {"limits": {"max_tokens_per_day": 10}}, 10, False, False),
        ({}, {}, {"limits": {"max_tokens_per_day": 10}}, 9, False, False),
        (ledgered("clean", recipe="old"), {}, {}, 0, False, False),
        (
            ledgered("clean", recipe="old"),
            {},
            {"tick": {"max_recipe_reviews_per_day": 1}},
            0,
            False,
            False,
        ),
        (ledgered("pending", dry_run=True), {}, {"mode": "dry"}, 0, False, False),
        (ledgered("clean", snapshot={"head": "0" * 40}), {}, {}, 0, False, False),
        ({}, {"cut-reviews": {"acme/widget#1": {"head": HEAD, "times": 1}}}, {}, 0, False, False),
    ],
)
def test_a_queued_pull_requests_reason_agrees_with_the_ticks_pick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: dict,
    documents: dict,
    settings: dict,
    billed: int,
    owed: bool,
    requested: bool,
) -> None:
    chosen = config.parse({**stages.MINIMAL, "mode": "live", **settings})
    disk.write(tmp_path / "state.json", {"reviewed": {"acme/widget#1": given}})
    for name, value in documents.items():
        disk.write(tmp_path / f"{name}.json", value)
    monkeypatch.setattr("oakagent.stages.billed", lambda held, hours=24: billed)
    monkeypatch.setattr(coverage, "owing", lambda *args: owed)
    item = {"repo": "acme/widget", "number": 1, "head": HEAD, "recipe": "r"}
    now = dt.datetime.fromisoformat(clock.now())
    records = reviewed.Records.read(tmp_path)
    reason = reviewed.queued(item, {"acme/widget#1": given}, records, chosen, now)["reason"]

    held = store.Disk(tmp_path)
    ctx = SimpleNamespace(
        store=held,
        config=chosen,
        ledger=ledger.Ledger(held),
        mode=chosen.mode,
        identity=SimpleNamespace(login=BOT),
        github=SimpleNamespace(pages=lambda path: []),
    )
    base = {"repo": {"full_name": "acme/widget"}, "sha": BASE["base"], "ref": BASE["base_ref"]}
    pr = {"number": 1, "head": {"sha": HEAD}, "base": base}
    pr["requested_reviewers"] = [{"login": BOT}] if requested else []
    pipeline = SimpleNamespace(ctx=ctx, recipe="r")
    picked = tick._Reviewing(cast(Any, pipeline), [pr])._next(take=False)
    assert (reason in PICKED) == (picked is not None), reason


def test_the_queue_is_listed_in_the_order_the_tick_takes_it_up(tmp_path: Path) -> None:
    def item(number: int) -> dict[str, Any]:
        return {"repo": "acme/widget", "number": number, "head": HEAD, "recipe": "r"}

    def at(number: int, status: str, **fields: object) -> dict[str, Any]:
        snapshot = {"repo": "acme/widget", "number": number, "head": HEAD}
        return entry(status, snapshot=snapshot, **fields)

    entries = {
        "acme/widget#2": at(2, "pending"),
        "acme/widget#5": at(5, "failed", failures=1, retry_after=time.time() + 3600),
        "acme/widget#6": at(6, "clean"),
    }
    disk.write(tmp_path / "state.json", {"reviewed": entries})
    disk.write(tmp_path / "queue.json", {"queue": [item(n) for n in range(1, 7)]})
    disk.write(tmp_path / "cut-reviews.json", {"acme/widget#3": {"head": HEAD, "times": 1}})
    disk.write(tmp_path / f"{acks.REQUESTS}.json", {"acme/widget#4": HEAD})
    found = reviewed.listing(tmp_path, 5, SETTINGS)
    assert [pr["number"] for pr in found["queue"]] == [4, 3, 2, 1, 5, 6]
    assert found["queue_order"] == "execution"
    opened = found["open"]
    assert (opened["needs_review"], opened["actionable"], opened["waiting"]) == (5, 4, 1)
