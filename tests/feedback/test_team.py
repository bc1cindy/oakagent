import datetime as dt
from pathlib import Path
from typing import Any

import pytest

import stages
from oakagent import cli
from oakagent.basis import disk, errors, store
from oakagent.feedback import acceptance, team
from oakagent.review import corpus

BOT = "oak-bot"
AUTHOR = "author-a"
TODAY = "2026-10-28"
BEFORE = "2026-10-15"
RECENT = "2026-10-01T12:00:00Z"


def reply(id: int, user: str, at: str = RECENT, body: str = "this is intended") -> dict[str, Any]:
    return {"id": id, "user": user, "body": body, "created_at": at, "heard": True}


def entry(*replies: dict[str, Any], outcome: str = "pushback", **extra: Any) -> dict[str, Any]:
    return {
        "path": "src/lib.rs",
        "line": 7,
        "comment": {"id": 1, "user": BOT, "body": "this can overflow", "created_at": RECENT},
        "replies": list(replies),
        "thread_resolved": False,
        "observed_outcome": outcome,
        "private": False,
        **extra,
    }


def held(tmp_path: Path, labels: dict[str, Any], author: str | None = AUTHOR) -> store.Disk:
    home = tmp_path / "home"
    state = store.Disk(home / "state")
    disk.write(state.root / "eval/auto-labels.json", labels)
    reviewed = {}
    for pr in {k.split(":")[0] for k in labels}:
        run = home / "runs" / pr.replace("/", "-").replace("#", "-pr") / "r1"
        if author:
            disk.write(run / "pr.json", {"user": {"login": author}})
        reviewed[pr] = {"run_dir": str(run)}
    disk.write(state.root / "state.json", {"reviewed": reviewed})
    return state


def exported(state: store.Disk, target: Path, days: int = 90) -> dict[str, Any]:
    team.export(state, target, before=BEFORE, today=TODAY, days=days)
    return corpus.notes(target / "index.json") or {}


def test_export_skips_the_authors_own_pull_request(tmp_path: Path) -> None:
    labels = {"acme/widget#1:c1": entry(reply(10, AUTHOR), reply(11, "reviewer-b"))}
    index = exported(held(tmp_path, labels), tmp_path / "team")
    assert [n["reactor"] for n in index.values()] == ["reviewer-b"]
    assert next(iter(index.values()))["pr_author"] == AUTHOR


def test_a_passer_by_s_reply_is_not_a_team_answer(tmp_path: Path) -> None:
    passing = reply(10, "passer-by") | {"heard": False}
    unmarked = {k: v for k, v in reply(11, "someone").items() if k != "heard"}
    labels = {"acme/widget#1:c1": entry(passing, unmarked, reply(12, "reviewer-b"))}
    index = exported(held(tmp_path, labels), tmp_path / "team")
    assert [n["reactor"] for n in index.values()] == ["reviewer-b"]


def test_an_unknown_author_keeps_the_answer_out(tmp_path: Path) -> None:
    labels = {"acme/widget#1:c1": entry(reply(11, "reviewer-b"))}
    assert exported(held(tmp_path, labels, author=None), tmp_path / "team") == {}


def test_export_respects_the_cut(tmp_path: Path) -> None:
    labels = {
        "acme/widget#1:c1": entry(
            reply(10, "reviewer-b", "2026-10-14T23:59:59Z"),
            reply(11, "reviewer-c", "2026-10-15T00:00:00Z"),
        )
    }
    index = exported(held(tmp_path, labels), tmp_path / "team")
    assert [n["reactor"] for n in index.values()] == ["reviewer-b"]


def test_export_drops_expired_answers(tmp_path: Path) -> None:
    labels = {
        "acme/widget#1:c1": entry(
            reply(10, "reviewer-b", "2026-07-29T00:00:00Z"),
            reply(11, "reviewer-c", "2026-07-30T00:00:00Z"),
        )
    }
    index = exported(held(tmp_path, labels), tmp_path / "team")
    assert [n["reactor"] for n in index.values()] == ["reviewer-c"]
    assert exported(held(tmp_path, labels), tmp_path / "team", days=91) != index


def test_index_names_every_note(tmp_path: Path) -> None:
    labels = {
        "acme/widget#1:c1": entry(
            reply(10, "reviewer-b"), reply(11, BOT), outcome="pushback", observed_grounds="intended"
        ),
        "acme/widget#2:c5": entry(reply(12, "reviewer-c", body="fixed"), outcome="resolved"),
        "acme/widget#3:c6": entry(reply(13, "reviewer-d"), outcome="no-signal"),
        "acme/widget#4:c7": entry(reply(14, "helper[bot]"), outcome="ack"),
    }
    target = tmp_path / "team"
    state = held(tmp_path, labels)
    assert team.export(state, target, before=BEFORE, today=TODAY) == 2
    index = disk.read(target / "index.json")["notes"]
    assert {p.stem for p in target.glob("*.md")} == set(index)
    assert sorted(index.values(), key=lambda n: n["pr"]) == [
        {
            "repo": "acme/widget",
            "pr": 1,
            "reactor": "reviewer-b",
            "pr_author": AUTHOR,
            "at": RECENT,
            "outcome": "pushback",
            "grounds": "intended",
        },
        {
            "repo": "acme/widget",
            "pr": 2,
            "reactor": "reviewer-c",
            "pr_author": AUTHOR,
            "at": RECENT,
            "outcome": "resolved",
            "grounds": None,
        },
    ]
    note = next(i for i, n in index.items() if n["pr"] == 1)
    text = (target / f"{note}.md").read_text()
    for part in ("acme/widget#1", "src/lib.rs:7", "this can overflow", "this is intended"):
        assert part in text
    assert "pushback, intended" in text


