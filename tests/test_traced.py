import datetime as dt
import json
from pathlib import Path

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk, errors
from oakagent.runtimes import traced

RUN = "runs/acme-widget-pr5/r2"


def finding(id: str) -> dict:
    return {"id": id, "title": f"Title {id}", "body": "why", "path": "a.rs", "line": 3}


def confirmed(id: str) -> dict:
    return {
        "id": id,
        "verdict": "confirm",
        "reason": "seen",
        "as_written": {"supported": True, "reason": "holds"},
        "relevance": {"reportable": True, "reason": "breaks", "consequence": "a crash"},
    }


def opencode(*events: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


def tool(n: int, command: str = "ls", output: str = "out") -> dict:
    state = {"input": {"command": command}, "output": output, "time": {"start": n, "end": n + 400}}
    return {"type": "tool_use", "timestamp": n, "part": {"tool": "bash", "state": state}}


def reviewed(home: Path) -> Path:
    """Writes a run of acme/widget#5 that went through every step, and an older one that failed."""
    old = home / "runs/acme-widget-pr5/r1"
    disk.write(old / "manifest.json", {"created_at": "2026-11-01T00:00:00+00:00"})
    disk.write(old / "failure.json", {"error": "boom"})
    run = home / RUN
    snapshot = {"repo": "acme/widget", "number": 5, "head": "a" * 40}
    disk.write(
        run / "manifest.json",
        {"snapshot": snapshot, "recipe": "r" * 64, "created_at": "2026-11-02T00:00:00+00:00"},
    )
    ids = ["f1", "f2", "f3", "f4"]
    disk.write(run / "candidates.json", {"post": [finding(i) for i in ids], "suppressed": []})
    disk.write(run / "stages/curator/input/candidates.json", {"post": [finding(i) for i in ids]})
    disk.write(run / "curator.json", {"post": [finding(i) for i in ids[:3]], "suppressed": []})
    disk.write(run / "stages/verify/input/candidates.json", [finding(i) for i in ids[:3]])
    overclaimed = confirmed("f3") | {"as_written": {"supported": False, "reason": "too much"}}
    disk.write(run / "verify.json", {"verdicts": [confirmed("f1"), confirmed("f2"), overclaimed]})
    disk.write(run / "stages/crosscheck/input/candidates.json", [finding("f1"), finding("f2")])
    dismissed = {"id": "f2", "verdict": "dismiss", "reason": "wrong"}
    disk.write(run / "crosscheck.json", {"verdicts": [confirmed("f1"), dismissed]})
    disk.write(run / "stages/rewrite/input/candidates.json", [finding("f3")])
    disk.write(run / "verify-rewrite.json", {"verdicts": [confirmed("f3")]})
    disk.write(run / "crosscheck-rewrite-2.json", {"verdicts": [confirmed("f3")]})
    suppressed = {"id": "f2", "finding": "x" * 400, "reason": "wrong", "cause": "refuted"}
    disk.write(
        run / "final.json", {"post": [finding("f1"), finding("f3")], "suppressed": [suppressed]}
    )
    tries = run / "stages/curator/attempt-1"
    disk.write(tries / "execution.json", {"model": "route", "name": "model-a"})
    disk.write(
        tries / "context-usage.json",
        {"peak_fraction": 0.4, "input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 5},
    )
    disk.write(tries / "runtime-summary.json", {"last_step_reason": "stop"})
    (tries / "prompt.txt").write_text("p" * 3000)
    finished = {"type": "step_finish", "timestamp": 5000, "part": {"reason": "stop"}}
    text = {"type": "text", "timestamp": 4000, "part": {"text": "done " * 1000}}
    (tries / "agent.log").write_text(
        opencode(tool(1000, "cat a.rs", "o" * 3000), tool(2000, "x" * 400))
        + "{not json\n"
        + opencode(tool(3000, "ls"), text, finished)
    )
    egress = [
        {"kind": "key", "relayed": 3},
        {"kind": "connect", "target": "api:443", "allowed": True},
        {"kind": "connect", "target": "api:443", "allowed": True},
        {"kind": "connect", "target": "evil:80", "allowed": False, "reason": "refused"},
    ]
    (run / "stages/curator/attempt-1.egress.jsonl").write_text(opencode(*egress))
    failed = run / "stages/curator/attempt-2"
    failed.mkdir()
    (failed / "failure.txt").write_text("the provider timed out")
    usage = {"modelUsage": {"model-b": {"inputTokens": 7, "outputTokens": 3}}}
    (run / "stages/crosscheck/claude.log").write_text("starting\n" + json.dumps(usage) + "\n")
    return run


def test_runs_come_newest_first_with_what_each_posted(tmp_path: Path) -> None:
    reviewed(tmp_path)
    found = traced.listing(tmp_path, "acme/widget", 5, 10)["runs"]
    assert found == [
        {
            "run": RUN,
            "head": "a" * 40,
            "created_at": "2026-11-02T00:00:00+00:00",
            "posted": 2,
            "suppressed": 1,
            "failed": False,
            "stages": 4,
        },
        {
            "run": "runs/acme-widget-pr5/r1",
            "head": None,
            "created_at": "2026-11-01T00:00:00+00:00",
            "posted": None,
            "suppressed": None,
            "failed": True,
            "stages": 0,
        },
    ]
    assert [r["run"] for r in traced.listing(tmp_path, "acme/widget", 5, 1)["runs"]] == [RUN]
    assert traced.listing(tmp_path, "acme/widget", 6, 10) == {"runs": []}


def test_a_run_shows_each_step_its_attempts_and_the_result(tmp_path: Path) -> None:
    reviewed(tmp_path)
    found = traced.run(tmp_path, RUN)
    assert (found["repo"], found["number"], found["recipe"]) == ("acme/widget", 5, "r" * 64)
    assert found["chain"] == [
        {"step": "samples", "out": 4},
        {"step": "curator", "in": 4, "out": 3},
        {"step": "verify", "in": 3, "out": 2},
        {"step": "crosscheck", "in": 2, "out": 1},
        {"step": "rewrite", "in": 1, "out": 1},
        {"step": "final", "out": 2},
    ]
    stages = {s["stage"]: s["attempts"] for s in found["stages"]}
    first, second = stages["curator"]
    assert first == {
        "attempt": 1,
        "path": f"{RUN}/stages/curator/attempt-1",
        "outcome": "ok",
        "model": "model-a",
        "seconds": 4,
        "peak_fraction": 0.4,
        "tokens": 105,
        "last_step_reason": "stop",
        "failure": None,
        "tools": 3,
    }
    assert (second["outcome"], second["failure"], second["tools"]) == (
        "failed",
        "the provider timed out",
        None,
    )
    [checker] = stages["crosscheck"]
    assert (checker["path"], checker["model"], checker["tokens"], checker["outcome"]) == (
        f"{RUN}/stages/crosscheck",
        "model-b",
        10,
        "ok",
    )
    assert found["final"]["post"][0] == {"id": "f1", "title": "Title f1", "path": "a.rs", "line": 3}
    [aside] = found["final"]["suppressed"]
    assert len(aside["finding"]) == 300 and aside["cause"] == "refuted"


def test_each_finding_is_followed_to_where_it_was_posted_or_dropped(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    sampled = [
        finding(i) | {"samples": [1, 2] if i == "f1" else [2]} for i in ("f1", "f2", "f3", "f4")
    ]
    disk.write(run / "candidates.json", {"post": sampled, "suppressed": [{"finding": "trivial"}]})
    curated = {"id": "f4", "finding": "f4", "reason": "same as f1", "code": "duplicate"}
    disk.write(
        run / "curator.json",
        {"post": [finding(i) for i in ("f1", "f2", "f3")], "suppressed": [curated]},
    )
    flow = {f["id"]: f for f in traced.run(tmp_path, RUN)["flow"]}
    assert list(flow) == ["f1", "f2", "f3", "f4"]
    assert flow["f1"] == {
        "id": "f1",
        "title": "Title f1",
        "from": "samples",
        "samples": [1, 2],
        "reached": ["samples", "curator", "verify", "crosscheck", "final"],
        "posted": True,
        "dropped": None,
        "reworded": None,
        "outcome": traced.UNPUBLISHED,
    }
    assert (flow["f2"]["reached"], flow["f2"]["dropped"]) == (
        ["samples", "curator", "verify", "crosscheck"],
        {"step": "crosscheck", "cause": "refuted", "reason": "wrong"},
    )
    assert (flow["f3"]["reached"], flow["f3"]["posted"], flow["f3"]["dropped"]) == (
        ["samples", "curator", "verify", "rewrite", "final"],
        True,
        None,
    )
    assert flow["f3"]["reworded"] == {"at": "verify", "rechecked": ["verify", "crosscheck"]}
    assert flow["f4"]["dropped"] == {
        "step": "curator",
        "cause": "duplicate",
        "reason": "same as f1",
    }


def test_a_finding_keeps_the_samples_of_the_duplicates_merged_into_it(tmp_path: Path) -> None:
    run = tmp_path / RUN
    disk.write(
        run / "candidates.json",
        {"post": [finding("f1") | {"samples": [1]}, finding("f2") | {"samples": [2]}]},
    )
    merged = {"id": "f2", "reason": "same", "code": "duplicate", "merged_into": "f1"}
    disk.write(
        run / "curator.json",
        {"post": [finding("f1") | {"samples": [1, 2]}], "suppressed": [merged]},
    )
    assert [f["samples"] for f in traced.run(tmp_path, RUN)["flow"]] == [[1, 2], [2]]


def test_a_posted_finding_no_sample_made_comes_from_the_guard(tmp_path: Path) -> None:
    run = tmp_path / RUN
    disk.write(run / "candidates.json", {"post": [], "suppressed": []})
    disk.write(run / "final.json", {"post": [finding("g1")], "suppressed": []})
    assert traced.run(tmp_path, RUN)["flow"] == [
        {
            "id": "g1",
            "title": "Title g1",
            "from": "guard",
            "samples": [],
            "reached": ["final"],
            "posted": True,
            "dropped": None,
            "reworded": None,
            "outcome": traced.UNPUBLISHED,
        }
    ]


def test_a_run_without_candidates_has_no_flow(tmp_path: Path) -> None:
    disk.write(tmp_path / RUN / "manifest.json", {"created_at": "2026-11-02T00:00:00+00:00"})
    assert traced.run(tmp_path, RUN)["flow"] == []


def test_a_step_a_run_did_not_reach_is_left_out(tmp_path: Path) -> None:
    run = tmp_path / RUN
    disk.write(run / "candidates.json", {"post": [finding("f1")], "suppressed": []})
    disk.write(run / "curator.json", {"post": [], "suppressed": [{"finding": "f1"}]})
    disk.write(run / "final.json", {"post": [], "suppressed": [{"finding": "f1"}]})
    assert traced.run(tmp_path, RUN)["chain"] == [
        {"step": "samples", "out": 1},
        {"step": "curator", "in": None, "out": 0},
        {"step": "final", "out": 0},
    ]
    (run / "final.json").write_text("{cut")
    found = traced.run(tmp_path, RUN)
    assert found["final"] is None and found["chain"][-1]["step"] == "curator"


def test_an_attempt_keeps_its_last_tool_calls_and_skips_a_damaged_line(tmp_path: Path) -> None:
    reviewed(tmp_path)
    found = traced.attempt(tmp_path, f"{RUN}/stages/curator/attempt-1", 2)
    assert found["path"] == f"{RUN}/stages/curator/attempt-1"
    assert found["prompt"] == "p" * 2000 and found["truncated"]
    long, last = found["tools"]
    assert (long["tool"], len(long["input"]), long["seconds"]) == ("bash", 300, 0.4)
    assert long["at"] == "1970-01-01T00:00:02+00:00"
    assert last["input"] == "ls" and last["output"] == "out"
    [text] = found["text"]
    assert len(text) == 4000
    assert found["egress"] == [
        {"target": "api:443", "allowed": True},
        {"target": "evil:80", "allowed": False},
    ]
    every = traced.attempt(tmp_path, f"{RUN}/stages/curator/attempt-1", 200)
    assert not every["truncated"] and len(every["tools"]) == 3
    assert len(every["tools"][0]["output"]) == 2000


def test_a_checker_turn_shows_the_end_of_its_log(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    found = traced.attempt(tmp_path, str(run / "stages/crosscheck"), 200)
    assert found["path"] == f"{RUN}/stages/crosscheck"
    assert (found["prompt"], found["tools"], found["egress"]) == (None, [], [])
    assert found["text"][0].startswith("starting\n")


def test_the_text_forms_print_no_control_character(tmp_path: Path) -> None:
    reviewed(tmp_path)
    tries = tmp_path / RUN / "stages/curator/attempt-1"
    said = {"type": "text", "part": {"text": "red \x1b[31mtext\x1b[0m\n\x1b]0;title\x07done"}}
    (tries / "agent.log").write_text(opencode(tool(1000, "echo \x1b[2J"), said))
    (tries / "execution.json").write_text(json.dumps({"name": "model\x1b[1m"}))
    shown = traced.attempt_summary(traced.attempt(tmp_path, f"{RUN}/stages/curator/attempt-1", 9))
    shown += traced.run_summary(traced.run(tmp_path, RUN))
    assert not any(c in shown for c in "\x1b\x07")
    assert "red  [31mtext [0m\n ]0;title done" in shown


def test_a_path_outside_the_runs_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    run = reviewed(home)
    outside = tmp_path / "secret"
    outside.mkdir()
    (home / "runs/acme-widget-pr5/link").symlink_to(outside)
    (run / "stages/curator/attempt-1/agent.log").unlink()
    (run / "stages/curator/attempt-1/agent.log").symlink_to(outside / "agent.log")
    disk.write(outside / "agent.log", tool(1))
    for given in (
        "runs/../secret",
        f"{RUN}/../../../../secret",
        str(outside),
        "runs/acme-widget-pr5/link",
        "runs",
        "runs/missing",
    ):
        with pytest.raises(errors.Error, match="is not a folder inside"):
            traced.attempt(home, given, 200)
        with pytest.raises(errors.Error, match="is not a folder inside"):
            traced.run(home, given)
    # A log an agent replaced with a link is not followed.
    assert traced.attempt(home, f"{RUN}/stages/curator/attempt-1", 200)["tools"] == []
    assert traced.run(home, str(run))["run"] == RUN


def test_the_commands_print_their_json_and_refuse_an_escape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    disk.write(tmp_path / "config.json", stages.MINIMAL)
    reviewed(tmp_path)
    home = ["--home", str(tmp_path)]
    assert cli.main([*home, "runs", "acme/widget", "5", "--json", "--limit", "1"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and printed["runs"][0]["run"] == RUN
    assert cli.main([*home, "run", RUN, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["chain"][0] == {"step": "samples", "out": 4}
    attempt = f"{RUN}/stages/curator/attempt-1"
    assert cli.main([*home, "attempt", attempt, "--tools", "1", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)["tools"]) == 1
    assert cli.main([*home, "run", RUN]) == 0
    assert "curator: 4 -> 3" in capsys.readouterr().out
    assert cli.main([*home, "attempt", "runs/../.."]) == 1
    assert "is not a folder inside" in capsys.readouterr().err
    assert cli.main([*home, "flows", "--days", "36500", "--json"]) == 0
    flows = json.loads(capsys.readouterr().out)
    assert flows["schema_version"] == 1 and flows["runs"] == 1
    assert cli.main([*home, "flows", "--days", "36500"]) == 0
    assert capsys.readouterr().out.splitlines()[:4] == [
        "1 runs of acme/widget",
        "  samples: 4",
        "  curator: 4, dropped 1",
        "  verify: 3, dropped 0",
    ]


def labeled(home: Path, review: int, path: str, line: int, outcome: str) -> None:
    """Adds to the home's labels the outcome read of the comment at `path`:`line` of `review`."""
    labels = home / "state/eval/auto-labels.json"
    found = disk.read(labels, {})
    found[f"acme/widget#5:c{len(found)}"] = {
        "review_id": review,
        "path": path,
        "line": line,
        "outcome": outcome,
    }
    disk.write(labels, found)


def published(run: Path, review: int, *posted: dict) -> None:
    """Records that `review` posted a comment for each of `posted`."""
    disk.write(run / f"publications/{review}.json", {"review_id": review, "comments": list(posted)})


def test_a_posted_finding_carries_the_outcome_read_of_its_comment(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    published(run, 77, finding("f1"), finding("f3") | {"line": 9})
    labeled(tmp_path, 77, "a.rs", 3, "resolved")
    labeled(tmp_path, 78, "a.rs", 9, "pushback")
    flow = {f["id"]: f["outcome"] for f in traced.run(tmp_path, RUN)["flow"]}
    assert flow == {"f1": "resolved", "f2": None, "f3": traced.UNREAD, "f4": None}


def test_a_comment_posted_in_the_review_body_has_no_line_to_read(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    published(run, 77, finding("f1"), {"id": "f3", "body": "why", "scope": "review"})
    flow = {f["id"]: f["outcome"] for f in traced.run(tmp_path, RUN)["flow"]}
    assert (flow["f1"], flow["f3"]) == (traced.UNREAD, traced.BODY)


def test_a_finding_the_run_chose_but_never_published_says_so(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    published(run, 77, finding("f1"))
    flow = {f["id"]: f["outcome"] for f in traced.run(tmp_path, RUN)["flow"]}
    assert (flow["f1"], flow["f3"]) == (traced.UNREAD, traced.UNPUBLISHED)


def test_a_comment_whose_line_moved_carries_the_outcome_read_on_its_new_line(
    tmp_path: Path,
) -> None:
    run = reviewed(tmp_path)
    published(run, 77, finding("f1"), finding("f3") | {"line": 9})
    # A label holds the line the comment is on now: a push moved the first comment from 3 to 20
    # while the second stayed on 9.
    labeled(tmp_path, 77, "a.rs", 9, "ack")
    labeled(tmp_path, 77, "a.rs", 20, "resolved")
    flow = {f["id"]: f["outcome"] for f in traced.run(tmp_path, RUN)["flow"]}
    assert (flow["f1"], flow["f3"]) == ("resolved", "ack")


def ran(
    home: Path,
    name: str,
    head: str,
    created: str,
    *,
    repo: str = "acme/widget",
    kept: int = 2,
    recipe: str = "",
) -> Path:
    """Writes a run of `repo`#5 at `head` whose curator kept the first `kept` of three findings,
    dropping the rest as duplicates, and whose final result posted every kept one."""
    number = 5
    run = home / "runs" / f"{repo.replace('/', '-')}-pr{number}" / name
    snapshot = {"repo": repo, "number": number, "head": head}
    manifest = {"snapshot": snapshot, "created_at": created}
    disk.write(run / "manifest.json", manifest | ({"recipe": recipe} if recipe else {}))
    ids = [f"{name}-{i}" for i in range(3)]
    disk.write(run / "candidates.json", {"post": [finding(i) for i in ids], "suppressed": []})
    dropped = [{"id": i, "reason": "same", "code": "duplicate"} for i in ids[kept:]]
    curated = {"post": [finding(i) for i in ids[:kept]], "suppressed": dropped}
    disk.write(run / "curator.json", curated)
    disk.write(run / "final.json", {"post": [finding(i) for i in ids[:kept]], "suppressed": []})
    return run


SINCE = dt.datetime(2026, 11, 10, tzinfo=dt.UTC)


def test_flows_sum_the_runs_since_the_start(tmp_path: Path) -> None:
    ran(tmp_path, "r1", "a" * 40, "2026-11-01T00:00:00+00:00")
    ran(tmp_path, "r2", "b" * 40, "2026-11-11T00:00:00+00:00", kept=1)
    newest = ran(tmp_path, "r3", "b" * 40, "2026-11-12T00:00:00+00:00")
    ran(tmp_path, "r4", "c" * 40, "2026-11-13T00:00:00+00:00", repo="acme/gadget", kept=3)
    published(newest, 77, finding("r3-0"))
    labeled(tmp_path, 77, "a.rs", 3, "resolved")
    found = traced.flows(tmp_path, SINCE, None, 1)
    assert (found["runs"], found["repos"]) == (3, ["acme/gadget", "acme/widget"])
    assert found["order"] == ["samples", "curator", "final"]
    assert found["steps"] == [
        {"step": "samples", "reached": 9, "dropped": []},
        {
            "step": "curator",
            "reached": 9,
            "dropped": [
                {
                    "cause": "duplicate",
                    "count": 3,
                    "examples": [
                        {"run": "runs/acme-widget-pr5/r2", "id": "r2-1", "title": "Title r2-1"}
                    ],
                }
            ],
        },
        {
            "step": "final",
            "reached": 6,
            "dropped": [
                {
                    "cause": traced.UNPUBLISHED,
                    "count": 5,
                    "examples": [
                        {"run": "runs/acme-widget-pr5/r2", "id": "r2-0", "title": "Title r2-0"}
                    ],
                }
            ],
        },
    ]
    assert found["joined"] == 0
    assert found["posted"]["count"] == 1
    assert [(o["outcome"], o["count"]) for o in found["posted"]["outcomes"]] == [("resolved", 1)]


def test_an_open_pull_request_shows_what_its_answers_say_so_far() -> None:
    said = {"outcome": "no-signal", "settled": {"outcome": "pushback"}}
    assert traced.outcome(said) == "pushback"
    assert traced.outcome(said | {"outcome_src": "human"}) == "no-signal"
    assert traced.outcome(said | {"outcome": "stale-unanswered"}) == "stale-unanswered"
    assert traced.outcome({"outcome": "no-signal"}) == "no-signal"
    assert traced.outcome({}) is None


def test_a_finding_read_as_fixed_is_resolved_unless_a_person_objected() -> None:
    fixed = "<!-- oakagent:status -->\n**Fixed at `abc1234`**: `a.rs:3`.\n<!-- /oakagent:status -->"
    said = {"outcome": "no-signal", "comment": {"body": fixed}}
    assert traced.outcome(said) == traced.outcome(said | {"outcome": "ignored"}) == "resolved"
    assert traced.outcome(said | {"outcome": "pushback"}) == "pushback"
    assert traced.outcome(said | {"outcome_src": "human"}) == "no-signal"
    assert traced.outcome(said | {"comment": {"body": f"quoted {fixed}"}}) == "no-signal"


def deferred(run: Path, id: str, comment: int, place: str = "discussion_r") -> None:
    """Records that the harness posted the dropped finding `id` on its own afterwards."""
    url = f"https://github.com/acme/widget/pull/5#{place}{comment}"
    outcomes = [{"id": id, "outcome": "blocking", "finding": finding(id)}]
    posts = {id: {"comment_id": comment, "url": url}}
    disk.write(run / "defer.json", {"run": "live", "outcomes": outcomes, "posts": posts})


def commented(home: Path, comment: int, at: str, *, review: int, **label: object) -> None:
    """Adds to the home's labels one of the comment `comment`, posted at `at`."""
    labels = home / "state/eval/auto-labels.json"
    entry = {"review_id": review, "comment": {"created_at": at}} | label
    disk.write(labels, disk.read(labels, {}) | {f"acme/widget#5:c{comment}": entry})


def test_a_dropped_finding_posted_on_its_own_counts_as_posted_too(tmp_path: Path) -> None:
    run = ran(tmp_path, "r1", "a" * 40, "2026-11-11T00:00:00+00:00")
    deferred(run, "r1-2", 501)
    commented(tmp_path, 501, "2026-11-11T01:00:00Z", review=90, outcome="ack")
    found = traced.flows(tmp_path, SINCE, None, 0)
    assert (found["later"], found["apart"], found["steps"][1]["dropped"][0]["count"]) == (1, 0, 1)
    assert found["posted"]["outcomes"] == [{"outcome": "ack", "count": 1, "examples": []}]
    deferred(run, "r1-2", 502, "issuecomment-")
    found = traced.flows(tmp_path, SINCE, None, 0)
    assert [o["outcome"] for o in found["posted"]["outcomes"]] == [traced.BODY]


def test_a_finding_a_judge_kept_when_asked_again_counts_as_posted(tmp_path: Path) -> None:
    run = reviewed(tmp_path)
    final = disk.read(run / "final.json")
    disk.write(run / "final.json", final | {"post": [*final["post"], finding("f2")]})
    disk.write(run / "verify-again.json", {"verdicts": [confirmed("f2")]})
    disk.write(run / "crosscheck-again.json", {"verdicts": [confirmed("f2")]})
    [trail] = [f for f in traced.flow(run) if f["id"] == "f2"]
    assert (trail["posted"], trail["dropped"]) == (True, None)
    assert trail["reached"] == ["samples", "curator", "verify", "crosscheck", "final"]


def test_flows_count_apart_the_comments_of_no_run_they_sum(tmp_path: Path) -> None:
    run = ran(tmp_path, "r1", "a" * 40, "2026-11-11T00:00:00+00:00")
    published(run, 77, finding("r1-0"))
    commented(tmp_path, 501, "2026-11-11T01:00:00Z", review=77)
    commented(tmp_path, 502, "2026-11-11T01:00:00Z", review=78)
    commented(tmp_path, 503, "2026-11-09T01:00:00Z", review=79)
    assert traced.flows(tmp_path, SINCE, None, 0)["apart"] == 1
    assert traced.flows(tmp_path, SINCE, "acme/gadget", 0)["apart"] == 0


def test_flows_keep_to_one_repository_when_asked(tmp_path: Path) -> None:
    ran(tmp_path, "r1", "a" * 40, "2026-11-11T00:00:00+00:00")
    ran(tmp_path, "r2", "c" * 40, "2026-11-12T00:00:00+00:00", repo="acme/gadget")
    found = traced.flows(tmp_path, SINCE, "acme/gadget", 3)
    assert (found["runs"], found["repos"]) == (1, ["acme/gadget"])


def test_a_drop_with_no_cause_is_counted_as_unstated(tmp_path: Path) -> None:
    run = ran(tmp_path, "r1", "a" * 40, "2026-11-11T00:00:00+00:00")
    curated = disk.read(run / "curator.json")
    curated["suppressed"] = [{"id": "r1-2", "reason": "no"}]
    disk.write(run / "curator.json", curated)
    [_, curator, _] = traced.flows(tmp_path, SINCE, None, 0)["steps"]
    assert curator["dropped"] == [{"cause": "unstated", "count": 1, "examples": []}]


def test_flows_count_each_recipe_apart_the_earliest_first(tmp_path: Path) -> None:
    old, new = "1" * 64, "2" * 64
    ran(tmp_path, "r1", "a" * 40, "2026-11-11T00:00:00+00:00", recipe=old, kept=1)
    ran(tmp_path, "r2", "b" * 40, "2026-11-12T00:00:00+00:00", recipe=new)
    carried = ran(tmp_path, "r3", "c" * 40, "2026-11-13T00:00:00+00:00", recipe=new, kept=3)
    published(carried, 77, finding("r3-0"))
    ran(tmp_path, "r4", "d" * 40, "2026-11-14T00:00:00+00:00")
    found = traced.flows(tmp_path, SINCE, None, 0)
    assert found["recipes"] == [
        {
            "recipe": old[:12],
            "since": "2026-11-11T00:00:00+00:00",
            "runs": 1,
            "reached": {"samples": 3, "curator": 3, "final": 1},
            "dropped_at": {"curator": 2, "final": 1},
            "posted": 0,
        },
        {
            "recipe": new[:12],
            "since": "2026-11-12T00:00:00+00:00",
            "runs": 2,
            "reached": {"samples": 6, "curator": 6, "final": 5},
            "dropped_at": {"curator": 1, "final": 4},
            "posted": 1,
        },
    ]
