from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors, stats, store
from oakagent.feedback import acceptance

KEY = "acme/widget#1:c1"


class Labels:
    def __init__(self, root: Path) -> None:
        self.store = store.Disk(root / "state")
        self.entry: dict[str, Any] = {
            "comment": {"body": "claim"},
            "category": "correctness",
            "outcome": "ack",
        }
        self.save()

    def save(self, value: dict[str, Any] | None = None) -> None:
        disk.write(self.store.root / "eval/auto-labels.json", value or {KEY: self.entry})

    def submission(self) -> dict[str, Any]:
        return {
            "entries": {
                KEY: {
                    "outcome": "ack",
                    "category": "correctness",
                    "actor": "human:alice",
                    "rationale": "read the reply",
                    "human_reviewed": True,
                    "source_revision": acceptance.revision(self.entry),
                }
            }
        }


@pytest.fixture
def labels(tmp_path: Path) -> Labels:
    return Labels(tmp_path)


def test_human_annotation_stales_on_changed_discussion(labels: Labels) -> None:
    acceptance.annotate(labels.store, labels.submission())
    assert acceptance.acceptance_report(labels.store)["groups"][0]["decided"] == 1
    labels.entry["replies"] = [{"body": "actually that was wrong"}]
    labels.save()
    report = acceptance.acceptance_report(labels.store)
    assert report["level"] == 0.9
    assert report["comments"][0]["status"] == "stale"
    assert report["groups"][0]["decided"] == 0
    saved = disk.read(labels.store.root / "eval/annotations.json")["entries"][KEY]
    assert saved["outcome"] == "ack"
    assert saved["origin"] == "human" and saved["history"] == []


def test_no_signal_is_not_negative_and_stale_submission_rejected(labels: Labels) -> None:
    value = labels.submission()
    value["entries"][KEY]["outcome"] = "no-signal"
    acceptance.annotate(labels.store, value)
    assert acceptance.acceptance_report(labels.store)["groups"][0]["acceptance"] is None
    value["entries"][KEY]["source_revision"] = "old"
    with pytest.raises(errors.Error):
        acceptance.annotate(labels.store, value)


def test_the_report_is_kept_as_json_and_a_table(labels: Labels) -> None:
    acceptance.annotate(labels.store, labels.submission())
    acceptance.acceptance_report(labels.store)
    assert disk.read(labels.store.root / "eval/acceptance-report.json")["groups"]
    table = (labels.store.root / "eval/acceptance-report.md").read_text()
    assert "| acme/widget | correctness | 1 | 1 | 100.0% | 0 | - |" in table
    acceptance.acceptance_report(labels.store, persist=False)


def test_template_entries_are_skipped_until_a_human_fills_them(labels: Labels) -> None:
    entry = {
        "comment": {"body": "claim", "url": "u"},
        "category": "correctness",
        "observed_outcome": "no-signal",
    }
    labels.save({KEY: entry})
    template = acceptance.annotation_template(labels.store)
    assert template["entries"][KEY]["source_revision"] == acceptance.revision(entry)
    assert acceptance.annotate(labels.store, template) == 0
    template["entries"][KEY].update(
        outcome="ack", actor="human:alice", rationale="author fixed it", human_reviewed=True
    )
    assert acceptance.annotate(labels.store, template) == 1
    assert KEY not in acceptance.annotation_template(labels.store)["entries"]


def test_github_outcomes_decide_where_no_human_read_the_comment(labels: Labels) -> None:
    def entry(body: str, outcome: str) -> dict[str, Any]:
        settled = {"outcome": outcome, "merged": True, "final": True, "needs_reading": False}
        return {
            "comment": {"body": body},
            "path": "a.rs",
            "category": "correctness",
            "replies": [],
            "settled": settled,
        }

    labels.save(
        {
            "acme/widget#1:c1": entry("this  overflows", "resolved"),
            "acme/widget#1:c2": entry("wrong name", "pushback"),
            "acme/widget#1:c3": entry("unanswered", "no-signal"),
        }
    )
    [group] = acceptance.acceptance_report(labels.store)["groups"]
    assert (group["positive"], group["decided"], group["github_decided"]) == (1, 2, 2)
    assert sorted(group["source_keys"]) == ["acme/widget#1:c1", "acme/widget#1:c2"]
    assert (
        group["human_decided"],
        group["human_acceptance"],
        group["github_positive"],
        group["github_acceptance"],
    ) == (0, None, 1, 0.5)


def test_an_annotation_needs_an_entries_object(labels: Labels) -> None:
    with pytest.raises(errors.Error, match="entries"):
        acceptance.annotate(labels.store, [])
    value = labels.submission()
    del value["entries"][KEY]["rationale"]
    with pytest.raises(errors.Error, match="rationale"):
        acceptance.annotate(labels.store, value)