def test_a_second_export_replaces_the_first(tmp_path: Path) -> None:
    target = tmp_path / "team"
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    first = exported(state, target)
    (target / "stale.md").write_text("old")
    assert exported(state, target) == first
    assert {p.name for p in target.iterdir()} == {"index.json", *(f"{i}.md" for i in first)}
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".team")]


def test_a_current_human_reading_decides_the_outcome(tmp_path: Path) -> None:
    key = "acme/widget#1:c1"
    labelled = entry(reply(10, "reviewer-b"), outcome="no-signal")
    state = held(tmp_path, {key: labelled})
    reading = {
        "outcome": "ack",
        "human_reviewed": True,
        "source_revision": acceptance.revision(labelled),
    }
    disk.write(state.root / "eval/annotations.json", {"version": 1, "entries": {key: reading}})
    assert [n["outcome"] for n in exported(state, tmp_path / "team").values()] == ["ack"]


def test_private_repositories_stay_out(tmp_path: Path) -> None:
    unknown = entry(reply(12, "reviewer-d"))
    del unknown["private"]
    labels = {
        "acme/widget#1:c1": entry(reply(10, "reviewer-b"), private=True),
        "acme/widget#2:c2": unknown,
        "acme/widget#3:c3": entry(reply(11, "reviewer-c")),
    }
    index = exported(held(tmp_path, labels), tmp_path / "team")
    assert [n["reactor"] for n in index.values()] == ["reviewer-c"]


def test_an_unrelated_folder_is_left_intact(tmp_path: Path) -> None:
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    target = tmp_path / "notes"
    (target / "sub").mkdir(parents=True)
    (target / "readme.md").write_text("mine")
    (target / "sub/data.txt").write_text("keep")
    with pytest.raises(errors.Error):
        team.export(state, target, before=BEFORE, today=TODAY)
    assert (target / "sub/data.txt").read_text() == "keep"
    assert sorted(p.name for p in target.iterdir()) == ["readme.md", "sub"]


def test_a_folder_of_notes_without_an_index_is_left_intact(tmp_path: Path) -> None:
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    target = tmp_path / "decisions"
    target.mkdir()
    (target / "record.md").write_text("decided")
    with pytest.raises(errors.Error):
        team.export(state, target, before=BEFORE, today=TODAY)
    assert [p.name for p in target.iterdir()] == ["record.md"]


def test_a_folder_with_a_foreign_index_is_left_intact(tmp_path: Path) -> None:
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    target = tmp_path / "docs"
    target.mkdir()
    (target / "guide.md").write_text("written by hand")
    disk.write(target / "index.json", {"guide": {"title": "Guide"}})
    with pytest.raises(errors.Error):
        team.export(state, target, before=BEFORE, today=TODAY)
    assert sorted(p.name for p in target.iterdir()) == ["guide.md", "index.json"]
    assert disk.read(target / "index.json") == {"guide": {"title": "Guide"}}


def test_the_index_carries_the_export_format(tmp_path: Path) -> None:
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    team.export(state, tmp_path / "team", before=BEFORE, today=TODAY)
    assert disk.read(tmp_path / "team/index.json")["format"] == corpus.FORMAT
    assert corpus.notes(tmp_path / "missing.json") is None


def test_a_folder_named_like_a_note_is_refused(tmp_path: Path) -> None:
    state = held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b"))})
    target = tmp_path / "team"
    team.export(state, target, before=BEFORE, today=TODAY)
    (target / "x.md").mkdir()
    (target / "x.md/kept.txt").write_text("keep")
    with pytest.raises(errors.Error):
        team.export(state, target, before=BEFORE, today=TODAY)
    assert (target / "x.md/kept.txt").read_text() == "keep"


def test_the_pinned_copy_is_never_written(tmp_path: Path) -> None:
    state = held(tmp_path, {})
    with pytest.raises(errors.Error):
        team.export(state, state.root / "references/team", before=BEFORE, today=TODAY)


def test_team_export_writes_the_live_folder(tmp_path: Path) -> None:
    home = tmp_path / "home"
    today = dt.datetime.now(dt.UTC).date()
    said = f"{today - dt.timedelta(days=2)}T12:00:00Z"
    held(tmp_path, {"acme/widget#1:c1": entry(reply(10, "reviewer-b", said))})
    disk.write(home / "config.json", stages.MINIMAL)
    before = (today - dt.timedelta(days=1)).isoformat()
    argv = [
        "--home",
        str(home),
        "team-export",
        str(tmp_path / "team"),
        "--before",
        before,
    ]
    assert cli.main(argv) == 0
    assert len(corpus.notes(tmp_path / "team/index.json") or {}) == 1
