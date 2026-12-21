"""Subprocesses bounded in time, silence, memory and disk, with every descendant reaped."""

import contextlib
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from oakagent.basis import clock, disk, errors, host, log

# A command runs as itself, never through a shell that would read the rest as a script.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "env", "busybox", "eval"})

# The process registry: the only module-level mutable state in the package.
_CHILDREN: set[int] = set()
_CHILDREN_LOCK = threading.RLock()
_HELD: dict[int, dict[int, int]] = {}
_SHED = [0.0]

_TOOL_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")

_CENSUS_SECONDS = 2
# A stage stops at its second process killed for memory. A kill of the stage itself stops it at
# once.
KILLS = 2
_SHED_PAUSE_SECONDS = 10
_MB = 1024**2
_GB = 1024**3
# The least a process holds for its kill to help a machine short of memory. Below it the shortage is
# not the stages', and a kill would only lose a review.
_WORTH = 64 * _MB
# `_ROOM` is the room for a bounded run's processes over the ones its user already runs. The kernel
# counts threads, which builds and test runners start by the hundred.
_ROOM = 4096
_RESERVED = 256
# A bounded run keeps the last `_TAIL` bytes of each output, and is stopped once its output passes
# `_OUTPUT_LIMIT`, so a pull request's tests fill neither memory nor the disk with it.
_TAIL = 8 * _MB
_OUTPUT_LIMIT = _GB
# Where the kernel must kill for memory, as under a service's `MemoryMax`, `_VICTIM` has it take a
# bounded run before oakagent.
_VICTIM = 500
_BOUNDED = f"""import os, resource, sys
n = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_NPROC, (n, n))
try:
    with open("/proc/self/oom_score_adj", "w") as file:
        file.write("{_VICTIM}")
except OSError:
    pass
os.execvp(sys.argv[2], sys.argv[2:])
"""


@dataclass(frozen=True)
class Limits:
    """The bounds `shed` enforces on one stage: `agent_mb` for the stage's root process,
    `process_mb` for each process it starts, `stage_mb` for their sum, the machine's free-memory
    percent `below_pct`, and the free disk `free_gb`. Make one per stage, since `killed`
    accumulates."""

    process_mb: int
    agent_mb: int
    stage_mb: int
    below_pct: int
    free_gb: float
    # The processes these limits killed, across every run they bound.
    killed: list[str] = field(default_factory=list, compare=False)


@dataclass(frozen=True)
class Completed:
    """A finished run's exit code and decoded output. Both outputs are empty for a run that
    logged to a file."""

    code: int
    out: str
    err: str


