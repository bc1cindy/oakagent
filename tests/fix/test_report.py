from pathlib import Path
from typing import Any

from oakagent.basis import disk
from oakagent.fix import report

PASSING = {"score": 10, "reason": ""}


def scored(low: int) -> dict[str, Any]:
    return {"correctness": {"score": low, "reason": "C1 misses the edge"}, "alignment": PASSING}


def recorded(run: Path, number: int, judges: list, **more: Any) -> None:
    entry = {
        "round": number,
        "met": ["C1"],
        "failed": [],
        "decision": {"passed": False},
        "lowest": min(min(v["score"] for v in j.values()) for j in judges),
        "judges": judges,
        "judged_by": [{"stage": "fix-judge", "model": "judge-a"}],
        "cross": {"status": "judged", "tool": "claude", "model": "opus"},
    } | more
    disk.write(run / "rounds" / f"{number:02d}" / "round.json", entry)


def test_each_request_shows_its_latest_run_its_best_round_and_its_last_rounds(tmp_path: Path):
    request = tmp_path / "runs/fix/a-b-pr1"
    older, latest = request / "0001", request / "0002"
    disk.write(older / "request.json", {"repo": "a/b", "number": 1, "id": "7"})
    disk.write(older / "outcome.json", {"decision": "not ready", "stop": "ceiling"})
    disk.write(latest / "request.json", {"repo": "a/b", "number": 1, "id": "7"})
    recorded(latest, 1, [scored(9), scored(9)])
    recorded(latest, 2, [scored(6), scored(9)])
    judged_by = [{"stage": "fix-judge", "model": "judge-a", "cut_off": 2, "unjudged": 1}]
    recorded(latest, 3, [scored(8), scored(9)], judged_by=judged_by)
    # A round still being made has no round.json and is left out.
    (latest / "rounds/04").mkdir()
    (latest / "stages/fix-generate-4").mkdir(parents=True)
    [found] = report.fixes(tmp_path, recent=2)
    assert found["stage"] == "fix-generate-4"
    assert (found["run"], found["state"], found["rounds"]) == ("0002", report.RUNNING, 3)
    assert found["best"]["round"] == 1
    assert [r["round"] for r in found["recent"]] == [2, 3]
    judge, cross = found["recent"][1]["judges"]
    assert (judge["model"], judge["lowest"], judge["cut_off"], judge["unjudged"]) == (
        "judge-a",
        8,
        2,
        1,
    )
    assert (cross["stage"], cross["model"], cross["lowest"]) == ("cross", "opus", 9)
    text = report.summary([found])
    assert "a/b#1: running, 3 rounds" in text
    assert "round 3: judge-a=8 (cut_off2, unjudged1) opus=9" in text


def test_a_round_shows_the_proof_of_its_guard_and_an_old_round_none(tmp_path: Path):
    run = tmp_path / "runs/fix/a-b-pr1/0001"
    disk.write(run / "request.json", {"repo": "a/b", "number": 1, "id": "7"})
    disk.write(run / "criteria.json", {"criteria": [{"id": "C1", "says": "s"}]})
    recorded(run, 1, [scored(8)])
    proof = {"criterion": "C2", "whole": True, "alone": False}
    recorded(run, 2, [scored(9)], guard=proof)
    [found] = report.fixes(tmp_path)
    assert [r["guard"] for r in found["recent"]] == [None, proof]


def test_no_fix_runs_says_so(tmp_path: Path):
    assert report.fixes(tmp_path) == []
    assert report.summary([]) == "no fix runs"


def test_rounds_that_judged_the_same_change_share_its_digest(tmp_path: Path):
    run = tmp_path / "runs/fix/a-b-pr1/0001"
    disk.write(run / "request.json", {"repo": "a/b", "number": 1, "id": "7"})
    for number, patch in ((1, "diff A"), (2, "diff B"), (3, "diff A"), (4, "")):
        recorded(run, number, [scored(9)])
        (run / "rounds" / f"{number:02d}" / "patch.diff").write_text(patch)
    [found] = report.fixes(tmp_path, recent=4)
    changes = [r["change"] for r in found["recent"]]
    assert changes[0] == changes[2] != changes[1] and changes[3] is None
    assert len(changes[0]) == 16


