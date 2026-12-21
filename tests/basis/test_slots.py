import threading
import time
from pathlib import Path

import pytest

from oakagent.basis import clock, errors
from oakagent.basis.sandbox import slots


def test_no_more_guests_run_at_once_than_the_slots(tmp_path: Path):
    inside, most, lock = [0], [0], threading.Lock()

    def session() -> None:
        with slots.slot(tmp_path / "locks", 2, pause=0.01):
            with lock:
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            threading.Event().wait(0.05)
            with lock:
                inside[0] -= 1

    threads = [threading.Thread(target=session) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most[0] == 2
    with pytest.raises(errors.Busy), slots.slot(tmp_path / "locks", 1):
        raise errors.Busy("a session's own error passes through")


def test_a_wait_for_a_slot_keeps_to_the_deadline_and_the_stop(tmp_path: Path):
    told: list[str] = []
    with slots.slot(tmp_path / "locks", 1):
        queue = slots.Queue(clock.Deadline(0.2), lambda: told.append("waiting"))
        began = time.monotonic()
        with pytest.raises(errors.Expired), slots.slot(tmp_path / "locks", 1, 0.01, queue):
            pass
        assert told == ["waiting"] and 0.15 < queue.waited < 1 and time.monotonic() - began < 1
        stop = threading.Event()
        stop.set()
        stopped = slots.Queue(clock.Deadline(60, stop=stop))
        with pytest.raises(errors.Expired), slots.slot(tmp_path / "locks", 1, 5, stopped):
            pass
        assert time.monotonic() - began < 2


def test_the_thread_queue_counts_the_wait_for_a_slot(tmp_path: Path):
    queue = slots.Queue(clock.Deadline(10))
    token = slots.QUEUE.set(queue)
    try:
        holder = threading.Thread(target=lambda: _hold(tmp_path / "locks", 0.2))
        holder.start()
        time.sleep(0.05)
        with slots.slot(tmp_path / "locks", 1, 0.01):
            pass
        holder.join()
    finally:
        slots.QUEUE.reset(token)
    assert 0.05 < queue.waited < 1


def _hold(folder: Path, seconds: float) -> None:
    with slots.slot(folder, 1):
        time.sleep(seconds)
