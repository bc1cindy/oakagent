import os
import resource
import stat
from pathlib import Path
from unittest import mock

import pytest

from oakagent.basis import disk, errors


def test_write_is_atomic_and_readable(tmp_path):
    path = tmp_path / "state.json"
    disk.write(path, {"é": [1]})
    assert disk.read(path) == {"é": [1]}
    assert path.read_text().endswith("\n")
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_read_default(tmp_path):
    assert disk.read(tmp_path / "none.json", None) is None
    with pytest.raises(FileNotFoundError):
        disk.read(tmp_path / "none.json")


def test_lock_busy(tmp_path):
    path = tmp_path / "run.lock"
    with disk.lock(path), pytest.raises(errors.Busy), disk.lock(path):
        pass


def test_cap_large_files_keeps_head_and_tail(tmp_path):
    big = tmp_path / "out.txt"
    big.write_bytes(b"a" * 300 + b"z" * 300)
    kept = tmp_path / "repo"
    kept.mkdir()
    (kept / "big").write_bytes(b"x" * 300)
    assert disk.cap_large_files(tmp_path, limit=200) == [big]
    data = big.read_bytes()
    assert data.startswith(b"a" * 70) and data.endswith(b"z" * 70)
    assert b"[... 4" in data and len(data) <= 200
    assert disk.cap_large_files(tmp_path, limit=200) == []
    assert (kept / "big").stat().st_size == 300


def test_cap_large_files_leaves_the_agents_temporary_folder_whole(tmp_path):
    volume = tmp_path / disk.AGENT_TEMP / "sandbox-volume"
    volume.parent.mkdir()
    volume.write_bytes(b"d" * 300)
    assert disk.cap_large_files(tmp_path, limit=200) == []
    assert volume.stat().st_size == 300


def test_drop_build_caches(tmp_path):
    target = tmp_path / "x" / "target"
    target.mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_text("")
    disk.drop_build_caches(tmp_path)
    assert not target.exists()


def test_append_never_follows_a_planted_link(tmp_path):
    target = tmp_path / "rc"
    target.write_text("mine\n")
    (tmp_path / "audit.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        disk.append(tmp_path / "audit.jsonl", {"x": 1})
    assert target.read_text() == "mine\n"
    disk.append(tmp_path / "fresh.jsonl", {"x": 1})
    disk.append(tmp_path / "fresh.jsonl", {"x": 2})
    assert (tmp_path / "fresh.jsonl").read_text() == '{"x": 1}\n{"x": 2}\n'


def test_put_replaces_a_planted_link_instead_of_writing_through_it(tmp_path):
    target = tmp_path / "rc"
    target.write_text("mine\n")
    (tmp_path / "failure.txt").symlink_to(target)
    disk.put(tmp_path / "failure.txt", "failed")
    assert target.read_text() == "mine\n"
    assert not (tmp_path / "failure.txt").is_symlink()
    assert (tmp_path / "failure.txt").read_text() == "failed"


def test_put_never_waits_on_a_planted_fifo_nor_truncates_a_hard_link(tmp_path):
    os.mkfifo(tmp_path / "failure.txt")
    disk.put(tmp_path / "failure.txt", "failed")
    assert (tmp_path / "failure.txt").read_text() == "failed"
    target = tmp_path / "rc"
    target.write_text("mine\n")
    os.link(target, tmp_path / "agent.log")
    disk.put(tmp_path / "agent.log", "log")
    assert target.read_text() == "mine\n"
    assert (tmp_path / "agent.log").read_text() == "log"
    assert os.stat(tmp_path / "agent.log").st_nlink == 1


def test_peek_reads_only_a_plain_file_of_its_own(tmp_path):
    target = tmp_path / "rc"
    target.write_text("secret\n")
    (tmp_path / "link").symlink_to(target)
    os.link(target, tmp_path / "hard")
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "plain").write_text("failed for a reason")
    assert disk.peek(tmp_path / "plain", 6) == "failed"
    for name in ("link", "hard", "fifo", "absent"):
        assert disk.peek(tmp_path / name, 200) is None


