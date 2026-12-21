import errno
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import tarfile
import time

from oakagent.basis.sandbox import capsem_guest


class Recorded:
    """A control service that answers each request with `status`, or raises `error`, and
    keeps the bodies of the parts and of `/done` sent to it. With `refuse`, it answers that
    part's number with 400."""

    def __init__(self, status=201, error=None, refuse=None):
        self.status, self.error, self.refuse = status, error, refuse
        self.parts, self.volume, self.done, self.volume_done = [], [], None, None
        self.served: bytes | None = None

    def request(self, method, path, body=b"", *, auth=""):
        if self.error is not None:
            raise self.error
        status = self.status
        if method == "PUT":
            if path == f"/out/{self.refuse}":
                status = 400
            elif path.startswith("/volume/"):
                self.volume.append(body)
            else:
                self.parts.append(body)
        if path == "/done":
            self.done = json.loads(body)
        if path == "/volume-done":
            self.volume_done = json.loads(body)

        class Closed:
            def close(self):
                pass

        if method == "GET":
            if self.served is None:
                return 404, io.BytesIO(b""), 0, Closed()
            return 200, io.BytesIO(self.served), len(self.served), Closed()
        return status, io.BytesIO(b""), 0, Closed()


def _sent(control):
    with tarfile.open(fileobj=io.BytesIO(b"".join(control.parts))) as tar:
        return sorted(m.name for m in tar)


def test_the_limit_counts_what_the_archive_takes_not_only_the_files(tmp_path):
    # Each file costs headers and padding on top of its bytes, and the archive ends with up to
    # two records of padding: past that, 3000 bytes of limit hold one file of 100 bytes and not
    # two.
    (tmp_path / "out").mkdir()
    for name in ("a", "b"):
        (tmp_path / "out" / name).write_bytes(b"x" * 100)
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")], "results_limit": 2 * tarfile.RECORDSIZE + 3000}
    # What fits lands: the archive is whole, so the results are complete.
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[:2] == (
        1,
        True,
    )
    assert len(_sent(control)) == 1


def test_a_refused_part_ends_the_sending_and_the_results_are_not_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(capsem_guest, "PART", 1024)
    (tmp_path / "out").mkdir()
    for name in ("a", "b", "c"):
        (tmp_path / "out" / name).write_bytes(os.urandom(2048))
    control = Recorded(refuse=1)
    spec = {"keep": [str(tmp_path / "out")]}
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[1] is False
    assert len(control.parts) == 1


def _archive(control):
    return tarfile.open(fileobj=io.BytesIO(b"".join(control.parts)))


def test_long_names_stay_within_the_limit(tmp_path):
    # A long name costs extended headers on top of the file's own; the archive the guest
    # sends never passes the limit the host enforces.
    deep = tmp_path / "out" / ("d" * 250) / ("e" * 250)
    deep.mkdir(parents=True)
    for i in range(40):
        (deep / (f"{i:02d}" + "f" * 248)).write_bytes(b"x")
    control = Recorded()
    # Each of these names takes two blocks of extended headers.
    limit = 2 * tarfile.RECORDSIZE + 40 * 2048
    spec = {"keep": [str(tmp_path / "out")], "results_limit": limit}
    capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))
    assert len(b"".join(control.parts)) <= limit


def test_a_file_past_the_limit_is_left_out_and_later_ones_still_go(tmp_path):
    # One big file must not keep a later kept path's small files out.
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "big").write_bytes(b"x" * 8192)
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "small").write_bytes(b"s")
    control = Recorded()
    spec = {
        "keep": [str(tmp_path / "out"), str(tmp_path / "db")],
        "results_limit": 2 * tarfile.RECORDSIZE + 4096,
        "file_limit": 2**20,
    }
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[:2] == (
        1,
        True,
    )
    with _archive(control) as tar:
        assert [m.name for m in tar if m.isfile()] == ["1/small"]


def test_files_the_host_would_drop_are_not_sent(tmp_path):
    (tmp_path / "out" / "nix" / "store").mkdir(parents=True)
    (tmp_path / "out" / "nix" / "var").mkdir()
    (tmp_path / "out" / "nix" / "store" / "lib").write_bytes(b"l")
    (tmp_path / "out" / "huge").write_bytes(b"h" * 2048)
    (tmp_path / "out" / "ok").write_bytes(b"o")
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")], "file_limit": 1024}
    capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))
    with _archive(control) as tar:
        assert [m.name for m in tar if m.isfile()] == ["0/ok"]


