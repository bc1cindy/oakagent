import json
import multiprocessing
from pathlib import Path
from unittest import mock

import pytest

import chained
from oakagent.basis import audit, disk


def test_an_altered_removed_or_reordered_record_breaks_the_chain(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    assert audit.verify(log) == {
        "records": 0,
        "intact": True,
        "broken_at": None,
        "head": audit.GENESIS,
        "rotated": None,
        "state": "intact",
        "pending": 0,
        "unreadable": 0,
        "torn": [],
    }
    for n in range(3):
        audit.append(log, audit.write("POST", f"/comments/{n}", {"n": n}, "sent"))
    whole = log.read_text().splitlines()
    checked = audit.verify(log)
    assert checked["intact"] and checked["records"] == 3
    assert checked["head"] == json.loads(whole[-1])["hash"]

    edited = json.loads(whole[1]) | {"outcome": "failed"}
    for lines, broken in (
        ([whole[0], json.dumps(edited), whole[2]], 2),
        ([whole[0], whole[2]], 2),
        ([whole[1], whole[0], whole[2]], 1),
        ([whole[0], "not json", whole[2]], 2),
    ):
        log.write_text("\n".join(lines) + "\n")
        found = audit.verify(log)
        assert (found["intact"], found["broken_at"]) == (False, broken)
    assert audit.summary(found).startswith("audit log: 2 records, broken at line 2")


def test_a_rotated_log_starts_with_a_link_to_the_part_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit, "ROTATE_BYTES", 400)
    heads = []
    for n in range(6):
        heads.append(audit.append(log, audit.write("POST", f"/comments/{n}", {"n": n}, "sent")))
    first = json.loads(log.read_text().splitlines()[0])
    before = audit.verify(audit.older(log))
    assert first["prev"] == before["head"] and first["rotated"] == before["records"]
    checked = audit.verify(log)
    assert checked["intact"] and checked["head"] == heads[-1]["hash"]
    assert checked["rotated"] == {
        "records": first["rotated"],
        "head": first["prev"],
        "link": "kept",
    }
    # A part kept that starts with a link of its own lost the part before it in turn.
    kept = json.loads(audit.older(log).read_text().splitlines()[0])
    assert checked["state"] == ("unverified" if "rotated" in kept else "intact")
    # Every record since the first is counted, the link included.
    assert checked["records"] == len(log.read_text().splitlines()) + first["rotated"]

    whole = audit.older(log).read_text().splitlines()
    audit.older(log).write_text("\n".join(whole[:-1]) + "\n")
    assert (audit.verify(log)["intact"], audit.verify(log)["broken_at"]) == (False, 1)
    audit.older(log).write_text("\n".join(whole) + "\n")
    audit.older(log).unlink()
    unkept = audit.verify(log)
    assert unkept["intact"] and unkept["state"] == "unverified"
    assert unkept["rotated"] and unkept["rotated"]["link"] == "missing"
    assert "predecessor not kept: not verified" in audit.summary(unkept)
    pinned = audit.verify(log, {first["rotated"]: first["prev"]})
    assert pinned["state"] == "intact" and pinned["rotated"]
    assert pinned["rotated"]["link"] == "pinned"
    assert audit.verify(log, {first["rotated"]: audit.GENESIS})["broken_at"] == 1