def test_cap_large_files_never_writes_through_a_planted_link(tmp_path):
    work, outside = tmp_path / "work", tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    rc = outside / "rc"
    rc.write_text("mine\n")
    (work / "big").write_bytes(b"a" * 300)
    (work / ".big.capped").symlink_to(rc)
    (work / "huge").write_bytes(b"b" * 300)
    (work / ".huge.capped").symlink_to(outside / "created")
    assert sorted(disk.cap_large_files(work, limit=100)) == [work / "big", work / "huge"]
    assert rc.read_text() == "mine\n"
    assert not (outside / "created").exists()
    assert not (work / "big").is_symlink() and (work / "big").stat().st_size < 300


def test_cap_large_files_leaves_a_linked_source_alone(tmp_path):
    work, secret = tmp_path / "work", tmp_path / "secret"
    work.mkdir()
    secret.write_bytes(b"s" * 300)
    (work / "link").symlink_to(secret)
    os.link(secret, work / "hard")
    assert disk.cap_large_files(work, limit=100) == []
    assert secret.read_bytes() == b"s" * 300
    assert (work / "hard").stat().st_size == 300


def test_load_and_under_follow_no_link_below_the_root(tmp_path):
    host = tmp_path / "host"
    (host / "inner").mkdir(parents=True)
    (host / "inner/usage.json").write_text('{"secret": 1}')
    work = tmp_path / "work"
    work.mkdir()
    (work / "usage.json").symlink_to(host / "inner/usage.json")
    (work / "inner").symlink_to(host / "inner")
    assert disk.load(work / "usage.json", "absent") == "absent"
    assert disk.under(work, "inner/usage.json") is None
    found = disk.under(tmp_path, "host/inner/usage.json")
    assert found is not None
    found.close()
    (work / "plain.json").write_text('{"ok": 1}')
    assert disk.load(work / "plain.json") == {"ok": 1}


def test_replace_swaps_a_planted_link_and_sets_the_mode(tmp_path):
    target = tmp_path / "rc"
    target.write_text("mine\n")
    (tmp_path / "file").symlink_to(target)
    disk.replace(tmp_path / "file", b"new\n", mode=0o644)
    assert target.read_text() == "mine\n"
    assert not (tmp_path / "file").is_symlink()
    assert (tmp_path / "file").read_text() == "new\n"
    assert (tmp_path / "file").stat().st_mode & 0o777 == 0o644
    disk.replace(tmp_path / "secret", b"s\n")
    assert (tmp_path / "secret").stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["file", "rc", "secret"]


def test_replace_keeps_a_default_acl_readable_by_its_accounts(tmp_path, monkeypatch):
    monkeypatch.setattr(disk, "acl", lambda path, default=False: default)
    disk.replace(tmp_path / "shared", b"s\n")
    # 0600 would zero the mask of the ACL the folder hands down, and lock its accounts out.
    assert (tmp_path / "shared").stat().st_mode & 0o777 == 0o660
    disk.write(tmp_path / "token", "s", secret=True)
    assert (tmp_path / "token").stat().st_mode & 0o777 == 0o640


def test_a_secret_without_an_acl_is_its_owner_s_alone(tmp_path):
    disk.replace(tmp_path / "token", b"s\n", secret=True)
    assert (tmp_path / "token").stat().st_mode & 0o777 == 0o600


def swapping(monkeypatch, folder, outside):
    """Swaps `folder` for a link to `outside` once the walk has entered it, as an agent racing the
    walk would."""
    real = os.fwalk

    def walk(top, *args, **kwargs):
        for entry in real(top, *args, **kwargs):
            if entry[0] == str(folder):
                folder.rename(folder.with_name("moved"))
                folder.symlink_to(outside)
            yield entry

    monkeypatch.setattr(disk.os, "fwalk", walk)