def test_a_new_empty_folder_comes_back(tmp_path):
    (tmp_path / "out" / "made").mkdir(parents=True)
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))
    with _archive(control) as tar:
        assert [m.name for m in tar if m.isdir()] == ["0/made"]


def test_every_name_of_a_hard_linked_result_is_sent(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_text("same")
    os.link(tmp_path / "out" / "a", tmp_path / "out" / "b")
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[0] == 2
    with _archive(control) as tar:
        assert sorted(m.name for m in tar if m.isfile()) == ["0/a", "0/b"]


def test_a_file_that_shrinks_while_it_is_sent_keeps_the_archive_whole(tmp_path, monkeypatch):
    # A process of the command that outlived the kill can cut a file between its header and its
    # data; the entry is padded to the size its header gives, so the next entry stays intact.
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_bytes(b"a" * 100)
    (tmp_path / "out" / "b").write_bytes(b"b" * 100)
    real = tarfile.TarFile.gettarinfo

    def shrunk(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        os.truncate(kwargs["fileobj"].name, 10)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", shrunk)
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))
    with _archive(control) as tar:
        for name, byte in (("0/a", b"a"), ("0/b", b"b")):
            f = tar.extractfile(name)
            assert f is not None and f.read() == byte * 10 + b"\0" * 90


def test_no_results_are_sent_when_processes_of_the_command_outlived_the_kill(tmp_path):
    # Such a process could still change files while they are read as root.
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_bytes(b"x")
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    assert capsem_guest.finish(control, "auth", spec, 0, 3, spool=str(tmp_path), killed=False) == 3
    assert control.parts == []
    assert control.done == {"rc": 3, "files": 0, "complete": False}


