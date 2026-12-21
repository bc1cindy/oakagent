"""The outputs the dashboard reads, printed by the commands themselves on a small home. With
`OAKDASH_CONTRACT` set, they are also written to that folder, where `desktop/core/tests/contract.rs`
reads them with the dashboard's own types."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import chained
import stages
from oakagent import cli
from oakagent.basis import audit, clock, disk, events
from oakagent.checks import acks
from oakagent.review import guard
from oakagent.runtimes import health
from oakagent.stages import RECENT
from test_traced import RUN, finding, published, reviewed

KEY = "acme/widget#5"
HEAD = "a" * 40
AT = "2026-11-20T10:00:00Z"
CHANGED = "commit 1234567 by carol is not signed"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A home with one of everything the dashboard shows, all of it on one pull request."""
    where = tmp_path / "home"
    state = where / "state"
    disk.write(where / "config.json", stages.MINIMAL)
    run = reviewed(where)
    published(run, 77, finding("f1"), finding("f3") | {"line": 9})
    guard.record(run, guard.Guard(identity=(CHANGED,)))
    disk.write(run / "commits.json", [])
    snapshot = {"repo": "acme/widget", "number": 5, "head": HEAD, "base": "b" * 40}
    entry = {"snapshot": snapshot | {"base_ref": "main"}, "head_sha": HEAD, "status": "published"}
    entry |= {"reviewed_at": AT, "run_dir": str(run), "posted": 2}
    posted = {"key": KEY, "review_id": 77, "comments": [finding("f1")], "at": AT}
    disk.write(state / "state.json", {"reviewed": {KEY: entry}, "publications": [posted]})
    comment = {"id": 1, "url": "https://x/1", "body": "why", "created_at": AT}
    label = {"review_id": 77, "path": "a.rs", "line": 3, "comment": comment, "outcome": "resolved"}
    label |= {"thread_resolved": True, "replies": [{"user": "bob", "created_at": AT, "body": "ok"}]}
    disk.write(state / "eval/auto-labels.json", {f"{KEY}:c1": label})
    ack = {"kind": "ACK", "head": "c" * 40, "at": AT, "posted": True}
    disk.write(state / f"{acks.DOCUMENT}.json", {KEY: ack})
    reasons = [acks.UNQUIET, *sorted(acks.RETRY)]
    wait = {"head": HEAD, "at": AT, "reasons": reasons, "party": acks.parties(reasons, spent=True)}
    disk.write(state / f"{acks.WAITS}.json", {KEY: wait})
    queued = {"repo": "acme/widget", "number": 5, "head": HEAD, "author": "carol", "draft": False}
    disk.write(state / "queue.json", {"at": AT, "queue": [queued], "skipped": []})
    fix = where / "runs/fix/acme-widget-pr5/0001"
    disk.write(fix / "request.json", {"repo": "acme/widget", "number": 5, "id": "7"})
    disk.write(fix / "outcome.json", {"decision": "would open a draft PR", "stop": None})
    pull = {"number": 8, "url": "https://x/8"}
    live = {"state": "done", "action": "open", "repo": "acme/widget", "pr": pull}
    disk.write(state / "fixes.json", {f"{KEY}:7": {"run": str(fix), "live": live}})
    asked = {"repo": "acme/widget", "number": 5, "kind": "comment", "author": "carol", "at": AT}
    asked |= {"url": "https://x/7", "body": "@reviewer-bot fix the typo", "read": True}
    disk.write(state / "mentions.json", {"since": None, "items": {"acme/widget:comment:7": asked}})
    health.record(where, clock.now(), "ok")
    attempt: dict[str, Any] = {"stage": "review-curate", "model": "model-a", "attempt": 1}
    attempt |= {"repo": "acme/widget", "run": f"{RUN}/stages/curator/attempt-1"}
    events.emit(state, "stage-started", **attempt)
    ended = {"outcome": "ok", "secs": 2.0, "queued_secs": 1.0, "phases": {"create": 0.5}}
    events.emit(state, "stage-ended", **attempt, **ended)
    events.emit(state, "review-ended", repo="acme/widget", number=5, outcome="clean", secs=9.0)
    log = state / "audit.jsonl"
    for number in range(3):
        audit.append(log, audit.write("POST", f"/repos/acme/widget/issues/{number}", {}, "sent"))
    audit.rotate(log)
    audit.append(log, audit.write("POST", "/repos/acme/widget/issues/3", {"body": "é"}, "sent"))
    (where / "daemon.log").write_text(f"{AT} [oakagent] tick\n")
    return where


