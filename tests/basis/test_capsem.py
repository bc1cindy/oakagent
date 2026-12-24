import contextlib
import dataclasses
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from oakagent.basis import disk, errors
from oakagent.basis.sandbox import Network, capsem, capsem_guest


def _names(send):
    return sorted(str(p) for p, _ in send if p.is_file())


def _sync(tmp_path, **kw):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    defaults = dict(roots=[work], readonly=[], hidden=[], provided=[])
    return capsem.Sync(**(defaults | kw)), work


def test_every_file_is_sent(tmp_path):
    # Each session has a VM of its own, so nothing is in it yet.
    sync, work = _sync(tmp_path)
    (work / "a").write_text("1")
    (work / "b").write_text("2")
    assert _names(sync.plan()) == [str(work / "a"), str(work / "b")]


def test_hidden_and_provided_paths_are_never_sent(tmp_path):
    secret, tools = tmp_path / "work" / "secret", tmp_path / "work" / "tools"
    sync, work = _sync(tmp_path, hidden=[secret], provided=[tools])
    for folder in (secret, tools):
        folder.mkdir()
        (folder / "f").write_text("x")
    (work / "kept").write_text("y")
    send = sync.plan()
    assert _names(send) == [str(work / "kept")]


@pytest.mark.parametrize("provided", ["tools", "tools/opencode"])
def test_a_readonly_path_at_or_under_a_provided_one_is_never_sent(tmp_path, provided):
    # The image holds it; sending it would write over the image's copy.
    tools = tmp_path / "tools" / "opencode"
    (tools / "bin").mkdir(parents=True)
    (tools / "bin" / "oc").write_text("x")
    sync, _ = _sync(tmp_path, readonly=[tools], provided=[tmp_path / provided])
    assert [p for p, _ in sync.plan() if p.is_relative_to(tmp_path / "tools")] == []


def test_folders_and_links_reach_the_vm_as_they_are(tmp_path):
    sync, work = _sync(tmp_path)
    (work / "d").mkdir(mode=0o750)
    os.utime(work / "d", (1_000_000, 1_000_000))
    os.symlink("d", work / "link")
    buf = io.BytesIO()
    sync.write_tar(buf, sync.plan())
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        found = {m.name.rsplit("/", 1)[-1]: m for m in tar}
    assert found["d"].isdir() and stat.S_IMODE(found["d"].mode) == 0o750
    assert found["d"].mtime == 1_000_000
    assert found["link"].issym() and found["link"].linkname == "d"


def test_entries_under_a_folder_this_user_may_only_search_are_sent(tmp_path):
    # Many hosts make /home searchable and not readable by other users.
    outer = tmp_path / "outer"
    outer.mkdir()
    sync, work = _sync(outer)
    (work / "mine").write_text("m")
    send = sync.plan()
    outer.chmod(0o311)
    try:
        buf = io.BytesIO()
        sync.write_tar(buf, send)
    finally:
        outer.chmod(0o755)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        assert any(m.name.endswith("/mine") for m in tar)


def test_readonly_paths_reach_the_vm_as_roots_readable_by_the_group(tmp_path):
    ref = tmp_path / "ref"
    ref.mkdir()
    (ref / "doc").write_text("text")
    (ref / "doc").chmod(0o600)
    sync, work = _sync(tmp_path, readonly=[ref])
    (work / "mine").write_text("z")
    send = sync.plan()
    buf = io.BytesIO()
    sync.write_tar(buf, send)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        members = {m.name: m for m in tar}
    doc = members[str(ref / "doc").lstrip("/")]
    assert (doc.uid, doc.gid, stat.S_IMODE(doc.mode)) == (0, capsem.GID, 0o640)
    mine = members[str(work / "mine").lstrip("/")]
    assert (mine.uid, mine.gid) == (capsem.UID, capsem.GID)


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(0o644, 0o640), (0o755, 0o750), (0o700, 0o750), (0o600, 0o640), (0o4755, 0o750)],
)
def test_readonly_modes_give_the_group_read_and_search_only(mode, expected):
    assert stat.S_IMODE(capsem.readonly_mode(mode)) == expected


def test_each_session_s_vm_has_a_name_of_its_own(tmp_path):
    # Two sessions of one folder at once must not delete each other's VM.
    first, second = capsem.vm_name(tmp_path), capsem.vm_name(tmp_path)
    assert first != second
    assert first.startswith(capsem.VM_PREFIX) and second.startswith(capsem.VM_PREFIX)


PREFACE = "p" * 43


