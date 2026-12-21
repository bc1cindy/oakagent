from typing import Any

from oakagent.checks import acks
from oakagent.runtimes import compared

HEAD, RECIPE, KEY = "a" * 40, "r" * 64, "acme/widget#5"
QUEUE = {
    "queue": [{"repo": "acme/widget", "number": 5, "head": HEAD, "recipe": RECIPE}],
    "skipped": [{"repo": "acme/widget", "number": 6, "head": "c" * 40}],
}
CLEAN = {KEY: {"status": "clean", "snapshot": {"head": HEAD}, "recipe": RECIPE}}
ACK = {"user": {"login": "oak"}, "body": f"ACK {HEAD}: nothing blocking"}


def found(
    reviewed: dict[str, Any] | None = None,
    posted: dict[str, Any] | None = None,
    waits: dict[str, Any] | None = None,
    remote: dict[str, Any] | None = None,
) -> list[tuple[str, str, str]]:
    seen = {KEY: {"head": HEAD, "comments": []}} if remote is None else remote
    said = compared.findings(QUEUE, reviewed or {}, posted or {}, waits or {}, seen, "oak")
    return [(f["pull"], f["kind"], f["detail"]) for f in said]


def wait(*reasons: str) -> dict[str, Any]:
    return {KEY: {"head": HEAD, "reasons": list(reasons), "party": acks.parties(reasons)}}


def test_records_that_agree_with_github_leave_nothing_to_say() -> None:
    acked = {KEY: {"head": HEAD, "posted": True}}
    assert found(CLEAN, acked, remote={KEY: {"head": HEAD, "comments": [ACK]}}) == []
    assert found(CLEAN, waits=wait(acks.UNQUIET, acks.opened(2))) == []
    # A head not reviewed yet is the next tick's, and so is one that moved since the queue.
    assert found() == []
    assert found(CLEAN, remote={KEY: {"head": "d" * 40, "comments": []}}) == []


def test_a_pull_request_the_queue_misses_or_keeps_after_it_closed_is_named() -> None:
    other = "acme/widget#7"
    remote = {KEY: {"head": HEAD, "comments": []}, other: {"head": "e" * 40}}
    assert found(remote=remote) == [(other, compared.UNLISTED, "")]
    # A skipped pull request is listed, and one GitHub no longer shows open is named.
    assert found(remote={"acme/widget#6": {"head": "c" * 40}}) == [(KEY, compared.CLOSED, "")]


def test_an_ack_on_one_side_only_is_named() -> None:
    acked = {KEY: {"head": HEAD, "posted": True}}
    assert found(CLEAN, acked) == [(KEY, compared.UNSENT, HEAD[:7])]
    earlier = {"user": {"login": "oak"}, "body": f"ACK {HEAD[:7]} (automated): no findings."}
    remote = {KEY: {"head": HEAD, "comments": [earlier]}}
    assert found(CLEAN, waits=wait(acks.UNQUIET), remote=remote) == [
        (KEY, compared.UNRECORDED, HEAD[:7])
    ]
    # Another person's ACK, or the bot's of another head, is none of this head's.
    others = [ACK | {"user": {"login": "bob"}}, ACK | {"body": f"ACK {'b' * 40}"}]
    remote = {KEY: {"head": HEAD, "comments": others}}
    assert found(CLEAN, waits=wait(acks.UNQUIET), remote=remote) == []


def test_a_reviewed_head_with_no_ack_and_no_wait_is_named() -> None:
    assert found(CLEAN) == [(KEY, compared.SILENT, HEAD[:7])]
    stale = {KEY: {"head": "b" * 40, "reasons": [acks.UNQUIET]}}
    assert found(CLEAN, waits=stale) == [(KEY, compared.SILENT, HEAD[:7])]


def test_a_wait_on_the_agent_that_no_tick_ends_is_named() -> None:
    # A record from an oakagent that named the operator's reason the agent's.
    old = wait(acks.DAY_LIMIT, acks.POSTED, acks.guard.ENTRY_POLICY)
    old[KEY]["party"][acks.guard.ENTRY_POLICY] = "agent"
    assert found(CLEAN, waits=old) == [(KEY, compared.OWNERLESS, acks.guard.ENTRY_POLICY)]
    # A reason one second review ends is the agent's until that review was made.
    assert found(CLEAN, waits=wait(acks.EARLIER, acks.guard.ENTRY_POLICY)) == []
