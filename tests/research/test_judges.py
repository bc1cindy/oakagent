from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk, store
from oakagent.feedback import acceptance
from oakagent.research import judges

CONFIRMED = {
    "verdict": "confirm",
    "reason": "read the code",
    "artifact": "evidence/proof.txt",
    "checked_against_code": True,
    "as_written": {"supported": True, "reason": "as stated"},
    "relevance": {"reportable": True, "reason": "breaks callers"},
}
REFUTED = {"verdict": "dismiss", "reason": "the guard exists"}


def finding(id: str, samples: Sequence[int] = (1,)) -> dict[str, Any]:
    return {"id": id, "body": f"finding {id}", "samples": list(samples)}


def kept(*ids: str) -> dict[str, Any]:
    return {"post": [finding(i) for i in ids], "suppressed": []}


def verdicts(given: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    return {"verdicts": [{"id": i, **v} for i, v in given.items()]}


def recorded(runs: Path, name: str, *, number: int = 1, final: bool = True) -> Path:
    root = runs / f"org-repo-pr{number}" / name
    snapshot = {"repo": "org/repo", "number": number, "head": "a" * 40}
    disk.write(root / "manifest.json", {"snapshot": snapshot, "created_at": "x", "run_id": name})
    candidates = [finding("a", (1, 2)), finding("b"), finding("c", (1, 2)), finding("d", (2,))]
    disk.write(root / "candidates.json", {"post": candidates, "suppressed": []})
    disk.write(root / "curator.json", kept("a", "b", "c"))
    disk.write(root / "challenger.json", kept("a", "b"))
    disk.write(root / "verify.json", verdicts({"a": CONFIRMED, "b": REFUTED}))
    disk.write(root / "crosscheck.json", verdicts({"a": CONFIRMED}))
    if final:
        disk.write(root / "final.json", kept("a"))
    disk.write(root / "publication-attempt.json", {"comments": [finding("a")], "deferred": []})
    return root


def row(report: Mapping[str, Any], stage: str) -> Mapping[str, Any]:
    return next(r for r in report["stages"] if r["stage"] == stage)


def test_each_judge_counts_what_it_received_and_kept(tmp_path: Path) -> None:
    recorded(tmp_path, "r1")
    report = judges.report(tmp_path)
    assert report["level"] == 0.9
    counts = {r["stage"]: (r["received"], r["kept"]) for r in report["stages"]}
    assert counts == {
        "curator": (4, 3),
        "challenger": (3, 2),
        "quotes": (0, 0),
        "verifier": (2, 1),
        "crosscheck": (1, 1),
        "cap": (1, 1),
    }
    assert row(report, "curator")["pass_rate"] == 0.75
    assert row(report, "curator")["largest_pr_share"] == 1.0
    assert "| Largest PR |" in judges.table(report)


def test_the_quote_check_is_a_judge_where_it_ran(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    dropped = [{"id": "b", "cause": "unquoted"}]
    disk.write(root / "quotes.json", {"checked": ["a", "b"], "dropped": dropped})
    disk.write(root / "stages/verify/input/candidates.json", [finding("a")])
    disk.write(root / "verify.json", verdicts({"a": CONFIRMED}))
    report = judges.report(tmp_path)
    assert (row(report, "quotes")["received"], row(report, "quotes")["kept"]) == (2, 1)
    assert row(report, "verifier")["received"] == 1
    firsts = [(p["first"], p["second"]) for p in report["pairs"]]
    assert ("challenger", "quotes") in firsts and ("quotes", "verifier") in firsts


def test_consecutive_judges_show_where_they_part(tmp_path: Path) -> None:
    recorded(tmp_path, "r1")
    pairs = {(p["first"], p["second"]): p for p in judges.report(tmp_path)["pairs"]}
    assert pairs["curator", "challenger"] == {
        "first": "curator",
        "second": "challenger",
        "both_kept": 2,
        "second_dropped": 1,
        "first_dropped": 1,
    }
    assert pairs["challenger", "verifier"]["second_dropped"] == 1
    assert pairs["verifier", "crosscheck"]["both_kept"] == 1


def test_a_judge_that_did_not_run_leaves_the_chain(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    (root / "challenger.json").unlink()
    (root / "crosscheck.json").unlink()
    report = judges.report(tmp_path)
    assert row(report, "challenger")["runs"] == 0
    assert row(report, "verifier")["received"] == 3
    firsts = [(p["first"], p["second"]) for p in report["pairs"]]
    assert ("curator", "verifier") in firsts and ("verifier", "cap") in firsts


def test_samples_report_agreement(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    history = {"id": "h", "body": "rebase", "scope": "pr"}
    candidates = disk.read(root / "candidates.json")
    disk.write(root / "candidates.json", candidates | {"post": [*candidates["post"], history]})
    samples = judges.report(tmp_path)["samples"]
    assert (samples["several"], samples["one"], samples["none"]) == (2, 2, 1)
    assert samples["share_several"] == 0.5


def test_a_merge_or_a_cut_to_the_curator_s_budget_is_no_drop(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    curated = kept("a", "b")
    curated["suppressed"] = [
        {"id": "c", "finding": "c", "reason": "sixth", "cause": "over_budget"},
        {"id": "d", "finding": "d", "reason": "same as b", "merged_into": "b"},
    ]
    disk.write(root / "curator.json", curated)
    assert judges.judged(root)["curator"] == ({"a", "b"}, {"a", "b"})
    samples = judges.report(tmp_path)["samples"]
    assert (samples["several"], samples["one"]) == (3, 0)


def test_what_was_already_said_is_counted_apart_from_drops(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    curated = kept("a")
    cover = {"comment": 7, "quote": "said"}
    curated["suppressed"] = [
        {"id": "b", "finding": "b", "reason": "said", "covered_by": cover},
        {"id": "c", "finding": "c", "reason": "same as b", "merged_into": "b"},
        {"id": "d", "finding": "d", "reason": "wrong"},
    ]
    disk.write(root / "curator.json", curated)
    disk.write(root / "challenger.json", kept("a"))
    report = judges.report(tmp_path)
    assert judges.judged(root)["curator"] == ({"a", "d"}, {"a"})
    assert (row(report, "curator")["received"], row(report, "curator")["said"]) == (2, 2)
    assert "| Already said |" in judges.table(report)


def test_a_finding_another_run_posted_is_already_said(tmp_path: Path) -> None:
    def placed(id: str) -> dict[str, Any]:
        return finding(id) | {"path": "a.rs", "line": 1, "title": id}

    roots = [recorded(tmp_path, name) for name in ("r1", "r2")]
    for root in roots:
        disk.write(root / "candidates.json", {"post": [placed(i) for i in "abcd"]})
    disk.write(roots[0] / "final.json", {"post": [placed("a"), placed("d")]})
    report = judges.report(tmp_path)
    assert row(report, "curator")["said"] == 1
    assert judges.judged(roots[1], judges.posted(roots[0]))["curator"][0] == {"a", "b", "c"}
    assert judges.judged(roots[0], judges.posted(roots[1]))["curator"][0] == {"a", "b", "c", "d"}


def test_the_cap_drops_only_what_went_over_it(tmp_path: Path) -> None:
    root = recorded(tmp_path, "r1")
    over = {"id": "x", "finding": "x", "reason": "cap", "cause": "over_budget"}
    covered = {"id": "y", "finding": "y", "reason": "already posted or anchor covered"}
    disk.write(root / "publication.json", {"status": "capped", "suppressed": [covered, over]})
    cap = row(judges.report(tmp_path), "cap")
    assert (cap["received"], cap["kept"]) == (2, 1)


def test_unfinished_runs_are_left_out(tmp_path: Path) -> None:
    recorded(tmp_path, "r1", final=False)
    assert row(judges.report(tmp_path), "curator")["runs"] == 0


def test_intervals_count_pull_requests(tmp_path: Path) -> None:
    recorded(tmp_path, "r1")
    assert row(judges.report(tmp_path), "curator")["interval"] is None
    recorded(tmp_path, "r2", number=2)
    interval = row(judges.report(tmp_path), "curator")["interval"]
    assert interval is not None and interval[0] < 0.75 < interval[1]


def test_the_command_prints_and_keeps_the_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    disk.write(home / "config.json", stages.MINIMAL)
    recorded(home / "runs", "r1")
    assert cli.main(["--home", str(home), "research", "judge-rates"]) == 0
    out = capsys.readouterr().out
    assert "| Curator | 1 | 1 | 4 | 3 | 75.0% |" in out
    assert (home / "state/eval/judge-report.md").read_text() == out
    assert disk.read(home / "state/eval/judge-report.json")["stages"][0]["stage"] == "curator"


POSTED = {"id": "a", "path": "src/a.rs", "line": 3, "title": "Overflow", "body": "finding a"}


def posted(
    root: Path, held: store.Disk, entries: dict[str, dict[str, Any]], comments: Any = (POSTED,)
) -> None:
    disk.write(root / "publications/5.json", {"review_id": 5, "comments": list(comments)})
    disk.write(held.root / "eval/auto-labels.json", entries)


def comment(outcome: str, *, body: str = "**Overflow**\n\nfinding a", **settled: Any) -> Any:
    return {
        "review_id": 5,
        "path": "src/a.rs",
        "comment": {"body": body + "\n\n<sub>signature</sub>"},
        "category": "correctness",
        "settled": {"outcome": outcome, "final": True, "needs_reading": False} | settled,
    }


def outcome(report: Mapping[str, Any], stage: str) -> Mapping[str, Any]:
    return next(r for r in report["outcomes"]["stages"] if r["stage"] == stage)


def test_each_judge_s_kept_findings_are_followed_to_their_outcome(tmp_path: Path) -> None:
    root = recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    posted(root, held, {"org/repo#1:c10": comment("resolved", outcome_source="reader")})
    report = judges.report(tmp_path / "runs", held)
    for stage in set(judges.STAGES) - {"quotes"}:
        found = outcome(report, stage)
        assert (found["matched"], found["settled"], found["implemented"]) == (1, 1, 1)
        assert (found["implemented_share"], found["rejected_share"]) == (1.0, 0.0)
    assert "matched" in report["outcomes"]["meaning"]
    assert "| Curator | 1 | 0 | 0 | 1 | 1 | 0 | 0 |" in judges.table(report)
    entry = disk.read(held.root / "eval/auto-labels.json")["org/repo#1:c10"]
    human = {
        "outcome": "pushback",
        "category": "correctness",
        "actor": "human:alice",
        "rationale": "the reply explains",
        "human_reviewed": True,
        "source_revision": acceptance.revision(entry),
    }
    assert acceptance.annotate(held, {"entries": {"org/repo#1:c10": human}}) == 1
    found = outcome(judges.report(tmp_path / "runs", held), "curator")
    assert (found["implemented"], found["rejected"]) == (0, 1)


@pytest.mark.parametrize(
    ("entries", "comments", "twice", "left"),
    [
        ({"org/repo#1:c10": comment("resolved", body="another finding")}, None, False, "unmatched"),
        ({"org/repo#1:c10": comment("resolved") | {"review_id": 6}}, None, False, "unmatched"),
        (
            {"org/repo#1:c10": comment("resolved"), "org/repo#1:c11": comment("ignored")},
            None,
            False,
            "ambiguous",
        ),
        ({"org/repo#1:c10": comment("resolved")}, None, True, "ambiguous"),
        (
            {"org/repo#1:c10": comment("resolved")},
            [POSTED, POSTED | {"id": "z"}],
            False,
            "ambiguous",
        ),
    ],
)
def test_a_finding_matched_to_no_comment_or_to_two_is_left_out(
    tmp_path: Path, entries: dict[str, Any], comments: Any, twice: bool, left: str
) -> None:
    root = recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    posted(root, held, entries, comments or (POSTED,))
    if twice:
        disk.write(root / "publications/9.json", {"review_id": 9, "comments": [POSTED]})
    found = outcome(judges.report(tmp_path / "runs", held), "curator")
    assert (found["matched"], found[left]) == (0, 1)


def test_a_comment_still_waiting_is_matched_but_not_settled(tmp_path: Path) -> None:
    root = recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    posted(root, held, {"org/repo#1:c10": comment("no-signal", needs_reading=True)})
    found = outcome(judges.report(tmp_path / "runs", held), "curator")
    assert (found["matched"], found["settled"], found["implemented_share"]) == (1, 0, None)


def test_a_comment_closed_with_no_signal_is_in_no_share(tmp_path: Path) -> None:
    root = recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    posted(root, held, {"org/repo#1:c10": comment("no-signal")})
    found = outcome(judges.report(tmp_path / "runs", held), "curator")
    assert (found["matched"], found["settled"], found["implemented_share"]) == (1, 0, None)


def test_without_the_ledger_no_outcome_is_claimed(tmp_path: Path) -> None:
    recorded(tmp_path, "r1")
    report = judges.report(tmp_path)
    assert "outcomes" not in report
    assert "## What became of" not in judges.table(report)


def readings(
    held: store.Disk, verdicts: Mapping[str, Sequence[str]], prs: Sequence[int] = (1, 2, 3)
) -> None:
    found, sample = {}, {}
    for judge, given in verdicts.items():
        sample[judge] = [f"org/repo#{prs[n]}:r1:{judge}{n}" for n in range(len(given))]
        for key, verdict in zip(sample[judge], given, strict=True):
            found[key] = {"judge": judge, "verdict": verdict, "seed": 4}
            if verdict == "implemented":
                found[key]["crossed"] = {"verdict": "confirm"}
    found["org/repo#1:r0:old"] = {"judge": "curator", "verdict": "implemented", "seed": 1}
    eligible = {judge: 10 for judge in verdicts}
    disk.write(
        held.root / "eval/drop-readings.json",
        {"seed": 4, "per_judge": 3, "eligible": eligible, "sample": sample, "readings": found},
    )


def test_each_judge_s_dropped_findings_fixed_later_are_counted(tmp_path: Path) -> None:
    recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    readings(
        held,
        {
            "curator": ["implemented", "unchanged", "unclear"],
            "challenger": ["unrelated", "failed"],
        },
    )
    report = judges.report(tmp_path / "runs", held)
    rows = {r["stage"]: r for r in report["drops"]["stages"]}
    assert rows["curator"] | {"interval": None} == {
        "stage": "curator",
        "merged": 10,
        "sampled": 3,
        "unread": 0,
        "settled": 2,
        "fixed": 1,
        "fixed_share": 0.5,
        "prs": 2,
        "interval": None,
    }
    assert rows["curator"]["interval"][0] < 0.5 < rows["curator"]["interval"][1]
    assert (rows["challenger"]["settled"], rows["challenger"]["fixed_share"]) == (1, 0.0)
    assert rows["challenger"]["unread"] == 1
    assert (rows["crosscheck"]["sampled"], rows["crosscheck"]["interval"]) == (0, None)
    assert (report["drops"]["seed"], report["drops"]["per_judge"]) == (4, 3)
    shown = judges.table(report)
    assert "## What became of the dropped findings" in shown
    assert "| Curator | 10 | 3 | 0 | 2 | 1 | 50.0% | 2 |" in shown
    assert "another reason" in report["drops"]["meaning"]


def test_the_interval_of_dropped_findings_counts_pull_requests(tmp_path: Path) -> None:
    recorded(tmp_path / "runs", "r1")
    held = store.Disk(tmp_path / "state")
    readings(held, {"curator": ["implemented", "unchanged"]}, prs=(1, 1))
    rows = {r["stage"]: r for r in judges.report(tmp_path / "runs", held)["drops"]["stages"]}
    assert (rows["curator"]["settled"], rows["curator"]["interval"]) == (2, None)
    assert "pull request" in judges.DROPPED and "Jeffreys on the settled" not in judges.DROPPED
    assert "once per pull request" in judges.DROPPED


def test_without_readings_of_drops_no_section_is_shown(tmp_path: Path) -> None:
    recorded(tmp_path / "runs", "r1")
    report = judges.report(tmp_path / "runs", store.Disk(tmp_path / "state"))
    assert "drops" not in report
    assert "dropped findings" not in judges.table(report)
