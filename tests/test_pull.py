import json
from pathlib import Path

from oakagent.basis import disk, store
from oakagent.ledger import Ledger
from oakagent.review import defer, guard
from oakagent.runtimes import accepted, pull, reviewed


def test_a_pull_request_shows_its_findings_verdicts_and_stage_attempts(tmp_path: Path) -> None:
    run = tmp_path / "runs/acme-widget-pr1/r1"
    snapshot = {"repo": "acme/widget", "number": 1, "head": "a" * 40}
    disk.write(
        tmp_path / "state/state.json",
        {
            "reviewed": {
                "acme/widget#1": {
                    "snapshot": snapshot,
                    "status": "published",
                    "reviewed_at": "2026-11-23T00:00:00+00:00",
                    "run_dir": str(run),
                    "posted": 1,
                }
            },
        },
    )
    finding = {"id": "f1", "title": "Off by one", "body": "why", "path": "a.rs", "line": 3}
    disk.write(
        run / "final.json", {"post": [finding], "suppressed": [{"finding": "x", "reason": "moot"}]}
    )
    disk.write(run / "verify.json", {"verdicts": [{"id": "f1", "verdict": "confirm"}]})
    disk.write(run / "crosscheck.json", {"verdicts": [{"id": "f1", "verdict": "confirm"}]})
    disk.write(run / "triage.json", {"deep": True, "reason": "logic"})
    disk.write(run / "commits.json", [{}, {}])
    (run / "diff.patch").write_text("+a\n-b\n")
    tries = run / "stages/curator/attempt-1"
    disk.write(tries / "execution.json", {"model": "route-a", "name": "model-a"})
    disk.write(tries / "context-usage.json", {"input_tokens": 10, "output_tokens": 2, "steps": 4})
    checker = run / "stages/crosscheck"
    checker.mkdir(parents=True)
    usage = {"model-b": {"inputTokens": 5, "outputTokens": 1}}
    (checker / "claude.log").write_text(json.dumps({"modelUsage": usage}) + "\n")

    found = pull.view(tmp_path, "acme/widget", 1)

    done = found["review"]
    assert (done["status"], done["commits"], done["diff_lines"], done["deep"]) == (
        "published",
        2,
        2,
        True,
    )
    [posted] = done["posted"]
    assert (posted["title"], posted["verify"], posted["crosscheck"]) == (
        "Off by one",
        "confirm",
        "confirm",
    )
    assert done["set_aside"] == [{"finding": "x", "why": "moot"}]
    assert done["verdicts"]["verify"] == {"confirm": 1}
    # Stages come in folder order.
    cross, curator = done["stages"]
    assert (curator["model"], curator["outcome"], curator["tokens"]) == (
        "model-a",
        "ok",
        {"input_tokens": 10, "output_tokens": 2},
    )
    assert (cross["attempt"], cross["model"], cross["tokens"]) == (
        "claude",
        "model-b",
        {"input_tokens": 5, "output_tokens": 1},
    )
    assert "diff" not in done and pull.view(tmp_path, "acme/widget", 1, diff=True)["review"]["diff"]
    assert found["ack"] is None and found["fixes"] == []
    assert "posted: Off by one (a.rs:3)" in pull.summary(found)


def test_a_pull_request_never_reviewed_says_so(tmp_path: Path) -> None:
    found = pull.view(tmp_path, "acme/widget", 9)
    assert found["review"] is None
    assert "not reviewed" in pull.summary(found)


def test_a_finding_the_deferral_posted_after_a_clean_review_is_posted(tmp_path: Path) -> None:
    run = tmp_path / "runs/acme-widget-pr2/r2"
    snapshot = {"repo": "acme/widget", "number": 2, "head": "b" * 40}
    entry = {"snapshot": snapshot, "status": "clean", "run_dir": str(run), "posted": 0}
    disk.write(tmp_path / "state/state.json", {"reviewed": {"acme/widget#2": entry}})
    disk.write(run / "final.json", {"post": [], "suppressed": [{"finding": "x", "reason": "r"}]})
    found = {"id": "d1", "title": "Doc overstates", "body": "why", "path": "a.rs", "line": 5}
    said = found | {"id": "d2", "title": "Said before"}
    disk.write(
        run / defer.RECORD,
        {
            "run": "live",
            "outcomes": [
                {"id": "d1", "outcome": defer.BLOCKING, "finding": found},
                {"id": "d2", "outcome": defer.BLOCKING, "finding": said},
                {"id": "d3", "outcome": defer.BLOCKING, "finding": found | {"id": "d3"}},
            ],
            "posts": {
                "d1": {"comment_id": 7, "url": "https://x/7"},
                "d2": {"comment_id": 3, "url": "https://x/3", "repeats": True},
                "d3": {"withheld": "leaks"},
            },
        },
    )

    view = pull.view(tmp_path, "acme/widget", 2)

    [posted] = view["review"]["posted"]
    assert (posted["title"], posted["deferred"], posted["url"]) == (
        "Doc overstates",
        True,
        "https://x/7",
    )
    assert "posted (deferred): Doc overstates (a.rs:5)" in pull.summary(view)
    assert reviewed.review(entry, None)["posted"] == 1


def test_the_changes_of_identity_show_what_an_acceptance_would_accept(tmp_path: Path) -> None:
    run = tmp_path / "runs/acme-widget-pr3/r3"
    snapshot = {"repo": "acme/widget", "number": 3, "head": "c" * 40, "base": "b" * 40}
    entry = {"snapshot": snapshot | {"base_ref": "main"}, "head_sha": "c" * 40, "status": "clean"}
    entry |= {"run_dir": str(run)}
    disk.write(tmp_path / "state/state.json", {"reviewed": {"acme/widget#3": entry}})
    hostile = "commit 1234567 by a\x1b[2J\u202e\n" + "x" * 900 + " is not signed"
    changes = (hostile, *(f"commit {n:07} by carol is not signed" for n in range(30)))
    guard.record(run, guard.Guard(identity=changes))

    found = pull.view(tmp_path, "acme/widget", 3)["review"]["identity"]

    assert all(line.isprintable() and len(line) <= accepted.LENGTH for line in found)
    assert found[0].startswith("commit 1234567 by a [2J x") and found[0].endswith("x is not signed")
    assert "\x1b" not in pull.summary(pull.view(tmp_path, "acme/widget", 3))
    assert found[1] == "commit 0000000 by carol is not signed"
    assert len(found) == accepted.SHOWN + 1 and found[-1] == "and 11 more changes"

    guard.record(run, guard.Guard(identity=changes, contained=True))
    assert pull.view(tmp_path, "acme/widget", 3)["review"]["identity"] == []

    guard.record(run, guard.Guard(identity=changes))
    done = accepted.accept(Ledger(store.Disk(tmp_path / "state")), "acme/widget#3")
    assert done["accepted"] == found
    assert pull.view(tmp_path, "acme/widget", 3)["review"]["identity"] == []