@pytest.fixture
def printed(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> Callable[..., dict[str, Any]]:
    """Runs a command with `--json` and returns what it printed, kept as `name`."""
    kept = Path(os.environ.get("OAKDASH_CONTRACT") or tmp_path / "contract")
    kept.mkdir(parents=True, exist_ok=True)

    def run(name: str, *command: str) -> dict[str, Any]:
        cli.main(["--home", str(home), *command])
        text = capsys.readouterr().out
        (kept / f"{name}.json").write_text(text, encoding="utf-8")
        return json.loads(text)

    return run


def held(*folders: Path) -> dict[Path, bytes]:
    """Returns the contents of every file under `folders` but the locks and the cache of the last
    day's token use, which a reading may refresh."""
    kept = [p for f in folders for p in f.rglob("*") if p.is_file() and "locks" not in p.parts]
    return {p: p.read_bytes() for p in kept if not p.match(f"{RECENT}.json")}


def test_every_command_the_dashboard_runs_prints_its_contract(
    printed: Callable[..., dict[str, Any]], tmp_path: Path
) -> None:
    pull = ("--", "acme/widget", "5")
    sample = tmp_path / "sample"
    drawn = printed("drawn", "rejudge", "--days", "3650", "--json", "--", str(sample))
    assert drawn["steps"]
    commands = {
        "status": ["status", "--json"],
        "fixes": ["fixes", "--rounds", "3", "--json"],
        "reviews": ["reviews", "--limit", "5", "--json"],
        "mentions": ["mentions", "--limit", "5", "--json"],
        "events": ["events", "--limit", "9", "--json"],
        "logs": ["logs", "--tail", "5", "--json"],
        "audit": ["audit", "--log", "--json"],
        "pr": ["pr", "--json", *pull],
        "comments": ["comments", "--json", *pull],
        "runs": ["runs", "--limit", "5", "--json", *pull],
        "run": ["run", "--json", "--", RUN],
        "flows": ["flows", "--days", "3650", "--examples", "2", "--json"],
        "history": ["history", "--json"],
        "operation": ["operation", "--days", "7", "--json"],
        "rejudge": ["rejudge", "--report", "--json", "--", str(sample)],
        "config": ["config", "--json"],
        "identity": ["identity", "accept", "--head", HEAD, "--json", *pull],
    }
    before = held(tmp_path / "home", sample)
    for name, command in commands.items():
        if name == "identity":
            assert held(tmp_path / "home", sample) == before
        found = printed(name, *command)
        assert "error" not in found and found["schema_version"] == 1, name
        if name == "pr":
            assert found["review"]["identity"] == [CHANGED]
    # The hold was accepted above, so nothing is left to accept.
    refused = printed("refusal", "identity", "accept", "--json", *pull)
    assert refused.keys() == {"schema_version", "error"}


def test_the_dashboard_checks_every_log_a_home_may_write(
    printed: Callable[..., dict[str, Any]], home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audit, "ROTATE_BYTES", 3500)
    log = home / "state/audit.jsonl"
    for seed in range(40):
        for part in log.parent.glob("audit.jsonl*"):
            part.unlink()
        chained.live(log, seed)
        found = printed(f"audit-{seed}", "audit", "--log", "--json")
        assert found["state"] != "broken"