def test_a_forged_history_that_starts_with_a_link_is_not_verified(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    real = [audit.append(log, audit.write("POST", f"/c/{n}", {"n": n}, "sent")) for n in range(3)]
    link = audit.sealed({"at": "2026-01-01T00:00:00+00:00", "rotated": 2}, "f" * 64)
    forged = audit.sealed(audit.write("POST", "/c/x", {}, "sent"), link["hash"])
    log.write_text(audit.canonical(link) + "\n" + audit.canonical(forged) + "\n")
    found = audit.verify(log)
    assert found["intact"] and found["state"] == "unverified"
    # A head a dashboard pinned before the forgery breaks it.
    assert audit.verify(log, {3: real[-1]["hash"]})["state"] == "broken"


def test_a_pin_inside_the_file_checks_the_record_at_its_count(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    heads = [audit.append(log, audit.write("POST", f"/c/{n}", {"n": n}, "sent")) for n in range(3)]
    assert audit.verify(log, {2: heads[1]["hash"]})["state"] == "intact"
    found = audit.verify(log, {2: heads[2]["hash"]})
    assert (found["state"], found["broken_at"]) == ("broken", 2)


def test_a_pin_past_the_last_record_finds_the_log_cut(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    heads = [audit.append(log, audit.write("POST", f"/c/{n}", {"n": n}, "sent")) for n in range(3)]
    log.write_text("".join(line + "\n" for line in log.read_text().splitlines()[:2]))
    found = audit.verify(log, {3: heads[2]["hash"]})
    assert (found["state"], found["intact"], found["broken_at"]) == ("broken", False, 3)
    assert (found["records"], found["head"]) == (2, heads[1]["hash"])


def test_a_pin_in_the_current_file_leaves_the_part_before_intact(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    audit.rotate(log)
    head = audit.append(log, audit.write("POST", "/c/1", {}, "sent"))["hash"]
    assert audit.verify(log, {3: head})["state"] == "intact"


def test_a_record_the_log_cannot_take_waits_and_is_chained_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    sound = audit.append

    def full(path: Path, record: dict) -> dict:
        raise OSError("no space left on device")

    monkeypatch.setattr(audit, "append", full)
    assert audit.keep(log, audit.write("POST", "/c/1", {}, "sent")) is None
    assert audit.verify(log)["pending"] == 1
    assert "1 pending" in audit.summary(audit.verify(log))
    monkeypatch.setattr(audit, "append", sound)
    audit.keep(log, audit.write("POST", "/c/2", {}, "sent"))
    assert not audit.pending(log).exists()
    paths = [json.loads(line)["path"] for line in log.read_text().splitlines()]
    assert paths == ["/c/0", "/c/1", "/c/2"]
    assert audit.verify(log) | {"head": None} == {
        "records": 3,
        "intact": True,
        "broken_at": None,
        "head": None,
        "rotated": None,
        "state": "intact",
        "pending": 0,
        "unreadable": 0,
        "torn": [],
    }


def test_a_torn_last_line_is_closed_reported_and_never_taken_as_intact(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    for n in range(2):
        audit.append(log, audit.write("POST", f"/c/{n}", {}, "sent"))
    with log.open("a") as handle:
        handle.write('{"at": "2026-11-26T00:00:00", "meth')
    found = audit.verify(log)
    assert (found["intact"], found["state"], found["torn"]) == (True, "unverified", [3])
    audit.append(log, audit.write("POST", "/c/2", {}, "sent"))
    audit.append(log, audit.write("POST", "/c/3", {}, "sent"))
    found = audit.verify(log)
    assert (found["intact"], found["state"], found["torn"], found["records"]) == (
        True,
        "unverified",
        [3],
        6,
    )
    assert "torn at line 3" in audit.summary(found)
    whole = log.read_text().splitlines()
    assert json.loads(whole[3])["torn"] is True
    # A torn line no closing record follows is where the log was altered.
    log.write_text("\n".join([*whole[:3], *whole[4:]]) + "\n")
    assert audit.verify(log)["broken_at"] == 3


def test_a_last_line_that_is_no_record_holds_the_write_pending(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    with log.open("a") as handle:
        handle.write("not a record\n")
    assert audit.keep(log, audit.write("POST", "/c/1", {}, "sent")) is None
    assert audit.verify(log)["broken_at"] == 2


def test_a_log_lost_beside_the_part_it_rotated_into_is_broken(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    for n in range(3):
        audit.append(log, audit.write("POST", f"/c/{n}", {}, "sent"))
    audit.rotate(log)
    audit.append(log, audit.write("POST", "/c/3", {}, "sent"))
    log.unlink()
    lost = audit.verify(log)
    assert (lost["state"], lost["broken_at"], lost["records"]) == ("broken", 1, 0)
    # The log goes on, and still says it does not follow the part kept.
    audit.append(log, audit.write("POST", "/c/4", {}, "sent"))
    assert audit.verify(log)["state"] == "broken"


@pytest.mark.parametrize("rotations", [0, 1])
def test_a_rotation_cut_short_loses_no_record_and_the_next_append_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rotations: int
):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    for _ in range(rotations):
        audit.rotate(log)
    audit.append(log, audit.write("POST", "/c/1", {}, "sent"))
    whole, real = log.read_text(), disk.replace

    def killed(path: Path, data: bytes, **options: int) -> None:
        if path == log:
            raise KeyboardInterrupt
        real(path, data, **options)

    monkeypatch.setattr(audit, "ROTATE_BYTES", 1)
    monkeypatch.setattr(disk, "replace", killed)
    with pytest.raises(KeyboardInterrupt):
        audit.append(log, audit.write("POST", "/c/2", {}, "sent"))
    monkeypatch.setattr(disk, "replace", real)
    assert log.read_text() == whole
    cut = audit.verify(log)
    assert cut["intact"] and cut["state"] == ("unverified" if rotations else "intact")
    audit.append(log, audit.write("POST", "/c/2", {}, "sent"))
    ended = audit.verify(log)
    assert ended["rotated"] and ended["rotated"]["link"] == "kept"
    assert (ended["intact"], ended["records"]) == (True, cut["records"] + 2)


def test_a_pinned_record_replaced_by_a_torn_line_breaks_the_log(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    heads = [audit.append(log, audit.write("POST", f"/c/{n}", {}, "sent")) for n in range(4)]
    whole = log.read_text().splitlines()
    log.write_text("\n".join([*whole[:3], "garbage"]))
    pins = {4: heads[3]["hash"]}
    assert audit.verify(log)["state"] == "unverified"
    assert (audit.verify(log, pins)["state"], audit.verify(log, pins)["broken_at"]) == ("broken", 4)
    # The head a reader was given while that line was torn still holds once it is closed.
    torn = audit.verify(log)
    audit.append(log, audit.write("POST", "/c/4", {}, "sent"))
    assert audit.verify(log, pins)["broken_at"] == 4
    assert audit.verify(log, {torn["records"]: torn["head"]})["state"] == "unverified"


def test_a_pending_record_that_holds_a_line_separator_is_chained_whole(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    waiting = audit.write("POST", "/c/0", {}, "failed: a\u2028b")
    audit.pending(log).write_text(audit.canonical(waiting) + "\n")
    assert audit.verify(log)["pending"] == 1
    audit.append(log, audit.write("POST", "/c/1", {}, "sent"))
    assert audit.verify(log)["records"] == 2


def left(log: Path, path: str) -> None:
    chained.left(log, audit.write("POST", path, {}, "sent"))


def test_a_pending_line_cut_short_swallows_no_record_and_is_reported(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    left(log, "/c/é")
    waiting = audit.pending(log)
    waiting.write_bytes(waiting.read_bytes().split("é".encode())[0] + b"\xc3")
    left(log, "/c/2")
    found = audit.verify(log)
    assert (found["state"], found["pending"], found["unreadable"]) == ("unverified", 2, 1)
    assert "2 pending (1 unreadable)" in audit.summary(found)
    audit.keep(log, audit.write("POST", "/c/3", {}, "sent"))
    assert chained.paths(log) == ["/c/0", "/c/2", "/c/3"]
    found = audit.verify(log)
    assert (found["intact"], found["state"], found["torn"]) == (True, "unverified", [2])
    assert (found["pending"], found["unreadable"]) == (0, 0)


def test_a_full_disk_leaves_the_log_whole_and_the_record_pending(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    whole = log.read_bytes()

    def full(descriptor: int) -> None:
        raise OSError("no space left on device")

    with mock.patch.object(audit.os, "fsync", full):
        assert audit.keep(log, audit.write("POST", "/c/1", {}, "sent")) is None
    assert log.read_bytes() == whole
    audit.keep(log, audit.write("POST", "/c/2", {}, "sent"))
    assert chained.paths(log) == ["/c/0", "/c/1", "/c/2"]
    assert audit.verify(log)["state"] == "intact"


def test_a_record_left_pending_while_another_process_chains_is_kept(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    spawn = multiprocessing.get_context("fork")
    done = spawn.Event()

    def chain() -> None:
        n = 0
        while not done.is_set():
            audit.append(log, audit.write("POST", f"/chained/{n}", {}, "sent"))
            n += 1

    writer = spawn.Process(target=chain)
    writer.start()
    for n in range(300):
        left(log, f"/left/{n}")
    done.set()
    writer.join()
    for _ in range(2):
        audit.append(log, audit.write("POST", "/last", {}, "sent"))
    found = [p for p in chained.paths(log) if p.startswith("/left/")]
    assert found == [f"/left/{n}" for n in range(300)]
    assert audit.verify(log)["state"] == "intact"


def test_pending_records_chained_before_a_crash_are_not_chained_again(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    left(log, "/c/0")
    with (
        mock.patch.object(Path, "unlink", side_effect=chained.Killed),
        pytest.raises(chained.Killed),
    ):
        audit.append(log, audit.write("POST", "/c/1", {}, "sent"))
    assert audit.taken(log).exists() and audit.verify(log)["pending"] == 0
    audit.append(log, audit.write("POST", "/c/2", {}, "sent"))
    assert chained.paths(log) == ["/c/0", "/c/1", "/c/2"]
    assert not audit.taken(log).exists() and audit.verify(log)["state"] == "intact"


def test_a_stop_during_an_append_leaves_the_record_pending(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    with (
        mock.patch.object(audit.os, "fsync", side_effect=SystemExit(0)),
        pytest.raises(SystemExit),
    ):
        audit.keep(log, audit.write("POST", "/c/0", {}, "sent"))
    assert audit.verify(log)["pending"] == 1
    audit.keep(log, audit.write("POST", "/c/1", {}, "sent"))
    assert chained.paths(log) == ["/c/0", "/c/1"]


def test_a_last_record_that_lacks_only_its_newline_is_whole(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    log.write_bytes(log.read_bytes()[:-1])
    assert audit.verify(log)["state"] == "intact"
    audit.append(log, audit.write("POST", "/c/1", {}, "sent"))
    assert chained.paths(log) == ["/c/0", "/c/1"] and audit.verify(log)["state"] == "intact"


def test_a_line_cut_inside_a_character_is_torn_not_an_error(tmp_path: Path):
    log = tmp_path / "audit.jsonl"
    audit.append(log, audit.write("POST", "/c/0", {}, "sent"))
    with log.open("ab") as handle:
        handle.write('{"path":"é'.encode()[:-1])
    assert audit.verify(log)["torn"] == [2]
    audit.append(log, audit.write("POST", "/c/1", {}, "sent"))
    assert audit.verify(log)["state"] == "unverified" and chained.paths(log) == ["/c/0", "/c/1"]


@pytest.mark.parametrize("seed", range(60))
def test_no_record_vanishes_or_repeats_whatever_ends_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
):
    log = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit, "ROTATE_BYTES", 3500)
    kept = chained.live(log, seed)
    found = audit.verify(log)
    waiting = audit._waiting(log, audit.taken(log), audit.pending(log))
    held = chained.paths(log) + [w["path"] for w in waiting if isinstance(w, dict)]
    assert sorted(held) == sorted(kept)
    cut = found["torn"] or found["unreadable"] or audit.verify(audit.older(log))["torn"]
    assert found["state"] == ("unverified" if cut else "intact")
