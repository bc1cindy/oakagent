import datetime as dt
import json
from pathlib import Path

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk
from oakagent.runtimes import history


def label(
    home: Path,
    key: str,
    created: str,
    outcome: str | None,
    path: str = "src/a.rs",
    at: tuple[int, int] = (0, 0),
) -> None:
    """Adds the label of the comment `key` on `path`, posted at `created`, with `outcome`; `at` is
    the review and line it was posted in."""
    labels = home / "state/eval/auto-labels.json"
    found = disk.read(labels, {})
    found[key] = {
        "comment": {"created_at": created},
        "path": path,
        "outcome": outcome,
        "review_id": at[0],
        "line": at[1],
    }
    disk.write(labels, found)


def published(home: Path, repo: str, review: int, at: str, lines: list[tuple[str, int]]) -> None:
    """Writes the publication of review `review` on `repo` at `at`, a comment on each of `lines`."""
    disk.write(
        home / f"runs/{repo.replace('/', '-')}-pr1/r{review}/publications/{review}.json",
        {
            "snapshot": {"repo": repo, "number": 1},
            "review_id": review,
            "at": at,
            "comments": [{"id": f"f{n}", "path": p, "line": n} for p, n in lines],
        },
    )


def ran(home: Path, name: str, recipe: str, created: str) -> None:
    """Writes the manifest of a run under `recipe` begun at `created`."""
    disk.write(home / f"runs/{name}/manifest.json", {"recipe": recipe, "created_at": created})


def test_each_week_counts_the_comments_posted_and_their_outcomes(tmp_path: Path) -> None:
    label(tmp_path, "acme/widget#1:c1", "2026-11-10T08:00:00Z", "resolved")
    label(tmp_path, "acme/widget#1:c2", "2026-11-15T23:00:00Z", "pushback")
    label(tmp_path, "acme/gadget#2:c3", "2026-11-16T00:00:00Z", None)
    label(tmp_path, "acme/gadget#2:c4", "2026-11-24T09:00:00Z", "resolved")
    # A thread's label and a review's are not comments the bot posted on a line.
    label(tmp_path, "acme/widget#1::_thread", "2026-11-10T08:00:00Z", "resolved")
    label(tmp_path, "acme/widget#1:r9", "2026-11-10T08:00:00Z", "resolved")
    found = history.history(tmp_path, None, dt.datetime(2027, 1, 1, tzinfo=dt.UTC))
    assert found["repos"] == ["acme/gadget", "acme/widget"]
    assert found["weeks"] == [
        {
            "week": "2026-11-09",
            "posted": 2,
            "outcomes": {"pushback": 1, "resolved": 1},
            "young": False,
        },
        {"week": "2026-11-16", "posted": 1, "outcomes": {history.UNREAD: 1}, "young": False},
        {"week": "2026-11-23", "posted": 1, "outcomes": {"resolved": 1}, "young": False},
    ]
    assert history.history(tmp_path, "acme/gadget")["weeks"][0]["week"] == "2026-11-16"


def test_a_week_with_no_comment_between_two_is_kept_empty(tmp_path: Path) -> None:
    label(tmp_path, "acme/widget#1:c1", "2026-11-02T08:00:00Z", "resolved")
    label(tmp_path, "acme/widget#1:c2", "2026-11-17T08:00:00Z", "resolved")
    weeks = history.history(tmp_path, None)["weeks"]
    assert [(w["week"], w["posted"]) for w in weeks] == [
        ("2026-11-02", 1),
        ("2026-11-09", 0),
        ("2026-11-16", 1),
    ]


def test_each_recipe_is_dated_by_the_first_run_under_it(tmp_path: Path) -> None:
    ran(tmp_path, "acme-widget-pr1/r1", "a" * 64, "2026-11-01T00:00:00+00:00")
    ran(tmp_path, "acme-widget-pr1/r2", "b" * 64, "2026-11-09T00:00:00+00:00")
    ran(tmp_path, "acme-widget-pr2/r1", "a" * 64, "2026-11-12T00:00:00+00:00")
    ran(tmp_path, "acme-widget-pr2/r2", "b" * 64, "2026-11-05T00:00:00+00:00")
    assert history.history(tmp_path, None)["recipes"] == [
        {"recipe": "a" * 12, "since": "2026-11-01T00:00:00+00:00"},
        {"recipe": "b" * 12, "since": "2026-11-05T00:00:00+00:00"},
    ]


