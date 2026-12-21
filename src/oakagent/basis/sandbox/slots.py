"""The slots that bound how many VM sessions hold memory at once, across processes."""

import contextlib
import contextvars
import dataclasses
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from oakagent.basis import clock, disk, errors, log


@dataclasses.dataclass
class Queue:
    """What a wait for a VM slot keeps to: the stage attempt's `deadline` and stop,
    `waiting`, called when a wait begins, and the seconds `waited` so far. `phases` holds the
    seconds the attempt's sessions spent in each phase a sandbox times, waits left out."""

    deadline: clock.Deadline | None = None
    waiting: Callable[[], None] = lambda: None
    waited: float = 0.0
    phases: dict[str, float] = dataclasses.field(default_factory=dict)

    def phase(self, name: str, secs: float) -> None:
        """Adds `secs` to phase `name`."""
        self.phases[name] = round(self.phases.get(name, 0.0) + secs, 1)


# The queue of the stage attempt this thread runs, which every session it starts waits under.
QUEUE: contextvars.ContextVar[Queue | None] = contextvars.ContextVar("vm_queue", default=None)


@contextlib.contextmanager
def slot(
    folder: Path, slots: int, pause: float = 0.2, queue: Queue | None = None
) -> Iterator[None]:
    """Holds one of `slots` locks in `folder` while the block runs, waiting while every one is
    held, so no more guests than that hold memory at once across processes. The wait keeps to
    the deadline and stop of `queue`, by default the thread's `QUEUE`, and raises
    `errors.Unslotted` past either."""
    queue = queue or QUEUE.get() or Queue()
    folder.mkdir(parents=True, exist_ok=True)
    began: float | None = None
    while True:
        with contextlib.ExitStack() as stack:
            for number in range(max(1, slots)):
                try:
                    stack.enter_context(disk.lock(folder / f"vm-{number}"))
                except errors.Busy:
                    continue
                if began is not None:
                    queue.waited += time.monotonic() - began
                yield
                return
        if began is None:
            began = time.monotonic()
            log.info(f"waiting for one of {slots} VM slots")
            queue.waiting()
        if queue.deadline is None:
            time.sleep(pause)
            continue
        if queue.deadline.stopped or not queue.deadline.left():
            queue.waited += time.monotonic() - began
            raise errors.Unslotted(f"no VM slot of {slots} came free before the run ended")
        queue.deadline.stop.wait(min(pause, queue.deadline.left()))