def test_every_recorded_request_shows_what_it_did_on_github(tmp_path: Path):
    folder = tmp_path / "runs/fix/a-b-pr1"
    for run, id in (("0001", "7"), ("0002", "8"), ("0003", "9")):
        disk.write(folder / run / "request.json", {"repo": "a/b", "number": 1, "id": id})
        disk.write(folder / run / "outcome.json", {"decision": "would open a draft PR"})
    disk.write(tmp_path / "runs/fix/a-b-pr2/0004/request.json", {"repo": "a/b", "number": 2})
    failed = [{"name": "range-diff", "notes": ["exit code 1"]}]
    amended = {
        "state": "done",
        "action": "amend",
        "repo": "a/b",
        "number": 1,
        "pushed": "f" * 40,
        "pushed_at": "2026-11-24T13:05:39+00:00",
        "reply": {"path": "/x", "url": "https://github.com/a/b/pull/1#r1"},
        "checks": {"state": "failed", "failed": failed, "sent": "2026-11-24T17:00:38+00:00"},
    }
    opened = {"state": "planned", "action": "open", "repo": "a/b", "number": 1, "reply": {}}
    # The record names the runs where the home was when they ran.
    elsewhere = "/elsewhere/runs/fix/a-b-pr1"
    record = {
        "a/b#1:7": {"decision": "would open a draft PR", "run": f"{elsewhere}/0001"},
        "a/b#1:8": {"decision": "would open a draft PR", "run": f"{elsewhere}/0002"},
        "a/b#1:9": {"decision": "would open a draft PR", "run": f"{elsewhere}/0003"},
        "a/b#3:5": {"decision": "question", "run": "/gone/runs/fix/a-b-pr3/0000"},
    }
    record["a/b#1:8"]["live"] = amended
    record["a/b#1:9"]["live"] = opened
    disk.write(tmp_path / "state/fixes.json", record)
    found = report.fixes(tmp_path)
    assert [(item["key"], item["run"]) for item in found] == [
        (None, "0004"),
        ("a/b#1:9", "0003"),
        ("a/b#1:8", "0002"),
        ("a/b#1:7", "0001"),
        ("a/b#3:5", "0000"),
    ]
    assert found[3]["live"] is None and found[0]["live"] is None
    assert found[2]["live"] == {
        "state": "done",
        "reason": None,
        "action": "amend",
        "pushed": "f" * 40,
        "pushed_at": "2026-11-24T13:05:39+00:00",
        "pr": {"repo": "a/b", "number": 1, "url": None},
        "reply_url": "https://github.com/a/b/pull/1#r1",
        "checks": {"state": "failed", "failed": failed, "notice_sent": True},
    }
    # A draft not opened yet has no pull request, nor checks.
    assert found[1]["live"]["pr"] is None
    assert found[1]["live"]["checks"] == {"state": None, "failed": [], "notice_sent": False}
    gone = found[4]
    assert (gone["repo"], gone["number"], gone["request"], gone["state"]) == (
        "a/b",
        3,
        "5",
        "question",
    )
    assert "  live: amend done fffffff, checks failed" in report.summary(found)


def test_a_change_whose_push_was_denied_shows_it_went_in_the_reply(tmp_path: Path):
    run = tmp_path / "runs/fix/a-b-is4/0001"
    disk.write(run / "request.json", {"repo": "a/b", "number": 4, "id": "2"})
    disk.write(run / "outcome.json", {"decision": "would open a draft PR"})
    url = "https://github.com/a/b/issues/4#c1"
    delivered = {
        "state": "delivered",
        "action": "open",
        "repo": "a/b",
        "number": 4,
        "denied": "the bot's token may not write to the fork",
        "reply": {"path": "/x", "url": url},
    }
    record = {"a/b#4:2": {"decision": "would open a draft PR", "run": str(run), "live": delivered}}
    disk.write(tmp_path / "state/fixes.json", record)
    [found] = report.fixes(tmp_path)
    acting = found["live"]
    assert (acting["state"], acting["pr"], acting["reply_url"]) == ("delivered", None, url)
    assert "  live: open delivered: the bot's token may not write to the fork" in report.summary(
        [found]
    )


def mention(number: int, author: str, body: str, at: str) -> dict[str, Any]:
    return {
        "repo": "a/b",
        "number": number,
        "kind": "comment",
        "author": author,
        "at": at,
        "url": f"u{number}",
        "body": body,
        "read": False,
    }


def test_each_fix_mention_says_how_its_fix_stands(tmp_path: Path):
    items = {
        "a/b:comment:7": mention(1, "alice", "@bot fix\nthe typo", "2026-11-01T00:00:00Z"),
        "a/b:comment:8": mention(2, "alice", "@bot fix it", "2026-11-03T00:00:00Z"),
        "a/b:comment:9": mention(3, "mallory", "@bot fix it", "2026-11-02T00:00:00Z"),
        "a/b:comment:10": mention(
            4, "bob", "> @bot fix\n@bot   what  do you think?", "2026-11-04T00:00:00Z"
        ),
    }
    disk.write(tmp_path / "state/mentions.json", {"since": None, "items": items})
    run = tmp_path / "runs/fix/a-b-pr1/0001"
    disk.write(run / "request.json", {"repo": "a/b", "number": 1, "id": "7"})
    recorded(run, 1, [scored(6)])
    found = report.requests(tmp_path, "bot", {"alice", "bob"})
    assert [(m["number"], m["fix"] and m["fix"]["state"]) for m in found] == [
        (4, None),
        (2, report.WAITING),
        (3, report.UNTRUSTED),
        (1, report.RUNNING),
    ]
    assert found[0]["said"] == "@bot what do you think?"
    assert found[-1]["fix"]["rounds"] == 1
    assert "a/b#1 alice [fix running]: @bot fix" in report.mentioned(found)
    assert len(report.requests(tmp_path, "bot", set(), limit=2)) == 2