def test_a_file_that_cannot_be_read_ends_the_results_incomplete(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_bytes(b"x")

    def broken(self, info, fileobj=None):
        raise OSError("read failed")

    monkeypatch.setattr(tarfile.TarFile, "addfile", broken)
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[1] is False
    assert control.parts == []


def test_whole_results_are_reported_complete(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_bytes(b"x")
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")]}
    assert capsem_guest.finish(control, "auth", spec, 0, 0, spool=str(tmp_path)) == 0
    digest = hashlib.sha256(b"".join(control.parts)).hexdigest()
    assert control.done == {"rc": 0, "files": 1, "complete": True, "sha256": digest}


def test_a_folder_the_command_renamed_comes_back_whole(tmp_path):
    # A rename changes the folder's times only; what it holds keeps the times it came with.
    (tmp_path / "out" / "src" / "deep").mkdir(parents=True)
    (tmp_path / "out" / "src" / "deep" / "f").write_text("f")
    keep = [str(tmp_path / "out")]
    before = capsem_guest.folders(keep)
    time.sleep(0.05)
    since = time.time()
    os.rename(tmp_path / "out" / "src", tmp_path / "out" / "lib")
    found = {rel for _, _, rel in capsem_guest.changed(keep, since, [], before)}
    assert found == {"lib", "lib/deep", "lib/deep/f"}


def test_a_folder_moved_into_a_kept_path_comes_back_whole(tmp_path):
    # A moved folder is copied: from a part of the root that is not kept, the folder and what it
    # holds land.
    (tmp_path / "work" / "fixtures" / "deep").mkdir(parents=True)
    (tmp_path / "work" / "fixtures" / "deep" / "f").write_text("f")
    (tmp_path / "work" / "out").mkdir()
    spec = {"keep": [str(tmp_path / "work" / "out")], "writable": [str(tmp_path / "work")]}
    capsem_guest.note_folders(spec)
    time.sleep(0.05)
    since = time.time()
    os.rename(tmp_path / "work" / "fixtures", tmp_path / "work" / "out" / "fixtures")
    control = Recorded()
    capsem_guest.send_back(control, "auth", spec, since=since, spool=str(tmp_path))
    with _archive(control) as tar:
        assert "0/fixtures/deep/f" in [m.name for m in tar]


def test_a_folder_moved_onto_the_kept_path_comes_back_whole(tmp_path):
    (tmp_path / "work" / "build" / "sub").mkdir(parents=True)
    (tmp_path / "work" / "build" / "top").write_text("t")
    (tmp_path / "work" / "build" / "sub" / "inner").write_text("i")
    spec = {"keep": [str(tmp_path / "work" / "out")], "writable": [str(tmp_path / "work")]}
    capsem_guest.note_folders(spec)
    time.sleep(0.05)
    since = time.time()
    os.rename(tmp_path / "work" / "build", tmp_path / "work" / "out")
    found = {rel for _, _, rel in capsem_guest.changed(spec["keep"], since, [], spec["folders"])}
    assert found == {"top", "sub", "sub/inner"}


def test_a_kept_path_missing_in_the_vm_does_not_keep_the_others_out(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "last.json").write_text("{}")
    keep = [str(tmp_path / "work"), str(tmp_path / "private" / "auth.json")]
    found = [rel for _, _, rel in capsem_guest.changed(keep, 0, [], {})]
    assert found == ["last.json"]


def test_a_folder_moved_out_of_a_build_cache_comes_back_whole(tmp_path):
    (tmp_path / "work" / "target" / "doc" / "sub").mkdir(parents=True)
    (tmp_path / "work" / "target" / "CACHEDIR.TAG").write_text("Signature")
    (tmp_path / "work" / "target" / "doc" / "sub" / "a.html").write_text("a")
    (tmp_path / "work" / "out").mkdir()
    spec = {"keep": [str(tmp_path / "work" / "out")], "writable": [str(tmp_path / "work")]}
    capsem_guest.note_folders(spec)
    since = time.time() + 60
    os.rename(tmp_path / "work" / "target" / "doc", tmp_path / "work" / "out" / "doc")
    found = {rel for _, _, rel in capsem_guest.changed(spec["keep"], since, [], spec["folders"])}
    assert found == {"doc", "doc/sub", "doc/sub/a.html"}


def test_a_kept_file_the_command_left_alone_is_not_sent(tmp_path):
    # Landing it again would reset its mode on the host.
    (tmp_path / "report").write_text("r")
    spec = {"keep": [str(tmp_path / "report")], "writable": [str(tmp_path)]}
    capsem_guest.note_folders(spec)
    since = time.time() + 60
    assert list(capsem_guest.changed(spec["keep"], since, [], spec["folders"])) == []


def test_a_kept_file_under_a_swapped_folder_is_sent(tmp_path):
    # The swap leaves the file's own times as they were.
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "report").write_text("old")
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "report").write_text("new")
    spec = {"keep": [str(tmp_path / "a" / "report")], "writable": [str(tmp_path)]}
    capsem_guest.note_folders(spec)
    since = time.time() + 60
    os.rename(tmp_path / "a", tmp_path / "old")
    os.rename(tmp_path / "x", tmp_path / "a")
    found = [rel for _, _, rel in capsem_guest.changed(spec["keep"], since, [], spec["folders"])]
    assert found == [""]


def test_a_kept_path_replaced_with_a_link_sends_nothing(tmp_path):
    # The command can swap a kept folder for a link to anywhere root can read.
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "secret").write_text("s")
    os.symlink(tmp_path / "elsewhere", tmp_path / "out")
    assert list(capsem_guest.changed([str(tmp_path / "out")], 0, [])) == []


def _deleted(control):
    with _archive(control) as tar:
        listed = tar.extractfile(capsem_guest.DELETED)
        assert listed is not None
        return json.loads(listed.read())


def _session(tmp_path, before, build, **limits):
    """Lets `before` fill the kept folder `out`, notes it as the turn does, lets `build` change
    it as the command would, and returns the control service the results went to."""
    (tmp_path / "out").mkdir()
    before(tmp_path / "out")
    spec = {"keep": [str(tmp_path / "out")], "writable": [str(tmp_path)], **limits}
    capsem_guest.note_folders(spec)
    since = time.time()
    # File times come from a coarser clock than `time.time`, up to a tick behind.
    time.sleep(0.05)
    build(tmp_path / "out")
    control = Recorded()
    capsem_guest.send_back(control, "auth", spec, since=since, spool=str(tmp_path))
    return control


def test_what_the_command_deleted_under_a_kept_path_is_listed(tmp_path):
    def before(out):
        (out / "gone" / "deep").mkdir(parents=True)
        (out / "gone" / "deep" / "f").write_text("f")
        (out / "stale").write_text("s")
        (out / "kept").write_text("k")

    def build(out):
        shutil.rmtree(out / "gone")
        (out / "stale").unlink()

    # A folder is listed once, without what it held.
    assert _deleted(_session(tmp_path, before, build)) == [[0, "gone"], [0, "stale"]]