def _request(port, method, path, token="", body=b"{}", *, preface=PREFACE, length=None):
    """Sends one request as the router would pass it on, `preface` first, and returns the
    status, or 0 when the server closed the connection without one, and the body."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        head = f"{method} {path} HTTP/1.1\r\nHost: control\r\nConnection: close\r\n"
        head += f"Content-Length: {len(body) if length is None else length}\r\n"
        if token:
            head += f"Authorization: Bearer {token}\r\n"
        first = (preface + "\n").encode() if preface else b""
        with contextlib.suppress(OSError):
            conn.sendall(first + head.encode() + b"\r\n" + body)
            conn.shutdown(socket.SHUT_WR)
        answer = b""
        with contextlib.suppress(OSError):
            while chunk := conn.recv(65536):
                answer += chunk
    if not answer:
        return 0, b""
    top, _, rest = answer.partition(b"\r\n\r\n")
    return int(top.split()[1]), rest


def _post(port, path, token, body=b"{}", **kw):
    return _request(port, "POST", path, token, body, **kw)


NONCE = "n" * 64
HELLO = json.dumps({"nonce": NONCE}).encode()


def _server(tmp_path, *, readonly=(), kept=None, verify=lambda nonce: nonce == NONCE, volume=None):
    sync, work = _sync(tmp_path, readonly=list(readonly))
    control = tmp_path / "control"
    control.mkdir()
    (control / capsem.LAUNCH).write_text(json.dumps({"argv": ["true"], "cwd": "/", "env": {}}))
    kept = [work / "out"] if kept is None else kept
    server = capsem.ControlServer(
        control,
        sync,
        roots=[work],
        kept=kept,
        ports=(8080,),
        verify=verify,
        volume=volume or tmp_path / "volume.tar",
        volume_limit=1 << 20,
    )
    server.token, server.preface = "t" * 43, PREFACE
    return server, work


def test_the_spec_is_given_once_and_only_for_the_token(tmp_path):
    server, _ = _server(tmp_path)
    with server:
        assert _post(server.port, "/hello", "wrong", HELLO)[0] == 403
        status, body = _post(server.port, "/hello", server.token, HELLO)
        spec = json.loads(body)
        assert status == 200 and spec["argv"] == ["true"] and spec["ports"] == [8080]
        assert _post(server.port, "/hello", server.token, HELLO)[0] == 403
        assert _post(server.port, "/done", server.token)[0] == 403
        assert _post(server.port, "/done", spec["auth"], b'{"rc": 3}')[0] == 204
        assert server.done == {"rc": 3}


def test_the_spec_goes_only_to_the_vm_that_holds_the_nonce(tmp_path):
    # The token is on host command lines, so another VM of the same user may send it first;
    # only the session's own VM holds the nonce its guest wrote.
    server, _ = _server(tmp_path)
    with server:
        other = json.dumps({"nonce": "m" * 64}).encode()
        assert _post(server.port, "/hello", server.token, other)[0] == 403
        assert not server.hello_done
        assert _post(server.port, "/hello", server.token, b"{}")[0] == 403
        assert _post(server.port, "/hello", server.token, HELLO)[0] == 200


def test_wrong_nonces_do_not_lock_the_session_out(tmp_path):
    # A VM that learned the token could otherwise send wrong nonces until the real guest is
    # refused.
    server, _ = _server(tmp_path)
    with server:
        other = json.dumps({"nonce": "m" * 64}).encode()
        for _ in range(8):
            assert _post(server.port, "/hello", server.token, other)[0] == 403
        assert _post(server.port, "/hello", server.token, HELLO)[0] == 200


def test_a_preface_sent_a_byte_at_a_time_is_cut_at_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(capsem, "PREFACE_WAIT", 1)
    server, _ = _server(tmp_path)
    with server:
        conn = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        start = time.monotonic()
        try:
            for byte in PREFACE.encode():
                conn.sendall(bytes([byte]))
                time.sleep(0.3)
        except OSError:
            pass
        assert time.monotonic() - start < 3
        conn.close()


def test_a_connection_that_did_not_come_through_the_router_gets_nothing(tmp_path):
    # Any user on the host can reach the control port; only the router sends the preface.
    server, _ = _server(tmp_path)
    with server:
        assert _post(server.port, "/hello", server.token, HELLO, preface="")[0] == 0
        assert _post(server.port, "/hello", server.token, HELLO, preface="q" * 43)[0] == 0
        assert not server.hello_done


@pytest.mark.parametrize("length", [-1, 65537, "x"])
def test_a_body_length_out_of_bounds_is_refused_before_reading(tmp_path, length):
    server, _ = _server(tmp_path)
    with server:
        assert _post(server.port, "/hello", server.token, length=length)[0] == 400
        assert not server.hello_done


def test_a_part_shorter_than_it_said_is_refused_and_not_counted(tmp_path):
    server, _ = _server(tmp_path)
    with server:
        spec = json.loads(_post(server.port, "/hello", server.token, HELLO)[1])
        status, _ = _request(server.port, "PUT", "/out/0", spec["auth"], b"x" * 10, length=100)
        assert status == 400 and server.received == 0
        assert not list((server.control / "spool").glob("part-*"))


def _parts(server, members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    (server.control / "spool" / "part-0000").write_bytes(buf.getvalue())


def _complete(server):
    """The `/done` of a guest that sent every part the spool holds."""
    digest = hashlib.sha256()
    for part in sorted((server.control / "spool").glob("part-*")):
        digest.update(part.read_bytes())
    return {"rc": 0, "complete": True, "sha256": digest.hexdigest()}


def test_an_entry_named_with_a_digit_int_refuses_is_dropped(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("\u00b9/a", b"x"), ("00/b", b"x"), ("0/ok", b"ok")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 1


def test_the_guest_s_list_of_deleted_names_is_read_with_the_results(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, readonly=[root / "ref"], kept=[root])
    names = [[0, "gone"], [0, "sub/stale"], [0, "ref/doc"]]
    with server:
        _parts(server, [("0/mine", b"ok"), (capsem_guest.DELETED, json.dumps(names).encode())])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        server.unpack(results)
    # Like a result, a deleted name under a readonly path is dropped.
    assert server.deleted == [(0, ("gone",)), (0, ("sub", "stale"))]
    assert not (results / capsem_guest.DELETED).exists()


@pytest.mark.parametrize(
    "bad", [[0, ""], [0, "a/../b"], [0, "/abs"], [1, "x"], [0, "n" * 256], "x", [0, 3]]
)
def test_one_name_the_host_cannot_take_refuses_the_whole_list(tmp_path, bad):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        listed = json.dumps([[0, "fine"], bad]).encode()
        _parts(server, [("0/mine", b"ok"), (capsem_guest.DELETED, listed)])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 1
    assert server.deleted == []


def test_results_under_a_readonly_path_never_land(tmp_path):
    # The command can rename a readonly folder inside a writable one and make another in its
    # place; what it writes there must not reach the host's readonly folder.
    root = tmp_path / "work"
    server, _ = _server(tmp_path, readonly=[root / "ref"], kept=[root])
    with server:
        _parts(server, [("0/ref/doc", b"forged"), ("0/sub/../ref/x", b"forged"), ("0/mine", b"ok")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        server.unpack(results)
    assert (results / "0" / "mine").read_bytes() == b"ok"
    assert not (results / "0" / "ref").exists()


def test_results_under_a_hidden_path_never_land(tmp_path):
    # A hidden path is not sent, so in the VM the command can make it and write there.
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    server.sync.hidden.append(root / "secret")
    server.sync.__post_init__()
    with server:
        _parts(server, [("0/secret/x", b"planted"), ("0/mine", b"ok")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        server.unpack(results)
    assert (results / "0" / "mine").read_bytes() == b"ok"
    assert not (results / "0" / "secret").exists()


def test_results_never_land_in_a_hidden_folder_between_a_root_and_a_kept_path(tmp_path):
    # The hidden folder under the root is not sent, so the command makes it, and the kept path
    # in it, itself.
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root / "secret" / "out"])
    server.sync.hidden.append(root / "secret")
    server.sync.__post_init__()
    with server:
        _parts(server, [("0/planted", b"x")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0


def test_results_land_when_the_kept_path_is_inside_a_hidden_folder(tmp_path):
    # The oak home is hidden from every session, and the work folders lie inside it.
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    server.sync.hidden.append(tmp_path)
    server.sync.__post_init__()
    with server:
        _parts(server, [("0/mine", b"ok")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 1
    assert (results / "0" / "mine").read_bytes() == b"ok"


def test_results_never_land_in_a_root_under_a_provided_path(tmp_path):
    # Such a root is not sent, since the image holds it; its host copy must not change either.
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    server.sync.provided.append(tmp_path)
    server.sync.__post_init__()
    with server:
        _parts(server, [("0/planted", b"x")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0


def test_results_under_a_provided_path_never_land(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    server.sync.provided.append(root / "tools")
    server.sync.__post_init__()
    with server:
        _parts(server, [("0/tools/bin", b"planted"), ("0/mine", b"ok")])
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        server.unpack(results)
    assert not (results / "0" / "tools").exists()


@pytest.mark.parametrize("done", [{"rc": 0}, {"rc": 0, "complete": False}])
def test_nothing_lands_unless_the_guest_sent_every_part(tmp_path, done):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("0/mine", b"ok")])
        server.done = done
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0
    assert not list(results.iterdir())


def test_parts_that_do_not_hash_to_the_reported_digest_land_nothing(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("0/mine", b"ok")])
        server.done = {"rc": 0, "complete": True, "sha256": "0" * 64}
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0
    assert not list(results.iterdir())


def test_parts_are_not_joined_when_the_guest_did_not_finish(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("0/mine", b"ok")])
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0
        assert not (server.control / "spool" / "out.tar").exists()


def test_a_cut_archive_lands_nothing_and_raises_nothing(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("0/a", b"x" * 4096), ("0/b", b"y" * 4096)])
        part = server.control / "spool" / "part-0000"
        part.write_bytes(part.read_bytes()[:2048])
        # The digest matches the cut part, so the archive is read and fails part way.
        server.done = _complete(server)
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0
    assert not list(results.iterdir())


def test_nothing_lands_when_the_guest_did_not_finish(tmp_path):
    root = tmp_path / "work"
    server, _ = _server(tmp_path, kept=[root])
    with server:
        _parts(server, [("0/mine", b"partial")])
        results = tmp_path / "results"
        results.mkdir()
        assert server.unpack(results) == 0
    assert not (results / "0").exists()


def test_a_file_that_vanishes_or_shrinks_after_the_plan_keeps_the_stream_whole(tmp_path):
    sync, work = _sync(tmp_path)
    for name in ("gone", "shrinks", "stays"):
        (work / name).write_text("x" * 100)
    send = sync.plan()
    (work / "gone").unlink()
    (work / "shrinks").write_text("y")
    buf = io.BytesIO()
    sync.write_tar(buf, send)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        names = {m.name.rsplit("/", 1)[-1]: m for m in tar}
        assert "gone" not in names and names["stays"].size == 100
        shrinks = tar.extractfile(names["shrinks"])
        assert shrinks is not None and shrinks.read(1) == b"y"


def test_a_readonly_path_inside_a_writable_one_is_sent_once_as_readonly(tmp_path):
    sync, work = _sync(tmp_path, readonly=[tmp_path / "work" / "ref"])
    (work / "ref").mkdir()
    (work / "ref" / "doc").write_text("d")
    (work / "mine").write_text("m")
    send = sync.plan()
    ref = [ro for path, ro in send if path in (work / "ref", work / "ref" / "doc")]
    assert ref == [True, True]


def test_every_name_of_a_hard_linked_file_reaches_the_vm(tmp_path):
    sync, work = _sync(tmp_path)
    (work / "a").write_text("same")
    os.link(work / "a", work / "b")
    buf = io.BytesIO()
    sync.write_tar(buf, sync.plan())
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        linked = {m.name.rsplit("/", 1)[-1]: m for m in tar if m.name.endswith(("/a", "/b"))}
        assert all(m.isfile() and m.size == 4 for m in linked.values())
        assert len(linked) == 2


def test_a_socket_in_a_synced_path_is_skipped(tmp_path, monkeypatch):
    sync, work = _sync(tmp_path)
    (work / "mine").write_text("m")
    listener = socket.socket(socket.AF_UNIX)
    monkeypatch.chdir(work)  # The whole path is longer than a socket's may be.
    listener.bind("agent.sock")
    try:
        buf = io.BytesIO()
        sync.write_tar(buf, sync.plan())
    finally:
        listener.close()
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        names = [m.name.rsplit("/", 1)[-1] for m in tar]
    assert "mine" in names and "agent.sock" not in names


def test_launch_runs_capsem_with_the_daemon_environment_not_the_session_one(tmp_path, monkeypatch):
    # The session's HOME is its scratch home; Capsem finds its service under the daemon's.
    control = tmp_path / "control"
    control.mkdir()
    (control / capsem.ARGV).write_text(json.dumps(["true"]))
    (control / capsem.CAPSEM_ENV).write_text(json.dumps({"PATH": "/usr/bin", "HOME": "/daemon"}))
    monkeypatch.setenv("HOME", str(tmp_path / "scratch-home"))
    ran = {}
    monkeypatch.setattr(os, "execve", lambda path, argv, env: ran.update(env=env, argv=argv))
    capsem.launch(control, "/usr/bin/capsem", "oak-x", "t" * 43, "80")
    assert ran["env"] == {"PATH": "/usr/bin", "HOME": "/daemon"}
    assert ran["argv"][:3] == ["/usr/bin/capsem", "exec", "oak-x"]


def test_the_session_command_imports_nothing_from_the_work_folder(tmp_path):
    # The command runs with the work folder, the code under review, as its folder.
    command = capsem.launcher(tmp_path / "control", Path("/usr/bin/capsem"), "oak-x", "t", 80)
    assert command[1] == "-I"


def test_a_folder_swapped_for_a_link_after_the_plan_sends_nothing_through_it(tmp_path):
    # A session outside the VM that shares a writable folder can swap a folder in it for a
    # link to a hidden one between the plan and the stream.
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "key").write_text("SECRET")
    sync, work = _sync(tmp_path, hidden=[hidden])
    (work / "d").mkdir()
    (work / "d" / "key").write_text("mine")
    send = sync.plan()
    (work / "d" / "key").unlink()
    (work / "d").rmdir()
    os.symlink(hidden, work / "d")
    buf = io.BytesIO()
    sync.write_tar(buf, send)
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        for member in tar:
            f = tar.extractfile(member) if member.isfile() else None
            assert f is None or f.read() != b"SECRET"


def test_setuid_and_setgid_bits_never_reach_the_vm(tmp_path):
    sync, work = _sync(tmp_path)
    (work / "tool").write_text("#!/bin/sh\n")
    (work / "tool").chmod(0o6755)
    buf = io.BytesIO()
    sync.write_tar(buf, sync.plan())
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        tool = next(m for m in tar if m.name.endswith("/tool"))
    assert stat.S_IMODE(tool.mode) == 0o755


def test_a_vm_labelled_with_the_lock_this_session_holds_is_left_behind(tmp_path):
    # A session collects before it creates its VM, so a VM with its own lock is an earlier
    # session's of the same folder.
    lock = tmp_path / "capsem.lock"
    assert capsem.left_behind({"oak-lock": str(lock)}, held=lambda path: True, own=lock) is True
    other = tmp_path / "other.lock"
    assert capsem.left_behind({"oak-lock": str(other)}, held=lambda path: True, own=lock) is False


@pytest.mark.parametrize(
    ("labels", "held", "left"),
    [
        ({"oak-lock": "{lock}"}, True, False),
        ({"oak-lock": "{lock}"}, False, True),
        ({"oak-lock": "{lock}"}, None, False),
        ({"oak-born": "0"}, None, True),
        ({"oak-born": "{now}"}, None, False),
    ],
)
def test_a_vm_is_left_behind_once_no_session_holds_its_lock(tmp_path, labels, held, left):
    # A session holds its work folder's lock while its VM lives, so a VM whose lock nobody
    # holds was left by a session that ended without deleting it. A lock this user cannot open
    # (None) belongs to someone else's session, and stays.
    lock = tmp_path / "capsem.lock"
    lock.touch()
    labels = {k: v.format(lock=lock, now=int(time.time())) for k, v in labels.items()}
    assert capsem.left_behind(labels, held=lambda path: held) is left


def test_a_lock_another_process_holds_is_held(tmp_path):
    lock = tmp_path / "capsem.lock"
    lock.touch()
    code = (
        "import fcntl, sys; f = open(sys.argv[1]); fcntl.flock(f, fcntl.LOCK_EX); "
        "print(1, flush=True); sys.stdin.read()"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline() == b"1\n"
        assert capsem.held(lock) is True
    finally:
        holder.communicate(b"")
    assert capsem.held(lock) is False
    assert capsem.held(tmp_path / "gone") is False
    assert not (tmp_path / "gone").exists()


def test_a_second_session_of_one_folder_is_refused_while_the_first_runs(tmp_path):
    tool = tmp_path / "capsem"
    tool.write_text("#!/bin/sh\nexit 1\n")
    tool.chmod(0o755)
    router = tmp_path / "router.sock"
    router.touch()
    sandbox = capsem.Capsem(capsem.Options(image="i", router=router, capsem=tool))
    work = tmp_path / "work"
    work.mkdir()
    with (
        disk.lock(work / disk.AGENT_TEMP / capsem.HELD),
        pytest.raises(errors.Busy),
        sandbox.session(["true"], work=work, network=Network.NONE),
    ):
        pass


def test_the_volume_lives_in_the_work_folder_and_is_bounded_by_its_disk(tmp_path, monkeypatch):
    tool = _tool(tmp_path, "exit 0")
    router = tmp_path / "router.sock"
    router.touch()
    seen = {}

    def recorded(*args, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop")

    monkeypatch.setattr(capsem, "ControlServer", recorded)
    sandbox = capsem.Capsem(capsem.Options(image="i", router=router, capsem=tool, disk_mb=300))
    work = tmp_path / "work"
    work.mkdir()
    with (
        pytest.raises(RuntimeError, match="stop"),
        sandbox.session(["true"], work=work, network=Network.NONE),
    ):
        pass
    assert seen["volume"] == work.resolve() / disk.AGENT_TEMP / capsem.VOLUME
    assert seen["volume_limit"] == 300 * 2**20


def test_the_check_refuses_a_router_that_does_not_answer(tmp_path):
    tool = tmp_path / "capsem"
    tool.write_text("#!/bin/sh\nprintf 'Service:   ok (v1)\\nGateway:   ok (port 1)\\n'\n")
    tool.chmod(0o755)
    router = tmp_path / "router.sock"
    router.touch()
    with pytest.raises(errors.ConfigError, match="box router"):
        capsem.check(capsem.Options(image="i", router=router, capsem=tool))


def test_the_check_refuses_a_service_whose_gateway_is_down(tmp_path, monkeypatch):
    tool = tmp_path / "capsem"
    tool.write_text("#!/bin/sh\nprintf 'Service:   ok (v1)\\nGateway:   DOWN (port  not ok)\\n'\n")
    tool.chmod(0o755)
    router = tmp_path / "router.sock"
    router.touch()
    monkeypatch.setattr(capsem, "registered", lambda *a: contextlib.nullcontext())
    with socket.create_server(("127.0.0.1", 0)) as server:
        given = capsem.Options(
            image="i", router=router, router_port=server.getsockname()[1], capsem=tool
        )
        with pytest.raises(errors.ConfigError, match="the Capsem gateway is not running"):
            capsem.check(given)


def test_a_session_path_inside_a_hidden_folder_is_still_sent(tmp_path):
    # Oak hides its home from sessions, and a stage's work folder lies inside that home.
    home = tmp_path / "home"
    work = home / "runs" / "attempt"
    work.mkdir(parents=True)
    (work / "prompt").write_text("p")
    (home / "secret").write_text("s")
    (work / "hidden-here").mkdir()
    (work / "hidden-here" / "f").write_text("x")
    sync = capsem.Sync(roots=[work], readonly=[], hidden=[home, work / "hidden-here"], provided=[])
    send = sync.plan()
    assert _names(send) == [str(work / "prompt")]


def _auth(server):
    return json.loads(_post(server.port, "/hello", server.token, HELLO)[1])["auth"]


def test_the_volume_an_earlier_session_left_is_served(tmp_path):
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _request(server.port, "GET", "/volume.tar", auth)[0] == 404
        (tmp_path / "volume.tar").write_bytes(b"earlier")
        assert _request(server.port, "GET", "/volume.tar", "wrong")[0] == 403
        assert _request(server.port, "GET", "/volume.tar", auth) == (200, b"earlier")


def _put_volume(server, auth, data):
    return _request(server.port, "PUT", "/volume/0", auth, data)[0]


def test_a_complete_volume_replaces_the_one_before(tmp_path):
    (tmp_path / "volume.tar").write_bytes(b"earlier")
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _put_volume(server, auth, b"later") == 201
        report = {"complete": True, "sha256": hashlib.sha256(b"later").hexdigest()}
        assert _post(server.port, "/volume-done", auth, json.dumps(report).encode())[0] == 204
    server.keep_volume()
    assert (tmp_path / "volume.tar").read_bytes() == b"later"


@pytest.mark.parametrize(
    "report", [{"complete": False}, {"complete": True, "sha256": "0" * 64}, None]
)
def test_a_volume_not_sent_whole_leaves_the_one_before(tmp_path, report):
    (tmp_path / "volume.tar").write_bytes(b"earlier")
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _put_volume(server, auth, b"later") == 201
        if report is not None:
            assert _post(server.port, "/volume-done", auth, json.dumps(report).encode())[0] == 204
    server.keep_volume()
    assert (tmp_path / "volume.tar").read_bytes() == b"earlier"


def test_a_volume_over_its_limit_is_refused(tmp_path):
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _put_volume(server, auth, b"x" * ((1 << 20) + 1)) == 400


def test_the_spec_bounds_the_volume(tmp_path):
    server, _ = _server(tmp_path)
    with server:
        spec = json.loads(_post(server.port, "/hello", server.token, HELLO)[1])
    assert spec["volume_limit"] == 1 << 20


def test_the_volume_is_never_written_through_a_link(tmp_path):
    # Whatever planted one in the work folder, the service user's own file is not written.
    victim = tmp_path / "victim"
    victim.write_bytes(b"mine")
    (tmp_path / "volume.tar.new").symlink_to(victim)
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _put_volume(server, auth, b"later") == 201
        report = {"complete": True, "sha256": hashlib.sha256(b"later").hexdigest()}
        assert _post(server.port, "/volume-done", auth, json.dumps(report).encode())[0] == 204
    server.keep_volume()
    assert victim.read_bytes() == b"mine"
    assert not (tmp_path / "volume.tar").is_symlink()
    assert (tmp_path / "volume.tar").read_bytes() == b"later"
    assert stat.S_IMODE((tmp_path / "volume.tar").stat().st_mode) == 0o600


def test_a_volume_that_is_a_link_is_not_served(tmp_path):
    other = tmp_path / "other.tar"
    other.write_bytes(b"another folder's")
    (tmp_path / "volume.tar").symlink_to(other)
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _request(server.port, "GET", "/volume.tar", auth)[0] == 404


def test_the_volume_step_runs_in_the_session_s_vm(tmp_path):
    log = tmp_path / "argv"
    tool = tmp_path / "capsem"
    tool.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {log}\n')
    tool.chmod(0o755)
    router = tmp_path / "router.sock"
    router.touch()
    sandbox = capsem.Capsem(capsem.Options(image="i", router=router, capsem=tool))
    sandbox.save_volume("oak-vm", "tok")
    argv = log.read_text().splitlines()
    assert argv[:2] == ["exec", "oak-vm"]
    assert argv[2].endswith(f" volume tok {capsem.boxrouter.PORT}")


def test_the_volume_is_saved_before_the_vm_goes_and_kept_before_results_land(tmp_path, monkeypatch):
    order = []

    class Server:
        port, preface, hello_done, token, upload_secs = 1, "p", True, "", 0.0
        deleted = ()

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def close(self):
            order.append("close")

        def stop(self):
            order.append("stop")

        def keep_volume(self):
            order.append("keep")

        def unpack(self, results):
            order.append("unpack")
            return 0

    @contextlib.contextmanager
    def registered(router, services, preface=None):
        yield "tok"
        order.append("unregister")

    monkeypatch.setattr(capsem, "ControlServer", Server)
    monkeypatch.setattr(capsem, "registered", registered)
    monkeypatch.setattr(
        capsem.landing, "install", lambda results, kept, deleted: order.append("install")
    )
    tool = _tool(tmp_path, "exit 0")
    router = tmp_path / "router.sock"
    router.touch()
    sandbox = capsem.Capsem(capsem.Options(image="i", router=router, capsem=tool))
    monkeypatch.setattr(sandbox, "save_volume", lambda name, token: order.append("volume"))
    monkeypatch.setattr(sandbox, "delete", lambda name: order.append("delete"))
    work = tmp_path / "work"
    work.mkdir()
    with sandbox.session(["true"], work=work, network=Network.NONE):
        pass
    assert order == [
        "close",
        "volume",
        "delete",
        "unregister",
        "stop",
        "keep",
        "unpack",
        "install",
    ]


def test_nothing_of_the_results_arrives_once_the_session_closed(tmp_path):
    # A turn still running after the stage's time sends results too late to count.
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        server.close()
        assert _request(server.port, "PUT", "/out/0", auth, b"x")[0] == 409
        assert _post(server.port, "/done", auth, b'{"rc": 0}')[0] == 409
        assert server.done is None
        assert _put_volume(server, auth, b"later") == 201
        report = {"complete": True, "sha256": hashlib.sha256(b"later").hexdigest()}
        assert _post(server.port, "/volume-done", auth, json.dumps(report).encode())[0] == 204
    server.keep_volume()
    assert (tmp_path / "volume.tar").read_bytes() == b"later"


def test_a_volume_the_guest_could_not_restore_is_removed(tmp_path):
    (tmp_path / "volume.tar").write_bytes(b"bad")
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        body = json.dumps({"complete": False, "drop": True}).encode()
        assert _post(server.port, "/volume-done", auth, body)[0] == 204
    server.keep_volume()
    assert not (tmp_path / "volume.tar").exists()


def test_a_volume_over_its_limit_is_not_served(tmp_path):
    # A stage that shares the work folder could leave a huge file there.
    with open(tmp_path / "volume.tar", "wb") as f:
        f.truncate((1 << 20) + 1)
    server, _ = _server(tmp_path)
    with server:
        auth = _auth(server)
        assert _request(server.port, "GET", "/volume.tar", auth)[0] == 404


def _tool(tmp_path, script: str, *, answers: str = "") -> Path:
    """A stand-in for the Capsem CLI that logs each call to `calls` and runs `script`. A VM's
    network probe prints `answers`."""
    tool = tmp_path / "capsem"
    (tmp_path / "answers").write_text(f"{answers}probed\n")
    answer = f"echo probe >> {tmp_path}/calls; cat {tmp_path}/answers; exit"
    probe = f'case "$3" in python3*) {answer};; esac'
    tool.write_text(f'#!/bin/sh\n{probe}\necho "$@" >> {tmp_path}/calls\n{script}\n')
    tool.chmod(0o755)
    return tool


def test_a_vm_still_setting_up_when_create_gives_up_is_waited_for(tmp_path, monkeypatch):
    # Capsem answers create with an error once its HTTP deadline passes, while the VM goes on
    # setting up; under a busy disk that is most creations.
    monkeypatch.setattr(capsem, "READY_POLL", 0)
    tool = _tool(
        tmp_path,
        'case "$1" in\n'
        "  create) exit 1;;\n"
        f"  exec) n=$(cat {tmp_path}/n 2>/dev/null || echo 0); echo $((n+1)) > {tmp_path}/n;"
        " [ $n -ge 2 ];;\n"
        "esac",
    )
    sandbox = capsem.Capsem(capsem.Options(image="i", router=tmp_path, capsem=tool))
    name = sandbox.create(tmp_path / "work", tmp_path / "lock")
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[0] == f"info --json {sandbox.base}"
    assert calls[1].split()[:3] == ["create", "-n", name]
    assert calls[2:5] == [f"exec {name} true"] * 3


def test_a_vm_that_never_gets_ready_is_deleted_and_created_again(tmp_path, monkeypatch):
    monkeypatch.setattr(capsem, "READY_POLL", 0)
    monkeypatch.setattr(capsem, "READY_WAIT", 0)
    tool = _tool(tmp_path, '[ "$1" = delete ] || exit 1')
    sandbox = capsem.Capsem(capsem.Options(image="i", router=tmp_path, capsem=tool))
    with pytest.raises(errors.Error):
        sandbox.create(tmp_path / "work", tmp_path / "lock")
    calls = [c.split()[0] for c in (tmp_path / "calls").read_text().splitlines()]
    assert calls == ["info", "create", "exec", "delete", "create", "exec", "delete"]


def _based(tmp_path, *, born: float | None = None, fails: str = "none"):
    """A sandbox whose stand-in Capsem holds a base born at `born`, or none, and fails `fails`."""
    labels = {} if born is None else {capsem.BORN: str(int(born))}
    (tmp_path / "info").write_text(json.dumps({"name": capsem.BASE_PREFIX, "labels": labels}))
    known = "false" if born is None else f"cat {tmp_path}/info"
    tool = _tool(
        tmp_path,
        f'case "$1" in\n  info) {known};;\n  list) echo id;;\n  {fails}) exit 1;;\nesac',
    )
    sandbox = capsem.Capsem(capsem.Options(image="i", router=tmp_path, capsem=tool))

    def calls() -> list[str]:
        return [c.split()[0] for c in (tmp_path / "calls").read_text().splitlines()]

    return sandbox, calls


def test_the_first_vm_is_kept_as_the_base_before_a_session_uses_it(tmp_path):
    sandbox, calls = _based(tmp_path)
    name = sandbox.create(tmp_path / "work", tmp_path / "lock")
    assert calls() == ["info", "create", "probe", "exec", "fork"]
    fork = (tmp_path / "calls").read_text().splitlines()[-1].split()
    assert fork[-2:] == [name, sandbox.base]
    assert not sandbox.base.startswith(capsem.VM_PREFIX)


def test_a_vm_is_a_copy_of_the_base_with_labels_of_its_own(tmp_path):
    sandbox, calls = _based(tmp_path, born=time.time())
    name = sandbox.create(tmp_path / "work", tmp_path / "lock")
    assert calls() == ["info", "fork", "resume", "exec"]
    fork = (tmp_path / "calls").read_text().splitlines()[1]
    assert fork.endswith(f"{sandbox.base} {name}")
    assert f"{capsem.LOCK}={tmp_path}/lock" in fork and f"{capsem.LABEL}=" in fork


@pytest.mark.parametrize("step", ["fork", "resume", "exec"])
def test_a_base_that_cannot_be_copied_is_dropped_and_the_vm_made_from_the_image(tmp_path, step):
    sandbox, _ = _based(tmp_path, born=time.time(), fails=step)
    name = sandbox.create(tmp_path / "work", tmp_path / "lock")
    lines = (tmp_path / "calls").read_text().splitlines()
    copied = lines.index(f"delete {name}")
    assert lines[copied + 1] == f"delete {sandbox.base}"
    assert lines[copied + 2].startswith(f"create -n {name} ")


def test_an_old_base_is_replaced(tmp_path):
    sandbox, calls = _based(tmp_path, born=time.time() - capsem.BASE_AGE - 60)
    sandbox.create(tmp_path / "work", tmp_path / "lock")
    assert calls() == ["info", "delete", "create", "probe", "exec", "fork"]


REFUSED = "'HTTP/1.1 403 Forbidden\\r\\nconnection: close\\r\\n\\r\\n'\n"
OPEN = "'HTTP/1.1 301 Moved Permanently\\r\\nServer: cloudflare\\r\\n\\r\\n'\n"
HOST_403 = "'HTTP/1.1 403 Forbidden\\r\\nServer: cloudflare\\r\\n\\r\\n'\n"


@pytest.mark.parametrize("answers", ["", REFUSED, REFUSED * 2])
def test_a_vm_refused_every_public_address_is_used(tmp_path, answers):
    tool = _tool(tmp_path, '[ "$1" != info ]', answers=answers)
    sandbox = capsem.Capsem(capsem.Options(image="i", router=tmp_path, capsem=tool))
    assert sandbox.create(tmp_path / "work", tmp_path / "lock")


@pytest.mark.parametrize("answers", [OPEN, REFUSED + OPEN, HOST_403])
def test_a_vm_that_reaches_the_internet_is_deleted_and_never_becomes_the_base(tmp_path, answers):
    tool = _tool(tmp_path, '[ "$1" != info ]', answers=answers)
    sandbox = capsem.Capsem(capsem.Options(image="i", router=tmp_path, capsem=tool))
    with pytest.raises(errors.ConfigError, match="reaches the internet"):
        sandbox.create(tmp_path / "work", tmp_path / "lock")
    calls = [c.split()[0] for c in (tmp_path / "calls").read_text().splitlines()]
    assert calls == ["info", "create", "probe", "delete"]


@pytest.mark.parametrize(("age", "kept"), [(0, True), (capsem.BASE_AGE + 60, False)])
def test_garbage_collection_deletes_only_old_bases(tmp_path, age, kept):
    sandbox, calls = _based(tmp_path, born=time.time() - age)
    sandbox.collect_garbage(force=True)
    assert ("delete" not in calls()) is kept


def test_each_image_and_size_has_a_base_of_its_own(tmp_path):
    tool = _tool(tmp_path, "")
    first = capsem.Options(image="i", router=tmp_path, capsem=tool)
    changes = ({"image": "j"}, {"ram_gb": 9}, {"cpus": 9})
    others = [dataclasses.replace(first, **change) for change in changes]
    assert len({capsem.Capsem(o).base for o in (first, *others)}) == 4


def test_a_session_times_its_vm_s_creation_upload_and_teardown_apart_from_waits(
    tmp_path, monkeypatch
):
    now = [100.0]
    monkeypatch.setattr(capsem.time, "monotonic", lambda: now[0])
    queue = capsem.slots.Queue()

    class Server:
        port, preface, hello_done, token, upload_secs = 1, "p", False, "", 2.5
        deleted = ()

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def close(self):
            now[0] += 3.0

        def stop(self):
            pass

        def keep_volume(self):
            pass

        def unpack(self, results):
            now[0] += 1.0
            return 0

    @contextlib.contextmanager
    def registered(router, services, preface=None):
        yield "tok"

    def create(work, lock):
        # Four seconds waiting for the creation turn count as queueing, not creation.
        queue.waited += 4.0
        now[0] += 10.0
        return "oak-vm"

    monkeypatch.setattr(capsem, "ControlServer", Server)
    monkeypatch.setattr(capsem, "registered", registered)
    monkeypatch.setattr(capsem.landing, "install", lambda results, kept, deleted: None)
    tool = tmp_path / "capsem"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    router = tmp_path / "router.sock"
    router.touch()
    sandbox = capsem.Capsem(capsem.Options(image="i", router=router, capsem=tool))
    monkeypatch.setattr(sandbox, "collect_garbage", lambda **kw: None)
    monkeypatch.setattr(sandbox, "create", create)
    monkeypatch.setattr(sandbox, "delete", lambda name: None)
    work = tmp_path / "work"
    work.mkdir()
    queued = capsem.slots.QUEUE.set(queue)
    try:
        with sandbox.session(["true"], work=work, network=Network.NONE):
            now[0] += 60.0
    finally:
        capsem.slots.QUEUE.reset(queued)
    assert queue.phases == {"create": 6.0, "upload": 2.5, "teardown": 4.0}


def test_the_control_server_times_the_upload_of_the_session_s_files(tmp_path):
    server, _ = _server(tmp_path)
    assert server.upload_secs == 0.0
    with server:
        status, body = _request(server.port, "GET", "/in.tar", _auth(server))
    assert status == 200 and body
    assert server.upload_secs > 0.0


def test_a_hidden_path_is_refused_unless_oakagent_opened_it(tmp_path):
    home = tmp_path / "home"
    cache, private = home / "cargo", home / "corpora/private"
    for folder in (cache / "crate", private / "text", home / "runs/work/input"):
        folder.mkdir(parents=True)
    (home / "env").write_text("GITHUB_TOKEN=canary")
    (tmp_path / "tool").mkdir()
    hidden, work = [home, private], home / "runs/work"

    def refused(path, *opened):
        return capsem.exposed([path], hidden, [work, *opened]) == [path]

    assert refused(home / "env", cache) and refused(home) and refused(private, cache)
    # A folder above another hidden one opens nothing in it, whether hidden itself or not.
    assert refused(private / "text", home / "corpora") and refused(home / "env", tmp_path)
    assert not refused(cache / "crate", cache) and not refused(private / "text", private)
    assert not refused(work / "input") and not refused(tmp_path / "tool")


def test_a_session_that_would_send_a_hidden_path_makes_no_vm(tmp_path):
    home = tmp_path / "home"
    work = home / "runs/work"
    (home / "cargo").mkdir(parents=True)
    work.mkdir(parents=True)
    (home / "env").write_text("GITHUB_TOKEN=canary")
    (home / "cargo/link").symlink_to(home / "env")
    sandbox = capsem.Capsem(
        capsem.Options(image="i", router=tmp_path, capsem=_tool(tmp_path, "exit 0"))
    )
    for path in (home / "env", home / "cargo/link", home / "cargo/../env"):
        with (
            pytest.raises(errors.Error, match="does not send a hidden path"),
            sandbox.session(
                ["true"],
                work=work,
                readonly=[path],
                network=Network.NONE,
                hidden=[home],
                opened=[home / "cargo"],
            ),
        ):
            pass
    assert not (tmp_path / "calls").exists()


def test_results_nested_too_deep_are_refused(tmp_path):
    server, _ = _server(tmp_path)
    joined = tmp_path / "out.tar"
    with tarfile.open(joined, "w") as tar:
        tar.addfile(tarfile.TarInfo("0/" + "a/" * 1500 + "f"))
    (tmp_path / "results").mkdir()
    with pytest.raises(errors.Error, match="deep"):
        server._extract(joined, tmp_path / "results")