def more_files(want: int = 65536) -> int:
    """Raises this process's soft limit on open files toward `want`, within its hard limit, and
    returns the limit it got. A session's proxy and relays hold several descriptors for every
    connection its tools open at once, and 1024, a common default, runs out in one `npm ci`."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    if soft == resource.RLIM_INFINITY or soft >= target:
        return soft
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ValueError, OSError):
        return soft
    return target


def task_cap() -> int | None:
    """Returns the process limit for a bounded run: the count its user runs now plus `_ROOM`, below
    the hard limit, so a fork bomb in a pull request's tests stops there instead of taking every
    process the user may start. Returns `None` where the host cannot count."""
    running = host.tasks()
    if running is None:
        return None
    _, hard = resource.getrlimit(resource.RLIMIT_NPROC)
    cap = running + _ROOM
    if hard != resource.RLIM_INFINITY:
        cap = min(cap, hard - _RESERVED if hard > 2 * _RESERVED else hard)
    return max(cap, 1)


def tool_env(*passed: str, **extra: str) -> dict[str, str]:
    """Returns the environment for a tool, in the sandbox or out: a few of this process's variables,
    never its tokens."""
    names = (*_TOOL_ENV, *passed)
    return {name: os.environ[name] for name in names if name in os.environ} | extra


# Settings git takes from no file, so a pull request's tree or a user's configuration runs no hook,
# file monitor or helper outside the sandbox.
_GIT_SETTINGS = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false"}


def git_env(*passed: str, **extra: str) -> dict[str, str]:
    """Returns `tool_env` for a git command over a pull request's content: no system or global
    configuration, and `_GIT_SETTINGS` over any configuration of the repository's own.

    Git finds no repository by itself: a command meant for one names it with `--git-dir`, and any
    other runs outside every repository. A sandbox may have written a folder above a tree, and the
    `.git` it plants there would otherwise run its filters and hooks on the host."""
    pairs = {
        f"GIT_CONFIG_{kind}_{n}": value
        for n, setting in enumerate(_GIT_SETTINGS.items())
        for kind, value in zip(("KEY", "VALUE"), setting, strict=True)
    }
    return tool_env(
        *passed,
        GIT_DIR=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_COUNT=str(len(_GIT_SETTINGS)),
        **pairs,
        **extra,
    )


def _signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        return
    except PermissionError:
        # Sandboxed descendants can deny group signalling; the child itself is still stopped.
        warnings.warn(
            f"cannot signal process group {pid}; signalling direct child only",
            RuntimeWarning,
            stacklevel=2,
        )
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signum)


def _kill(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def _note_descendants(root: int, seen: dict[int, str]) -> set[int]:
    """Adds the descendants of `root` to `seen` and returns the ones running. A detached descendant
    is found by its process group."""
    table = host.processes()
    children: dict[int, list[int]] = {}
    for pid, entry in table.items():
        children.setdefault(entry.parent, []).append(pid)

    def running() -> set[int]:
        return {
            pid for pid, started in seen.items() if pid in table and table[pid].started == started
        }

    stack = [
        *children.get(root, []),
        *running(),
        *(pid for pid, entry in table.items() if entry.group == root != pid),
    ]
    visited: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in visited or pid not in table:
            continue
        visited.add(pid)
        seen.setdefault(pid, table[pid].started)
        stack.extend(children.get(pid, []))
    return running()


def _stop_tree(root: int, seen: dict[int, str]) -> None:
    """Kills until no descendant is left, since one killed while starting another leaves a child no
    census saw."""
    running: set[int] = set()
    for _ in range(5):
        running = _note_descendants(root, seen)
        if not running:
            return
        for pid in running:
            _kill(pid)
        time.sleep(0.2)
    warnings.warn(
        f"descendants of {root} outlived their kill: {sorted(running)}",
        RuntimeWarning,
        stacklevel=2,
    )


def stop_descendants() -> None:
    """Kills every descendant of this process."""
    _stop_tree(os.getpid(), {})


def stop_strays(root: Path) -> None:
    """Kills what a finished session left that could still change `root`: each process that init or
    the user's service manager adopted and that runs inside it. A process whose parent lives on is
    left to that parent."""
    place = root.resolve()
    for _ in range(5):
        table = host.processes()
        adopters = _adopters(table)
        found = [
            pid
            for pid, entry in table.items()
            if pid != os.getpid() and entry.parent in adopters and _runs_in(pid, place)
        ]
        if not found:
            return
        for pid in found:
            _kill(pid)
        time.sleep(0.1)
    warnings.warn(f"processes in {place} outlived their kill", RuntimeWarning, stacklevel=2)


def _adopters(table: Mapping[int, host.Entry]) -> set[int]:
    """Returns the processes an orphan of this one can go to: init and each systemd above this
    process, since a user's service manager adopts the orphans of its services."""
    found, pid = {1}, os.getpid()
    for _ in table:
        if pid not in table:
            break
        pid = table[pid].parent
        if host.name(pid) == "systemd":
            found.add(pid)
    return found


def _runs_in(pid: int, place: Path) -> bool:
    where = host.cwd(pid)
    return where is not None and (where == place or place in where.parents)


def stop_children(signum: int) -> None:
    """Signals the process group of every child. A run whose deadline carries the stop starts no new
    child."""
    with _CHILDREN_LOCK:
        for pid in tuple(_CHILDREN):
            try:
                _signal_group(pid, signum)
            except PermissionError:
                warnings.warn(f"cannot terminate child {pid}", RuntimeWarning, stacklevel=2)