def test_a_file_the_command_turned_into_a_folder_is_listed(tmp_path):
    def build(out):
        (out / "x").unlink()
        (out / "x").mkdir()
        (out / "x" / "inner").write_text("i")

    control = _session(tmp_path, lambda out: (out / "x").write_text("file"), build)
    assert _deleted(control) == [[0, "x"]]
    assert "0/x/inner" in _sent(control)


def test_nothing_deleted_is_listed_when_a_result_is_left_out_for_its_size(tmp_path):
    # The session may have moved the file it left out: its old place stays on the host.
    def build(out):
        os.rename(out / "old", out / "new")
        os.utime(out / "new")

    control = _session(
        tmp_path, lambda out: (out / "old").write_bytes(b"x" * 100), build, file_limit=50
    )
    assert _deleted(control) == []


def test_a_kept_path_the_command_deleted_is_never_listed(tmp_path):
    control = _session(tmp_path, lambda out: (out / "a").write_text("a"), shutil.rmtree)
    assert _deleted(control) == []


def test_a_failure_after_the_command_ran_keeps_its_status(tmp_path):
    # The command's own status is what the stage reads; a lost result must not turn it into
    # the status of a guest that never ran it.
    control = Recorded(error=ConnectionError("router gone"))
    spec = {"keep": [str(tmp_path)]}
    assert capsem_guest.finish(control, "auth", spec, 0, 3, spool=str(tmp_path)) == 3


def test_the_image_s_home_wins_over_capsem_s_and_nothing_else_is_lost(tmp_path):
    capsem_home = tmp_path / "home" / "u"
    image_home = tmp_path / "srv" / "home" / "u"
    (capsem_home / ".config").mkdir(parents=True)
    (capsem_home / ".config" / "capsem").write_text("c")
    (capsem_home / ".profile").write_text("p")
    (image_home / ".config").mkdir(parents=True)
    (image_home / ".config" / "image").write_text("i")
    capsem_guest.fast_homes(["/home/u/work"], root=str(tmp_path))
    assert os.readlink(capsem_home) == str(image_home)
    assert (image_home / ".config" / "image").read_text() == "i"
    assert (image_home / ".profile").read_text() == "p"


def test_the_results_are_read_as_the_command_user(tmp_path, monkeypatch):
    # The command owns the folders above a kept path and can swap one for a link, or link a
    # file only root reads into one: root would follow either.
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a").write_bytes(b"x")
    seen = tmp_path / "seen"

    def setresuid(*ids):
        seen.write_text(repr(ids))

    monkeypatch.setattr(os, "setresuid", setresuid, raising=False)
    monkeypatch.setattr(os, "setresgid", lambda *ids: None, raising=False)
    monkeypatch.setattr(os, "setgroups", lambda groups: None)
    control = Recorded()
    spec = {"keep": [str(tmp_path / "out")], "uid": 4321, "gid": 4321}
    assert capsem_guest.send_back(control, "auth", spec, since=0, spool=str(tmp_path))[:2] == (
        1,
        True,
    )
    assert seen.read_text() == repr((4321, 4321, 4321))


