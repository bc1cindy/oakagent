import json

import pytest

from oakagent.basis import errors, store


def test_mutate_rolls_back_on_error(tmp_path):
    disk = store.Disk(tmp_path)
    doc = disk.document("a/b")
    with doc.mutate({"n": 0}) as value:
        value["n"] = 1
    with pytest.raises(RuntimeError), doc.mutate({"n": 0}) as value:
        value["n"] = 2
        raise RuntimeError
    assert doc.read(None) == {"n": 1}
    assert (tmp_path / "a/b.json").exists()


def test_mutate_does_not_change_the_default(tmp_path):
    default = {"n": 0}
    with store.Disk(tmp_path).document("x").mutate(default) as value:
        value["n"] = 1
    assert default == {"n": 0}


def test_mutate_holds_the_lock(tmp_path):
    disk = store.Disk(tmp_path)
    with disk.lock("x"), pytest.raises(errors.Busy), disk.lock("x"):
        pass
    assert (tmp_path / "locks/x").exists()


def test_workdir_unique(tmp_path):
    disk = store.Disk(tmp_path)
    paths = {disk.workdir("runs") for _ in range(50)}
    assert len(paths) == 50
    assert all(p.is_dir() and p.parent == tmp_path / "runs" and len(p.name) == 32 for p in paths)


def test_uuid7_is_version_7_and_sorts_by_time():
    first, second = store.uuid7(), store.uuid7()
    assert first[12] == "7" and first[16] in "89ab"
    assert int(first[:12], 16) <= int(second[:12], 16)


def test_log_appends_json_lines(tmp_path):
    log = store.Disk(tmp_path).log("events/x")
    assert list(log.records()) == []
    log.append({"a": 1})
    log.append({"b": "é"})
    assert list(log.records()) == [{"a": 1}, {"b": "é"}]
    assert len((tmp_path / "events/x.jsonl").read_text().splitlines()) == 2
    json.loads((tmp_path / "events/x.jsonl").read_text().splitlines()[0])


@pytest.mark.parametrize("name", ["../x", "/x", "a/../b"])
def test_names_stay_inside_the_root(tmp_path, name):
    disk = store.Disk(tmp_path)
    for make in (disk.document, disk.log, disk.lock):
        with pytest.raises(errors.Error):
            make(name)


def test_log_never_appends_through_a_planted_link(tmp_path):
    target = tmp_path / "rc"
    target.write_text("mine\n")
    (tmp_path / "events").mkdir()
    (tmp_path / "events/x.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        store.Disk(tmp_path).log("events/x").append({"a": 1})
    assert target.read_text() == "mine\n"


def test_a_log_skips_a_line_a_crash_cut_short(tmp_path):
    log = store.Disk(tmp_path).log("events")
    log.append({"a": 1})
    with log.path.open("a") as f:
        f.write('{"b": 2, "c"\n[1, 2]\n')
    log.append({"d": 3})
    assert list(log.records()) == [{"a": 1}, {"d": 3}]


def test_a_log_returns_a_record_that_holds_a_line_separator(tmp_path):
    log = store.Disk(tmp_path).log("wishes")
    said = [{"text": "a\u2028b"}, {"text": "c\x85d"}, {"text": "e\x0bf"}]
    for record in said:
        log.append(record)
    assert list(log.records()) == said


def test_a_record_after_a_line_a_crash_cut_short_is_kept(tmp_path):
    log = store.Disk(tmp_path).log("wishes")
    log.append({"n": 1})
    with log.path.open("a") as handle:
        handle.write('{"n": 2, "te')
    log.append({"n": 3})
    assert list(log.records()) == [{"n": 1}, {"n": 3}]
