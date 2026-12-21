import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from oakagent.basis import events

WRITER = """
import sys
from pathlib import Path
from oakagent.basis import events
for n in range(int(sys.argv[2])):
    events.append(Path(sys.argv[1]), "step", {"writer": sys.argv[3], "n": n})
"""


def step(state: Path, n: int) -> None:
    events.append(state / events.FILE, "step", {"n": n})


def test_writers_in_several_processes_get_one_seq_each(tmp_path: Path) -> None:
    path = tmp_path / events.FILE
    source = str(Path(events.__file__).parents[2])
    env = os.environ | {"PYTHONPATH": source}
    writers = [
        subprocess.Popen([sys.executable, "-c", WRITER, str(path), "50", str(w)], env=env)
        for w in range(4)
    ]
    assert all(writer.wait(timeout=60) == 0 for writer in writers)
    found = [json.loads(line) for line in path.read_text().splitlines()]
    assert [event["seq"] for event in found] == list(range(1, 201))
    assert {(event["writer"], event["n"]) for event in found} == {
        (str(w), n) for w in range(4) for n in range(50)
    }


def test_a_reader_pages_by_cursor_and_starts_from_the_newest(tmp_path: Path) -> None:
    for n in range(5):
        step(tmp_path, n)
    first = events.page(tmp_path, 0, 2)
    assert [e["n"] for e in first["events"]] == [0, 1] and first["next"] == 2
    rest = events.page(tmp_path, first["next"], 10)
    assert [e["n"] for e in rest["events"]] == [2, 3, 4] and rest["next"] == 5
    assert events.page(tmp_path, 5, 10) == {"events": [], "next": 5, "lost": False}
    newest = events.page(tmp_path, None, 2)
    assert [e["n"] for e in newest["events"]] == [3, 4] and newest["next"] == 5
    event = newest["events"][0]
    assert (event["kind"], event["at"].endswith("+00:00")) == ("step", True)


def test_a_line_cut_short_is_skipped_and_the_next_one_kept_whole(tmp_path: Path) -> None:
    step(tmp_path, 0)
    with (tmp_path / events.FILE).open("a") as handle:
        handle.write('{"seq": 2, "kind": "st')
    step(tmp_path, 1)
    found = events.page(tmp_path, 0, 10)["events"]
    assert [(e["seq"], e["n"]) for e in found] == [(1, 0), (2, 1)]


def test_the_feed_rotates_and_a_cursor_behind_it_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events, "ROTATE_BYTES", 200)
    for n in range(12):
        step(tmp_path, n)
    path = tmp_path / events.FILE
    assert events.older(path).is_file() and path.stat().st_size < 400
    kept = events.page(tmp_path, None, 100)["events"]
    assert [e["seq"] for e in kept] == list(range(kept[0]["seq"], 13)) and kept[0]["seq"] > 1
    behind = events.page(tmp_path, 0, 100)
    assert behind["lost"] and behind["events"] == kept
    # Files removed under a reader: its cursor is ahead of every event, so it starts over.
    path.unlink()
    events.older(path).unlink()
    step(tmp_path, 0)
    reset = events.page(tmp_path, 12, 100)
    assert reset["lost"] and [e["seq"] for e in reset["events"]] == [1]


def test_an_unwritable_feed_does_not_stop_the_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "state").write_text("")
    events.emit(tmp_path / "state", "tick-started")
    assert "event tick-started not recorded" in capsys.readouterr().err


def test_a_field_outside_the_kind_is_not_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events.emit(tmp_path, "tick-ended", outcome="ok", error="token ghp_x in the message")
    events.emit(tmp_path, "unheard-of")
    assert not (tmp_path / events.FILE).exists()
    assert capsys.readouterr().err.count("not recorded") == 2
