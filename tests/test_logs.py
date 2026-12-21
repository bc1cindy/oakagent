from pathlib import Path

import pytest

from oakagent.runtimes import logs


def test_a_tail_read_in_pieces_keeps_whole_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logs, "CHUNK", 7)
    log = tmp_path / "a.log"
    log.write_text("".join(f"entry {n}\n" for n in range(40)))
    assert logs.tail(log, 3) == ["entry 37", "entry 38", "entry 39"]
    assert logs.tail(log, 100) == [f"entry {n}" for n in range(40)]
    monkeypatch.setattr(logs, "MOST_BYTES", 30)
    # Reading stops near the bound; the line it stopped inside is left out.
    assert logs.tail(log, 100) == [f"entry {n}" for n in range(37, 40)]