def shed(limits: Limits, *, root: int, running: set[int], place: Path) -> dict[int, str]:
    """Kills the processes that outgrow their bounds or the machine, and returns a description of
    each one killed."""
    sizes = {pid: host.footprint(pid) or 0 for pid in running}
    # The stage's root process grows with its session. The processes it runs are bounded separately.
    bounds = {pid: (limits.agent_mb if pid == root else limits.process_mb) * _MB for pid in sizes}
    over = [pid for pid, size in sizes.items() if size > bounds[pid]]
    outside = ""
    if not over and sum(sizes.values()) + (beside := host.shared(sizes)) > limits.stage_mb * _MB:
        over = [max(sizes, key=lambda pid: sizes[pid])]
        if beside >= _MB:
            outside = f" in a stage holding up to {beside // _MB} MB outside its processes"
    with _CHILDREN_LOCK:
        _HELD[root] = sizes
        level = host.memory_level()
        scarce = level is not None and level < limits.below_pct
        if not over and scarce and time.monotonic() - _SHED[0] > _SHED_PAUSE_SECONDS:
            # Stages within their own bounds can still exhaust the machine, so the largest process
            # of any stage is killed, by the stage that holds it.
            most, largest = max((n, pid) for held in _HELD.values() for pid, n in held.items())
            if most >= _WORTH and largest in sizes:
                over, _SHED[0] = [largest], time.monotonic()
    killed = {}
    for pid in over:
        who = (host.name(pid) or "unknown") + (", the stage itself" if pid == root else "")
        held = f"holding {sizes[pid] // _MB} MB{outside}"
        log.info(f"killed process {pid} ({who}) {held} in {place}")
        _kill(pid)
        killed[pid] = f"{who} {held}"
    return killed


class Command(list[str]):
    """A command line that runs another, `name`, inside a wrapper such as a sandbox."""

    def __init__(self, argv: Sequence[str], *, name: str):
        super().__init__(argv)
        self.name = name


def _scratch() -> IO[bytes]:
    return tempfile.TemporaryFile()


def _census(pid: int, seen: dict[int, str], limits: Limits | None, place: Path) -> None:
    """Notes the processes the run started since the last census. With `limits`, sheds the ones
    using too much memory, and raises `errors.OutOfMemory` once the run itself or `KILLS` processes
    were killed."""
    running = _note_descendants(pid, seen)
    if not limits:
        return
    killed = shed(limits, root=pid, running=running | {pid}, place=place)
    limits.killed.extend(killed.values())
    if pid in killed or len(limits.killed) >= KILLS:
        raise errors.OutOfMemory("killed for memory: " + "; ".join(limits.killed))


def _written(out: IO[bytes], err: IO[bytes] | None) -> int:
    return sum(os.fstat(file.fileno()).st_size for file in (out, err) if file is not None)


def _tail(file: IO[bytes], keep: int | None) -> str:
    size = os.fstat(file.fileno()).st_size
    file.seek(max(0, size - keep) if keep else 0)
    return file.read().decode(errors="replace")


def _completed(code: int, out: IO[bytes], err: IO[bytes] | None, keep: int | None) -> Completed:
    """Returns the run's exit code and output, the last `keep` bytes of each when given. A run
    logged to a file returns no output."""
    if err is None:
        return Completed(code, "", "")
    return Completed(code, _tail(out, keep), _tail(err, keep))