def test_cap_large_files_writes_nowhere_a_swapped_folder_leads(tmp_path, monkeypatch):
    work, outside = tmp_path / "work", tmp_path / "outside"
    (work / "sub").mkdir(parents=True)
    outside.mkdir()
    (work / "sub/big").write_bytes(b"a" * 300)
    (outside / "big").write_bytes(b"o" * 300)
    swapping(monkeypatch, work / "sub", outside)
    disk.cap_large_files(work, limit=100)
    assert (outside / "big").read_bytes() == b"o" * 300
    assert sorted(p.name for p in outside.iterdir()) == ["big"]


def test_drop_build_caches_deletes_nothing_a_swapped_folder_leads_to(tmp_path, monkeypatch):
    work, outside = tmp_path / "work", tmp_path / "outside"
    (work / "x").mkdir(parents=True)
    for folder in ("target", "nix/store", "nix/var"):
        (outside / folder).mkdir(parents=True)
    (outside / "target/CACHEDIR.TAG").write_text("")
    swapping(monkeypatch, work / "x", outside)
    disk.drop_build_caches(work)
    assert (outside / "target/CACHEDIR.TAG").exists() and (outside / "nix/store").is_dir()


def test_remove_tree_deletes_a_read_only_tree_and_nothing_its_links_lead_to(tmp_path):
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    (tree / "nix/store/pkg").mkdir(parents=True)
    (tree / "nix/store/pkg/f").write_text("x")
    outside.mkdir()
    (outside / "keep").write_text("k")
    (tree / "nix/store/link").symlink_to(outside)
    for folder in (tree / "nix/store/pkg", tree / "nix/store"):
        folder.chmod(0o555)
    outside.chmod(0o555)
    try:
        disk.remove_tree(tree)
        assert not tree.exists()
        assert (outside / "keep").read_text() == "k"
        assert outside.stat().st_mode & 0o777 == 0o555
    finally:
        outside.chmod(0o755)