def _process(proc, pid, uid):
    (proc / pid).mkdir()
    (proc / pid / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")


def test_the_session_user_is_killed_until_none_of_its_processes_is_left(tmp_path):
    # A process can fork between one pass and the next; the kill goes on until none is left.
    for pid, uid in (("10", 1000), ("11", 0), ("self", 1000)):
        _process(tmp_path, pid, uid)
    rounds = []

    def every(uid):
        rounds.append(uid)
        shutil.rmtree(tmp_path / "10", ignore_errors=True)
        if len(rounds) == 1:
            _process(tmp_path, "12", 1000)
        else:
            shutil.rmtree(tmp_path / "12", ignore_errors=True)

    assert capsem_guest.kill_user(1000, proc=str(tmp_path), every=every) is True
    assert rounds == [1000, 1000]
    assert (tmp_path / "11").exists()


def test_a_zombie_of_the_session_user_does_not_count_as_left(tmp_path):
    _process(tmp_path, "10", 1000)
    status = tmp_path / "10" / "status"
    status.write_text("Name:\tx\nState:\tZ (zombie)\n" + status.read_text().split("\n", 1)[1])
    assert capsem_guest.kill_user(1000, proc=str(tmp_path), every=lambda uid: None) is True


def test_a_leader_that_exited_while_its_threads_run_counts_as_left(tmp_path):
    # The leader of a thread group shows as a zombie while its other threads still run.
    _process(tmp_path, "10", 1000)
    status = tmp_path / "10" / "status"
    status.write_text("Name:\tx\nState:\tZ (zombie)\n" + status.read_text().split("\n", 1)[1])
    (tmp_path / "10" / "task" / "10").mkdir(parents=True)
    (tmp_path / "10" / "task" / "11").mkdir()
    assert capsem_guest.kill_user(1000, proc=str(tmp_path), every=lambda uid: None) is False


def test_the_kill_gives_up_after_its_rounds(tmp_path):
    _process(tmp_path, "10", 1000)
    assert capsem_guest.kill_user(1000, proc=str(tmp_path), every=lambda uid: None) is False


def test_the_kill_is_sent_as_the_session_user(tmp_path, monkeypatch):
    # The guest's root has no CAP_KILL: only the user itself may signal its processes.
    seen = tmp_path / "seen"

    def setresuid(*ids):
        with open(seen, "a") as f:
            f.write(f"setresuid {ids}\n")

    def kill(pid, sig):
        with open(seen, "a") as f:
            f.write(f"kill {pid} {sig}\n")

    monkeypatch.setattr(capsem_guest.os, "setresuid", setresuid, raising=False)
    monkeypatch.setattr(capsem_guest.os, "setresgid", lambda *ids: None, raising=False)
    monkeypatch.setattr(capsem_guest.os, "setgroups", lambda groups: None)
    monkeypatch.setattr(capsem_guest.os, "kill", kill)
    capsem_guest._kill_round(4321, [10, 11])
    assert seen.read_text().splitlines() == [
        "setresuid (4321, 4321, 4321)",
        f"kill 10 {signal.SIGKILL}",
        f"kill 11 {signal.SIGKILL}",
    ]


def test_the_processes_that_outlived_the_kill_are_named(tmp_path, capsys):
    _process(tmp_path, "10", 1000)
    status = tmp_path / "10" / "status"
    status.write_text(
        "Name:\topencode\nState:\tD (disk sleep)\n" + status.read_text().split("\n", 1)[1]
    )
    assert capsem_guest.kill_user(1000, proc=str(tmp_path), every=lambda uid: None) is False
    assert "10 opencode D (disk sleep)" in capsys.readouterr().err


def test_the_guest_writes_a_nonce_only_root_reads(tmp_path):
    path = tmp_path / "nonce"
    nonce = capsem_guest.write_nonce(str(path))
    assert path.read_text() == nonce and len(nonce) == 64
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def _state(tmp_path, since, **more):
    """What `turn` notes for the volume step: a whole restore, and no folder moved."""
    state = {"auth": "auth", "writable": [str(tmp_path / "work")], "volume_since": since}
    return {**state, "whole": True, "folders": [], **more}


def test_the_volume_holds_what_the_session_wrote_under_its_writable_roots(tmp_path):
    # Builds, caches and links too, not only the kept paths.
    work = tmp_path / "work"
    (work / "old").mkdir(parents=True)
    (work / "old" / "f").write_text("sent by the host")
    time.sleep(1.1)
    since = time.time() - 0.5
    (work / "node_modules" / "x").mkdir(parents=True)
    (work / "node_modules" / "x" / "i.js").write_text("i")
    (work / "target").mkdir()
    (work / "target" / "CACHEDIR.TAG").write_text("Signature")
    (work / "target" / "o").write_text("o")
    os.symlink("/usr/bin/python3", work / "python")
    found = set(capsem_guest.written([str(work)], since, {}))
    assert {str(work / n) for n in ("node_modules/x/i.js", "target/o", "python")} <= found
    assert str(work / "old" / "f") not in found


def _volume_names(control):
    with tarfile.open(fileobj=io.BytesIO(b"".join(control.volume))) as tar:
        return {m.name: m for m in tar}


def test_the_volume_is_sent_and_reported_complete(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "dep").write_text("d")
    os.symlink("dep", work / "link")
    os.link(work / "dep", work / "hard")
    control = Recorded()
    capsem_guest.save_volume(control, _state(tmp_path, time.time() - 1), spool=str(tmp_path))
    data = b"".join(control.volume)
    assert control.volume_done == {"complete": True, "sha256": hashlib.sha256(data).hexdigest()}
    names = _volume_names(control)
    base = str(work).lstrip("/")
    assert names[f"{base}/link"].issym() and names[f"{base}/link"].linkname == "dep"
    # The second name of a hard-linked file costs no second copy.
    assert {names[f"{base}/dep"].type, names[f"{base}/hard"].type} == {
        tarfile.REGTYPE,
        tarfile.LNKTYPE,
    }


def test_the_volume_leaves_out_what_lands_on_the_host(tmp_path):
    # The host holds what landed and may put a reviewed file back before the next session:
    # an edit carried in the volume would come back over it.
    work = tmp_path / "work"
    (work / "out" / "target").mkdir(parents=True)
    (work / "out" / "edited").write_text("landed")
    (work / "out" / "target" / "CACHEDIR.TAG").write_text("Signature")
    (work / "out" / "target" / "o").write_text("o")
    (work / "cache").write_text("c")
    os.symlink("edited", work / "out" / "link")
    state = _state(tmp_path, time.time() - 1, keep=[str(work / "out")], skip=[])
    control = Recorded()
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    base = str(work).lstrip("/")
    names = set(_volume_names(control))
    assert {f"{base}/cache", f"{base}/out/target/o", f"{base}/out/link"} <= names
    assert f"{base}/out/edited" not in names


def test_the_volume_starts_where_the_restore_did(tmp_path):
    # What the earlier volume brought is carried again, even if the command left it alone.
    work = tmp_path / "work"
    work.mkdir()
    (work / "restored").write_text("r")
    control = Recorded()
    state = _state(tmp_path, time.time() - 1)
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    assert f"{str(work).lstrip('/')}/restored" in _volume_names(control)


def test_a_volume_over_its_limit_leaves_the_earlier_one(tmp_path):
    # Part of an install is worse than the earlier volume.
    work = tmp_path / "work"
    work.mkdir()
    (work / "big").write_bytes(b"x" * 100_000)
    control = Recorded()
    state = _state(tmp_path, time.time() - 1, volume_limit=50_000)
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    assert control.volume_done == {"complete": False} and control.volume == []


def _served(*members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_a_restored_volume_is_carried_again(tmp_path):
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    control = Recorded()
    control.served = _served(("w/node_modules/a.js", b"a"))
    since, whole = capsem_guest.restore_volume(control, "auth", {"writable": ["/w"]}, str(root))
    assert whole and (root / "w" / "node_modules" / "a.js").read_text() == "a"
    found = set(capsem_guest.written([str(root / "w")], since, {}))
    assert str(root / "w" / "node_modules" / "a.js") in found


def test_a_volume_restores_only_under_the_writable_roots(tmp_path):
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    control = Recorded()
    control.served = _served(("w/ok", b"o"), ("etc/x", b"x"), ("w/../etc/y", b"y"))
    _, whole = capsem_guest.restore_volume(control, "auth", {"writable": ["/w"]}, str(root))
    assert whole and (root / "w" / "ok").exists()
    assert not (root / "etc").exists()


def test_a_cut_volume_is_not_whole(tmp_path):
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    control = Recorded()
    data = _served(("w/a", b"a" * 4096), ("w/b", b"b" * 4096))
    # Cut where the second entry starts, which leaves an archive tar reads without error.
    cut = data[: tarfile.BLOCKSIZE + 4096]
    control.served = cut

    def short(method, path, body=b"", *, auth=""):
        status, _, _, sock = Recorded.request(control, method, path, body, auth=auth)
        # The host said the whole length, then closed early.
        return status, io.BytesIO(cut), len(data), sock

    control.request = short
    _, whole = capsem_guest.restore_volume(control, "auth", {"writable": ["/w"]}, str(root))
    assert not whole


def test_no_volume_restores_nothing(tmp_path):
    control = Recorded()
    assert capsem_guest.restore_volume(control, "auth", {"writable": ["/w"]}, str(tmp_path)) == (
        None,
        True,
    )
    assert os.listdir(tmp_path) == []


def _restore(tmp_path, data, **spec):
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True, exist_ok=True)
    control = Recorded()
    control.served = data
    spec = {"writable": ["/w"], **spec}
    return root, capsem_guest.restore_volume(control, "auth", spec, str(root))


def _linked(names):
    """An archive of `names[0]` and hard links to it by the other names, as the volume packs."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(names[0])
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
        for name in names[1:]:
            link = tarfile.TarInfo(name)
            link.type, link.linkname = tarfile.LNKTYPE, names[0]
            tar.addfile(link)
    return buf.getvalue()


def test_a_hard_link_over_a_name_the_host_sent_is_restored(tmp_path):
    # Both names come back to the host as files, so the next session already has the second.
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    (root / "w" / "b").write_text("sent")
    root, (_, whole) = _restore(tmp_path, _linked(["w/a", "w/b"]))
    assert whole
    assert os.path.samefile(root / "w" / "a", root / "w" / "b")


def test_a_read_only_folder_is_restored_with_what_it_holds(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        folder = tarfile.TarInfo("w/pkg")
        folder.type, folder.mode = tarfile.DIRTYPE, 0o555
        tar.addfile(folder)
        info = tarfile.TarInfo("w/pkg/f.go")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"f"))
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and (root / "w" / "pkg" / "f.go").read_text() == "f"
    assert stat.S_IMODE((root / "w" / "pkg").stat().st_mode) == 0o555
    (root / "w" / "pkg").chmod(0o755)


def test_the_volume_is_restored_as_the_command_user(tmp_path, monkeypatch):
    seen = tmp_path / "seen"

    def setresuid(*ids):
        seen.write_text(repr(ids))

    monkeypatch.setattr(os, "setresuid", setresuid, raising=False)
    monkeypatch.setattr(os, "setresgid", lambda *ids: None, raising=False)
    monkeypatch.setattr(os, "setgroups", lambda groups: None)
    _restore(tmp_path, _served(("w/a", b"a")), uid=4321, gid=4321)
    assert seen.read_text() == repr((4321, 4321, 4321))


def test_hard_links_never_cross_writable_roots(tmp_path):
    # The next session may lack one of the roots, and a link to a missing name is lost.
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "f").write_text("f")
    os.link(tmp_path / "a" / "f", tmp_path / "b" / "f")
    control = Recorded()
    state = _state(tmp_path, time.time() - 1, writable=[str(tmp_path / "a"), str(tmp_path / "b")])
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    names = _volume_names(control)
    assert names[f"{str(tmp_path / 'b').lstrip('/')}/f"].isfile()


def test_the_volume_step_stops_the_turn_first(tmp_path, monkeypatch):
    # A turn that timed out may still run; its results must not land after the time is up.
    turn = subprocess.Popen(["sleep", "60"])
    (tmp_path / "work").mkdir()
    alive_at_send = []

    class Watched(Recorded):
        def request(self, method, path, body=b"", *, auth=""):
            if method == "PUT":
                alive_at_send.append(turn.poll() is None)
            return super().request(method, path, body, auth=auth)

    control = Watched()
    state = _state(tmp_path, time.time() - 1, turn=turn.pid)
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    assert turn.wait(timeout=5) == -9
    assert alive_at_send and not any(alive_at_send)


def test_without_a_turn_the_volume_step_sends_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(capsem_guest, "STATE", str(tmp_path / "none"))
    assert capsem_guest.volume("tok") == 0


def test_a_hard_link_to_a_name_that_did_not_unpack_loses_nothing_else(tmp_path):
    root = tmp_path / "root"
    (root / "w" / "a").mkdir(parents=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.addfile(tarfile.TarInfo("w/a"), io.BytesIO(b""))
        link = tarfile.TarInfo("w/b")
        link.type, link.linkname = tarfile.LNKTYPE, "w/a"
        tar.addfile(link)
        info = tarfile.TarInfo("w/c")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"c"))
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and (root / "w" / "c").read_text() == "c"


def test_a_folder_restored_over_a_link_the_host_sent_replaces_it(tmp_path):
    # An earlier session made a folder where the host has a link; the session's folder wins, and
    # nothing goes through the link.
    root = tmp_path / "root"
    (root / "w" / "real").mkdir(parents=True)
    (root / "w" / "lnk").symlink_to("real")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        folder = tarfile.TarInfo("w/lnk")
        folder.type, folder.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(folder)
        info = tarfile.TarInfo("w/lnk/f")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"f"))
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and not (root / "w" / "lnk").is_symlink()
    assert (root / "w" / "lnk" / "f").read_text() == "f"
    assert os.listdir(root / "w" / "real") == []


def test_the_volume_never_replaces_what_the_command_user_does_not_own(tmp_path, monkeypatch):
    # A readonly file the host sent is root's: the earlier session's copy must not replace it.
    root = tmp_path / "root"
    (root / "w").mkdir(parents=True)
    (root / "w" / "ro").write_text("host")
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(root / "w" / "ro").st_uid + 1)
    root, (_, whole) = _restore(tmp_path, _served(("w/ro", b"earlier"), ("w/new", b"n")))
    assert whole and (root / "w" / "ro").read_text() == "host"


def test_a_hard_link_climbing_out_of_the_roots_is_skipped(tmp_path):
    root = tmp_path / "root"
    (root / "outside").mkdir(parents=True)
    (root / "outside" / "secret").write_text("s")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        link = tarfile.TarInfo("w/x")
        link.type, link.linkname = tarfile.LNKTYPE, "w/../outside/secret"
        tar.addfile(link)
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and not (root / "w" / "x").exists()


def test_an_entry_python_cannot_write_is_skipped_not_fatal(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        bad = tarfile.TarInfo("w/bad")
        bad.size = 1
        bad.pax_headers = {"mtime": "1e400"}
        tar.addfile(bad, io.BytesIO(b"b"))
        ok = tarfile.TarInfo("w/ok")
        ok.size = 1
        tar.addfile(ok, io.BytesIO(b"o"))
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and (root / "w" / "ok").read_text() == "o"


def test_a_volume_that_did_not_restore_is_dropped(tmp_path):
    # Kept, it would fail every later session of the folder the same way.
    (tmp_path / "work").mkdir()
    control = Recorded()
    state = _state(tmp_path, time.time() - 1, whole=False)
    capsem_guest.save_volume(control, state, spool=str(tmp_path))
    assert control.volume_done == {"complete": False, "drop": True}


def test_a_read_only_folder_the_host_sent_takes_what_the_volume_adds(tmp_path):
    root = tmp_path / "root"
    (root / "w" / "ro").mkdir(parents=True)
    (root / "w" / "ro").chmod(0o555)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        folder = tarfile.TarInfo("w/ro")
        folder.type, folder.mode = tarfile.DIRTYPE, 0o555
        tar.addfile(folder)
        info = tarfile.TarInfo("w/ro/new")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"n"))
    root, (_, whole) = _restore(tmp_path, buf.getvalue())
    assert whole and (root / "w" / "ro" / "new").read_text() == "n"
    assert stat.S_IMODE((root / "w" / "ro").stat().st_mode) == 0o555
    (root / "w" / "ro").chmod(0o755)


def test_a_full_disk_makes_the_restore_cut(tmp_path, monkeypatch):
    # Skipping what did not fit would make the next volume drop it.
    real = os.open

    def full(path, flags, *args, **kwargs):
        if str(path).endswith("/w/a"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", full)
    _, (_, whole) = _restore(tmp_path, _served(("w/a", b"a")))
    assert not whole


def test_a_file_changed_in_a_read_only_folder_the_archive_lacks_is_restored(tmp_path):
    # The command rewrote the file in place, which leaves its folder's times as they were.
    root = tmp_path / "root"
    (root / "w" / "d").mkdir(parents=True)
    (root / "w" / "d" / "f").write_text("host")
    (root / "w" / "d").chmod(0o555)
    root, (_, whole) = _restore(tmp_path, _served(("w/d/f", b"session")))
    assert whole and (root / "w" / "d" / "f").read_text() == "session"
    assert stat.S_IMODE((root / "w" / "d").stat().st_mode) == 0o555
    (root / "w" / "d").chmod(0o755)


def test_the_router_is_reached_at_the_gateway_s_port_80_and_named_by_its_own_port(monkeypatch):
    # Capsem relays only the gateway's port 80 to the host, to the loopback port the Host
    # header names: a router on another port is reached through port 80, never at its own.
    sent, reached = [], []

    class Router:
        def __init__(self):
            self.reply = io.BytesIO(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")

        def sendall(self, data):
            sent.append(data)

        def recv(self, n):
            return self.reply.read(n)

        def settimeout(self, t):
            pass

    def connect(address, timeout=None):
        reached.append(address)
        return Router()

    monkeypatch.setattr(capsem_guest.socket, "create_connection", connect)
    monkeypatch.setattr(capsem_guest, "ROUTER_PORT", 81)
    capsem_guest.tunnel("10.0.1.1", "token", "control")
    assert reached == [("10.0.1.1", 80)]
    assert b"\r\nHost: 127.0.0.1:81\r\n" in b"".join(sent)