def _reap(
    proc: subprocess.Popen[bytes], seen: dict[int, str], *, tree: bool, owns: Sequence[Path]
) -> None:
    """Ends the run's process group, and with `tree` every descendant it was seen to start, then
    the processes left under each of `owns`. The run is forgotten as a child whatever fails."""
    try:
        _signal_group(proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
        _signal_group(proc.pid, signal.SIGKILL)
        if tree:
            _stop_tree(proc.pid, seen)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired as error:
            raise errors.Error(f"child {proc.pid} did not terminate") from error
    finally:
        try:
            for root in owns:
                stop_strays(root)
        finally:
            with _CHILDREN_LOCK:
                _CHILDREN.discard(proc.pid)
                _HELD.pop(proc.pid, None)


class _Feed:
    """What a command reads as its input: nothing, or the reading end of a pipe a thread fills.

    It is never a file. A command can write to what it was given as input, and to a file on the
    host that is an unbounded place to write outside its work folder; a pipe holds a few pages.
    """

    def __init__(self, text: str | None) -> None:
        self.reader: int | None = None
        if text is None:
            return
        data = text.encode()
        self.reader, writer = os.pipe()

        def fill() -> None:
            # A command that ends without reading all of its input closes the pipe under the write.
            with contextlib.suppress(OSError), os.fdopen(writer, "wb") as pipe:
                pipe.write(data)

        threading.Thread(target=fill, daemon=True).start()

    def fileno(self) -> int:
        return subprocess.DEVNULL if self.reader is None else self.reader

    def close(self) -> None:
        if self.reader is not None:
            os.close(self.reader)
            self.reader = None

    def __enter__(self) -> "_Feed":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    deadline: clock.Deadline | None = None,
    hang: float | None = None,
    limits: Limits | None = None,
    stdin: str | None = None,
    log: Path | None = None,
    alive: Callable[[], float] | None = None,
    owns: Sequence[Path] = (),
    most: int | None = None,
) -> Completed:
    """Runs `argv` in its own session. Raises `TimedOut` on a timeout, `Stalled` on a hang,
    `Expired` on the deadline or a stop, and `OutOfMemory` once `limits` killed the run or `KILLS`
    of its processes. With `limits`, the run and its descendants also start at most `task_cap()`
    processes, its output is cut to its last `_TAIL` bytes, and output past `_OUTPUT_LIMIT` stops
    it with `errors.Error`, as a disk about to fill does. Output past `most` bytes raises
    `errors.TooLarge` before any of it is read into memory."""
    if deadline is not None:
        deadline.remaining()
    started = time.monotonic()
    name = argv.name if isinstance(argv, Command) else Path(argv[0]).name
    place = cwd or Path()
    with contextlib.ExitStack() as files:
        out = files.enter_context(disk.created(log) if log else _scratch())
        err = None if log else files.enter_context(_scratch())
        feed = files.enter_context(_Feed(stdin))
        with _CHILDREN_LOCK:
            if deadline is not None:
                deadline.remaining()
            cap = task_cap() if limits else None
            bounded = [sys.executable, "-I", "-c", _BOUNDED, str(cap)] if cap else []
            proc = subprocess.Popen(
                [*bounded, *argv],
                cwd=cwd,
                env=None if env is None else dict(env),
                stdin=feed.fileno(),
                stdout=out,
                stderr=subprocess.STDOUT if err is None else err,
                start_new_session=True,
            )
            _CHILDREN.add(proc.pid)
        # The child holds its own copy of the reading end.
        feed.close()
        last_change, last_size = started, 0
        seen: dict[int, str] = {}
        census = 0.0
        try:
            while proc.poll() is None:
                current = time.monotonic()
                size = _written(out, err)
                if size != last_size:
                    last_size, last_change = size, current
                if most is not None and size > most:
                    break
                if limits and shutil.disk_usage(place).free < limits.free_gb * _GB:
                    raise errors.Error("disk nearly full; stage stopped")
                if limits and size > _OUTPUT_LIMIT:
                    raise errors.Error(
                        f"{name} wrote more than {_OUTPUT_LIMIT // _MB} MB of output"
                    )
                if deadline is not None:
                    deadline.remaining()
                if timeout is not None and current - started >= timeout:
                    raise errors.TimedOut(f"{name} ran past {timeout:g}s")
                progress = max(last_change, alive()) if alive else last_change
                if hang and current - progress >= hang:
                    raise errors.Stalled(f"{name} made no progress for {hang:g}s")
                if (hang or limits) and current - census >= _CENSUS_SECONDS:
                    census = current
                    _census(proc.pid, seen, limits, place)
                time.sleep(0.1)
            if most is not None and _written(out, err) > most:
                raise errors.TooLarge(f"{name} wrote more than {most // _MB} MB of output")
            if deadline is not None and deadline.stopped:
                raise errors.Expired("the run was stopped")
            return _completed(proc.returncode, out, err, _TAIL if limits else None)
        finally:
            _reap(proc, seen, tree=bool(hang or limits), owns=owns)
