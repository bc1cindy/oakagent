from typing import Any, cast

import pytest

from oakagent.basis import github
from oakagent.research import merged

KEY = "acme/widget#1:c1"
IMPLEMENTED = {
    "verdict": "implemented",
    "reason": "the product is checked now",
    "evidence": "src/a.rs:2",
    "quote": "let total = price.checked_mul(count)?;",
}
CONFIRMED = {"verdict": "confirm", "reason": "the product is checked", "by": "codex"}


def entry(**settled: Any) -> dict[str, Any]:
    return {
        "comment_id": 1,
        "path": "src/a.rs",
        "line": 2,
        "settled": {
            "outcome": "resolved",
            "merged": True,
            "final": True,
            "head": "h",
            "how": "the final head does what the comment asked",
            "signals": {"line_changed": True},
            "outcome_source": "reader",
            "reader": IMPLEMENTED | {"crossed": CONFIRMED},
        }
        | settled,
    }


def test_an_implemented_reading_another_model_confirmed_is_a_confirmed_defect() -> None:
    found = merged.classify(entry(), landed=True)
    assert found == {
        "class": "confirmed",
        "reason": "implemented at the final head, confirmed by codex",
        "head": "h",
        "evidence": "src/a.rs:2",
        "quote": "let total = price.checked_mul(count)?;",
    }


@pytest.mark.parametrize(
    ("settled", "landed", "reason"),
    [
        ({}, False, "the merge is not on the default branch"),
        ({"reader": IMPLEMENTED}, True, "one model's reading, never cross-checked"),
        (
            {
                "outcome": "no-signal",
                "reader": {
                    "verdict": "unclear",
                    "reason": "another model did not confirm it: renamed",
                    "read": IMPLEMENTED,
                    "crossed": CONFIRMED | {"verdict": "dismiss"},
                },
            },
            True,
            "the two models disagree",
        ),
        ({"signals": {"line_changed": False}}, True, "the commented line did not change"),
        (
            {
                "outcome": "no-signal",
                "reader": None,
                "how": "the commented line is no longer in the file",
            },
            True,
            "no reading: the commented line is no longer in the file",
        ),
    ],
)
def test_anything_short_of_both_models_and_a_landed_change_is_undecided(
    settled: dict[str, Any], landed: bool, reason: str
) -> None:
    found = merged.classify(entry(**settled), landed=landed)
    assert (found["class"], found["reason"]) == ("undecided", reason)


def test_a_rejection_quoted_from_a_reply_with_the_line_unchanged_is_rejected() -> None:
    rejected = {
        "verdict": "rejected",
        "reason": "bounded",
        "quote": "count is at most ten",
        "reply": 7,
        "by": "bob",
    }
    found = merged.classify(
        entry(outcome="pushback", reader=rejected, signals={"line_changed": False}), landed=True
    )
    assert found == {
        "class": "rejected",
        "reason": "a reply by bob rejects it and the line did not change",
        "head": "h",
        "quote": "count is at most ten",
    }
    changed = merged.classify(entry(outcome="pushback", reader=rejected), landed=True)
    assert (changed["class"], changed["reason"]) == (
        "undecided",
        "rejected in words, but the commented line changed",
    )


def test_an_open_or_closed_pull_request_is_left_out() -> None:
    assert merged.classify(entry(final=False), landed=True) is None
    assert merged.classify(entry(merged=False), landed=None) is None


class Forge:
    """A repository whose default branch is main: pull request 1 merged into main, 2 into a
    stacked branch later merged into main, 3 into a branch never merged."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def get(self, path: str) -> Any:
        self.asked.append(path)
        pulls = {
            "1": {"merged": True, "merge_commit_sha": "m1", "base": {"ref": "main"}},
            "2": {"merged": True, "merge_commit_sha": "m2", "base": {"ref": "stack"}},
            "3": {"merged": True, "merge_commit_sha": "m3", "base": {"ref": "dead"}},
        }
        if path == "/repos/acme/widget":
            return {"default_branch": "main"}
        if path.startswith("/repos/acme/widget/pulls/"):
            return pulls[path.rsplit("/", 1)[1]]
        if path.startswith("/repos/acme/widget/compare/main...m"):
            return {"status": "behind" if path.endswith("m2") else "diverged"}
        raise github.APIError("not found", status=404)


def test_a_merge_lands_when_it_reached_the_default_branch() -> None:
    forge = Forge()
    landed = merged.Landing(cast(Any, forge))
    assert landed("acme/widget", 1) is True
    assert landed("acme/widget", 2) is True
    assert landed("acme/widget", 3) is False
    assert landed("acme/widget", 1) is True
    assert forge.asked.count("/repos/acme/widget") == 1
    assert forge.asked.count("/repos/acme/widget/pulls/1") == 1
    assert "/repos/acme/widget/compare/main...m1" not in forge.asked


def test_the_report_counts_each_class_and_keeps_each_label_by_its_key() -> None:
    labels = {
        KEY: entry(),
        "acme/widget#3:c2": entry(),
        "acme/widget#1:c3": entry(final=False),
        "acme/widget#1::_thread": {"kind": "thread"},
    }
    found = merged.report(labels, merged.Landing(cast(Any, Forge())))
    assert found["counts"] == {"confirmed": 1, "rejected": 0, "undecided": 1}
    assert found["labels"][KEY]["class"] == "confirmed"
    assert found["labels"]["acme/widget#3:c2"]["reason"] == "the merge is not on the default branch"
    assert set(found["labels"]) == {KEY, "acme/widget#3:c2"}