def test_remove_tree_deletes_a_file_or_a_link_and_not_what_the_link_leads_to(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("k")
    (tmp_path / "file").write_text("x")
    (tmp_path / "to-folder").symlink_to(outside)
    (tmp_path / "to-file").symlink_to(outside / "keep")
    for name in ("file", "to-folder", "to-file"):
        disk.remove_tree(tmp_path / name)
        assert not (tmp_path / name).is_symlink() and not (tmp_path / name).exists()
    assert (outside / "keep").read_text() == "k"


def test_evidence_replaced_during_the_check_is_still_a_file_of_its_own(tmp_path: Path) -> None:
    path = tmp_path / "evidence.txt"
    path.write_text("seen")
    with path.open() as held:
        disk.replace(path, b"seen")
        superseded = os.fstat(held.fileno())
    assert superseded.st_nlink == 0
    with mock.patch.object(Path, "stat", return_value=superseded):
        assert disk.cited(path)
    os.link(path, tmp_path / "second")
    assert not disk.cited(path)


def nested(root: Path, depth: int) -> None:
    """Makes `depth` folders inside one another under `root`, a file in the deepest."""
    folder = os.open(root, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("a", dir_fd=folder)
        inner = os.open("a", os.O_RDONLY, dir_fd=folder)
        os.close(folder)
        folder = inner
    os.close(os.open("f", os.O_CREAT | os.O_WRONLY, dir_fd=folder))
    os.close(folder)


@pytest.fixture
def few_files():
    """Lowers the limit on open files, so a walk that holds one for each level runs out."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (400, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.usefixtures("few_files")
def test_a_tree_deeper_than_the_open_files_is_deleted(tmp_path):
    (tmp_path / "tree").mkdir()
    nested(tmp_path / "tree", 5000)
    disk.remove_tree(tmp_path / "tree")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.usefixtures("few_files")
def test_folders_nested_past_any_build_go_with_the_build_caches(tmp_path):
    nested(tmp_path, 3000)
    (tmp_path / "a/result.json").write_text("{}")
    assert disk.cap_large_files(tmp_path) == []
    disk.drop_build_caches(tmp_path)
    found = [path for path in tmp_path.rglob("*") if path.is_dir()]
    assert len(found) == disk.DEEPEST
    assert (tmp_path / "a/result.json").read_text() == "{}"


def test_remove_tree_deletes_folders_closed_to_their_owner(tmp_path):
    (tmp_path / "tree/closed/inner").mkdir(parents=True)
    (tmp_path / "tree/closed/inner/f").write_text("x")
    for name in ("tree/closed/inner", "tree/closed", "tree"):
        (tmp_path / name).chmod(0)
    disk.remove_tree(tmp_path / "tree")
    assert not (tmp_path / "tree").exists()


def test_replace_flushes_the_file_then_the_folder_that_names_it(tmp_path, monkeypatch):
    flushed, real = [], os.fsync

    def fsync(descriptor):
        flushed.append((stat.S_ISDIR(os.fstat(descriptor).st_mode), (tmp_path / "x").exists()))
        real(descriptor)

    monkeypatch.setattr(disk.os, "fsync", fsync)
    disk.replace(tmp_path / "x", b"1")
    assert flushed == [(False, False), (True, True)]


def test_the_total_of_a_folder_is_cut_to_a_limit_largest_entry_first(tmp_path):
    for n in range(20):
        path = tmp_path / "evil/nested" / f"s{n}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 10_000)
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence/001.txt").write_text("proof")
    (tmp_path / "agent.log").write_bytes(b"x" * 50_000)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo/big").write_bytes(b"x" * 500_000)
    assert disk.cap_total(tmp_path, 100_000, records=["agent.log"]) == ["evil"]
    assert (tmp_path / "evidence/001.txt").exists() and (tmp_path / "repo/big").exists()
    assert disk.cap_total(tmp_path, 0, records=["agent.log"]) == ["evidence"]
    assert (tmp_path / "agent.log").exists()


def test_a_folder_too_deep_to_measure_is_past_the_total(tmp_path):
    folder = os.open(tmp_path, os.O_RDONLY)
    for _ in range(1200):
        os.mkdir("d", dir_fd=folder)
        inner = os.open("d", os.O_RDONLY, dir_fd=folder)
        os.close(folder)
        folder = inner
    os.close(folder)
    assert disk.cap_total(tmp_path, 100 * 2**20) == ["d"]


def test_neither_empty_files_nor_a_closed_folder_escape_the_total(tmp_path):
    (tmp_path / "many").mkdir()
    for n in range(50):
        (tmp_path / "many" / str(n)).touch()
    closed = tmp_path / "closed"
    (closed / "in").mkdir(parents=True)
    (closed / "in").chmod(0)
    (tmp_path / "small").touch()
    assert set(disk.cap_total(tmp_path, 100_000)) == {"many", "closed"}
    assert [path.name for path in tmp_path.iterdir()] == ["small"]


def test_a_record_a_session_grew_is_no_record(tmp_path, monkeypatch):
    monkeypatch.setattr(disk, "EVIDENCE_LIMIT", 1000)
    (tmp_path / "agent.log").mkdir()
    (tmp_path / "agent.log/big").write_bytes(b"x" * 50_000)
    assert disk.cap_total(tmp_path, 10_000, records=["agent.log"]) == ["agent.log"]


def test_the_copies_of_a_linked_folder_are_left(tmp_path):
    host = tmp_path / "host"
    (host / "repo").mkdir(parents=True)
    (tmp_path / "input").symlink_to(host)
    disk.drop_copies(tmp_path / "input")
    assert (host / "repo").exists()
    disk.drop_copies(host)
    assert not (host / "repo").exists()


def test_a_large_file_is_cut_in_place_when_the_disk_is_full(tmp_path, monkeypatch):
    big = tmp_path / "out.txt"
    big.write_bytes(b"a" * 300 + b"z" * 300)
    monkeypatch.setattr(disk, "_replace_at", mock.Mock(side_effect=OSError(28, "No space left")))
    assert disk.cap_large_files(tmp_path, limit=200) == [big]
    assert big.read_bytes() == b"a" * 200
