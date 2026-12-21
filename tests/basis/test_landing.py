import os
from pathlib import Path

import pytest

from oakagent.basis import disk
from oakagent.basis.sandbox import landing


def test_layers_cover_each_writable_folder_once(tmp_path: Path):
    work, scratch = tmp_path / "work", tmp_path / "scratch"
    inner = work / "cache"
    for path in (inner, scratch):
        path.mkdir(parents=True)
    assert landing.layers(work, [inner, scratch, scratch]) == [scratch, work]


def test_results_land_as_plain_files_inside_the_kept_paths(tmp_path: Path):
    results, work, outside = tmp_path / "results", tmp_path / "work", tmp_path / "outside"
    for folder in (results / "0/sub", results / "0/linked", work / "sub", outside):
        folder.mkdir(parents=True)
    (work / "linked").symlink_to(outside)
    (work / "sub/old.txt").write_text("old")
    (results / "0/sub/old.txt").write_text("new")
    (results / "0/output.json").write_text("{}")
    (results / "0/linked/planted").write_text("through a link")
    (results / "0/link").symlink_to("/etc/passwd")
    (results / "0/hard").write_text("twice")
    os.link(results / "0/hard", results / "0/hard-too")
    os.mkfifo(results / "0/pipe")
    (results / "0/target").mkdir()
    (results / "0/target/CACHEDIR.TAG").write_text("tag")
    (results / "0/large.bin").write_bytes(b"x" * 600)
    (results / "1").write_text("auth")
    token = tmp_path / "scratch/auth.json"
    token.parent.mkdir()
    landing.install(results, [work, token], limit=500)
    assert (work / "sub/old.txt").read_text() == "new"
    assert (work / "output.json").read_text() == "{}"
    assert token.read_text() == "auth"
    assert not list(outside.iterdir())
    for name in ("link", "hard", "hard-too", "pipe", "target", "large.bin"):
        assert not (work / name).exists(), name


def test_what_the_session_deleted_goes_before_the_results_land(tmp_path: Path):
    results, work, outside = tmp_path / "results", tmp_path / "work", tmp_path / "outside"
    for folder in (results / "0/x", work / "gone/deep", outside):
        folder.mkdir(parents=True)
    (work / "gone/deep/f").write_text("f")
    (work / "stale").write_text("s")
    (work / "x").write_text("a file the session made a folder")
    (results / "0/x/inner").write_text("i")
    (outside / "keep").write_text("k")
    (work / "linked").symlink_to(outside)
    deleted = [(0, ("gone",)), (0, ("stale",)), (0, ("x",)), (0, ("linked", "keep"))]
    landing.install(results, [work], deleted=deleted)
    assert not (work / "gone").exists() and not (work / "stale").exists()
    assert (work / "x/inner").read_text() == "i"
    # No link is followed to a name to delete.
    assert (outside / "keep").exists()


def test_nothing_is_deleted_when_the_results_do_not_fit(tmp_path: Path):
    # The session may have moved the tree that does not fit; its old place stays.
    results, work = tmp_path / "results", tmp_path / "work"
    (results / "0").mkdir(parents=True)
    work.mkdir()
    (results / "0/new.bin").write_bytes(b"x" * 600)
    (work / "old.bin").write_bytes(b"x" * 600)
    landing.install(results, [work], limit=500, deleted=[(0, ("old.bin",))])
    assert (work / "old.bin").exists()


def test_results_a_guest_replaced_with_a_link_land_nothing(tmp_path: Path):
    host, shared, work = tmp_path / "host", tmp_path / "shared", tmp_path / "work"
    (host / "0/target").mkdir(parents=True)
    (host / "0/target/CACHEDIR.TAG").write_text("tag")
    (host / "0/notes.txt").write_text("the host's own")
    (host / "1").write_text("the host's own")
    shared.mkdir()
    work.mkdir()
    (shared / "results").symlink_to(host)
    landing.install(shared / "results", [work, work / "token"])
    assert not list(work.iterdir())
    assert (host / "0/target/CACHEDIR.TAG").exists()


def test_results_land_within_the_size_of_a_file_and_the_count_of_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    results, work = tmp_path / "results", tmp_path / "work"
    (results / "0").mkdir(parents=True)
    work.mkdir()
    (results / "0/big.bin").write_bytes(b"x" * 300)
    for number in range(10):
        (results / f"0/small{number}").write_text("s")
    monkeypatch.setattr(landing, "FILE_LIMIT", 200)
    landing.install(results, [work], entries=6)
    assert sorted(p.name for p in work.iterdir()) == [f"small{n}" for n in range(4)]


def test_results_nested_past_any_build_land_down_to_the_deepest_folder(tmp_path: Path):
    results, work = tmp_path / "results", tmp_path / "work"
    (results / "0").mkdir(parents=True)
    work.mkdir()
    nested(results / "0", 1100)
    landing.install(results, [work])
    assert len(list(work.rglob("*"))) == disk.DEEPEST


def nested(root: Path, depth: int) -> None:
    folder = os.open(root, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("a", dir_fd=folder)
        inner = os.open("a", os.O_RDONLY, dir_fd=folder)
        os.close(folder)
        folder = inner
    os.close(folder)