def test_the_command_prints_the_history(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    disk.write(tmp_path / "config.json", stages.MINIMAL)
    label(tmp_path, "acme/widget#1:c1", "2026-11-10T08:00:00Z", "resolved")
    home = ["--home", str(tmp_path)]
    assert cli.main([*home, "history", "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema_version"] == 1 and printed["weeks"][0]["posted"] == 1
    assert cli.main([*home, "history", "--repo", "acme/widget"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "2026-11-09: 1 posted (resolved 1)",
        "not checked against GitHub yet",
    ]


def test_each_area_counts_the_outcomes_of_the_comments_on_its_files(tmp_path: Path) -> None:
    at = "2026-11-10T08:00:00Z"
    label(tmp_path, "acme/widget#1:c1", at, "resolved", "crates/net/src/a.rs")
    label(tmp_path, "acme/widget#1:c2", at, "pushback", "crates/net/b.rs")
    label(tmp_path, "acme/widget#1:c3", at, None, "flake.nix")
    label(tmp_path, "acme/gadget#2:c4", at, "resolved", "crates/net/c.rs")
    assert history.history(tmp_path, None)["areas"] == [
        {"repo": "acme/widget", "area": "crates/net", "outcomes": {"pushback": 1, "resolved": 1}},
        {"repo": "acme/gadget", "area": "crates/net", "outcomes": {"resolved": 1}},
        {"repo": "acme/widget", "area": history.ROOT, "outcomes": {history.UNREAD: 1}},
    ]
    assert [a["repo"] for a in history.history(tmp_path, "acme/gadget")["areas"]] == ["acme/gadget"]


def test_a_comment_posted_but_not_yet_labeled_counts_as_unread(tmp_path: Path) -> None:
    label(tmp_path, "acme/widget#1:c1", "2026-11-10T08:00:00Z", "resolved", at=(7, 3))
    published(tmp_path, "acme/widget", 7, "2026-11-10T07:59:00+00:00", [("src/a.rs", 3)])
    published(tmp_path, "acme/widget", 8, "2026-11-17T10:00:00+00:00", [("lib/b.rs", 5)])
    found = history.history(tmp_path, None)
    assert [(w["week"], w["outcomes"]) for w in found["weeks"]] == [
        ("2026-11-09", {"resolved": 1}),
        ("2026-11-16", {history.UNREAD: 1}),
    ]
    assert {(a["area"], tuple(a["outcomes"])) for a in found["areas"]} == {
        ("src", ("resolved",)),
        ("lib", (history.UNREAD,)),
    }
    assert history.history(tmp_path, "acme/gadget")["weeks"] == []


def test_a_week_too_recent_for_a_silence_to_count_is_young(tmp_path: Path) -> None:
    label(tmp_path, "acme/widget#1:c1", "2026-11-02T08:00:00Z", "no-signal")
    label(tmp_path, "acme/widget#1:c2", "2026-11-16T08:00:00Z", "no-signal")
    now = dt.datetime(2026, 11, 29, 12, tzinfo=dt.UTC)
    weeks = history.history(tmp_path, None, now)["weeks"]
    # The week of 11-02 ends with 11-08, more than `STALE_DAYS` before `now`; that of 11-09 ends
    # with 11-15, less than `STALE_DAYS` before it.
    assert [(w["week"], w["young"]) for w in weeks] == [
        ("2026-11-02", False),
        ("2026-11-09", True),
        ("2026-11-16", True),
    ]


def test_a_comment_whose_line_moved_is_counted_once(tmp_path: Path) -> None:
    label(tmp_path, "acme/widget#1:c1", "2026-11-10T08:00:00Z", "resolved", at=(7, 40))
    published(tmp_path, "acme/widget", 7, "2026-11-10T07:59:00+00:00", [("src/a.rs", 3)])
    weeks = history.history(tmp_path, None)["weeks"]
    assert [w["outcomes"] for w in weeks] == [{"resolved": 1}]