def settled(body: str, outcome: str, *, final: bool) -> dict[str, Any]:
    return {
        "comment": {"body": body},
        "path": "a.rs",
        "category": "correctness",
        "replies": [],
        "settled": {"outcome": outcome, "merged": final, "final": final, "needs_reading": False},
    }


def test_an_open_pull_request_does_not_decide(labels: Labels) -> None:
    labels.save({KEY: settled("claim", "ack", final=False)})
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    assert (group["github_decided"], group["provisional"]) == (0, 1)


def test_it_counts_once_the_pull_request_merges(labels: Labels) -> None:
    labels.save({KEY: settled("claim", "ack", final=True)})
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    assert (group["github_decided"], group["provisional"]) == (1, 0)


def test_excluded_pull_requests_are_left_out(labels: Labels) -> None:
    labels.save({KEY: settled("claim", "ack", final=True)})
    report = acceptance.acceptance_report(labels.store, persist=False, exclude=["acme/widget#1"])
    assert (report["groups"], report["excluded"]) == ([], 1)


def test_one_pull_request_gives_no_interval(labels: Labels) -> None:
    labels.save({f"acme/widget#1:c{c}": settled("claim", "ack", final=True) for c in range(12)})
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    assert (group["prs"], group["acceptance_interval"], group["settled_interval"]) == (
        1,
        None,
        None,
    )


def test_intervals_count_whole_pull_requests(labels: Labels) -> None:
    outcomes = {1: ["ack", "ack", "pushback"], 2: ["resolved"], 3: ["pushback", "ack"]}
    labels.save(
        {
            f"acme/widget#{pr}:c{c}": settled("claim", outcome, final=True)
            for pr, items in outcomes.items()
            for c, outcome in enumerate(items)
        }
    )
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    by_pr = {"acme/widget#1": [2, 3], "acme/widget#2": [1, 1], "acme/widget#3": [1, 2]}
    assert group["by_pr"] == by_pr
    assert (group["prs"], group["largest_pr_share"]) == (3, 0.5)
    assert group["acceptance_interval"] == stats.clustered([tuple(v) for v in by_pr.values()])


def test_settled_acceptance_does_not_claim_changed_lines() -> None:
    assert "changed or agreed" not in acceptance.MEANING
    assert "changed lines not read yet wait for a reading" in acceptance.MEANING


def test_reader_outcomes_are_counted_apart_and_a_person_still_decides(labels: Labels) -> None:
    def read(outcome: str) -> dict[str, Any]:
        entry = settled("claim", outcome, final=True)
        entry["settled"]["outcome_source"] = "reader"
        return entry

    labels.entry = read("pushback")
    labels.save(
        {
            KEY: labels.entry,
            "acme/widget#1:c2": read("resolved"),
            "acme/widget#1:c3": read("ignored"),
            "acme/widget#1:c4": settled("claim", "ack", final=True),
        }
    )
    assert acceptance.annotate(labels.store, labels.submission()) == 1
    report = acceptance.acceptance_report(labels.store)
    [group] = report["groups"]
    assert (group["reader_decided"], group["reader_positive"], group["reader_acceptance"]) == (
        1,
        1,
        1.0,
    )
    assert (group["human_decided"], group["github_decided"], group["decided"]) == (1, 1, 3)
    assert group["settled"] == 4
    sources = {r["key"]: r["outcome_source"] for r in report["comments"]}
    assert sources["acme/widget#1:c2"] == "reader"
    assert "| Reader decided | Reader acceptance |" in acceptance.COLUMNS


def test_settled_figures_name_their_pull_requests(labels: Labels) -> None:
    labels.save({f"acme/widget#{pr}:c1": settled("claim", "ack", final=True) for pr in (1, 2)})
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    assert group["settled_prs"] == 2


def test_decided_comments_are_counted_by_the_week_they_were_posted(labels: Labels) -> None:
    def posted(at: str | None, pr: int, outcome: str) -> dict[str, Any]:
        entry = settled("claim", outcome, final=True)
        return entry | {"comment": {"body": "claim", "created_at": at}}

    labels.save(
        {
            "acme/widget#1:c1": posted("2026-11-16T10:00:00Z", 1, "ack"),
            "acme/widget#2:c2": posted("2026-11-18T10:00:00Z", 2, "pushback"),
            "acme/widget#3:c3": posted("2026-11-23T10:00:00Z", 3, "ack"),
            "acme/widget#3:c4": posted(None, 3, "ack"),
        }
    )
    [group] = acceptance.acceptance_report(labels.store, persist=False)["groups"]
    assert list(group["weeks"]) == ["2026-W47", "2026-W48"]
    earlier, later = group["weeks"]["2026-W47"], group["weeks"]["2026-W48"]
    assert (earlier["positive"], earlier["decided"], earlier["prs"]) == (1, 2, 2)
    assert earlier["interval"] == stats.clustered([(1, 1), (0, 1)])
    assert (later["decided"], later["interval"]) == (1, None)
    assert group["decided"] == 4 and "by_week" not in group
