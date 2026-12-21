"""Probes of processes and memory, through /proc and `ps`. A probe of one process returns `None`
once the process is gone."""

import contextlib
import ctypes
import os
import re
import shutil
import subprocess
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

_PS_SECONDS = 10
_NIX_PROFILE = Path("/nix/var/nix/profiles/default/bin/nix")
_PROC = Path("/proc")
_PR_SET_DUMPABLE = 4
# The least a pipe holds. One holds 64 KB only while its user's pipes hold under 64 MB in all.
_PIPE = 2 * 4096
# The most a socket holds under the kernel's default limits, which count a buffer twice, and the
# most a TCP one does, whose buffers grow.
_SOCKET = 2 * 212992
_TCP = 10 * 2**20
# A mapping shared between processes with no file behind it: its range, its offset and its inode.
_ANONYMOUS = re.compile(
    rb"^([0-9a-f]+)-([0-9a-f]+) ..\Ss ([0-9a-f]+) \S+ (\d+) +/dev/zero", re.MULTILINE
)


@dataclass(frozen=True)
class Entry:
    """A live process in the `processes` table: its parent, its process group and its start
    time."""

    parent: int
    group: int
    # The start time tells a reused pid apart from the process that held it before.
    started: str


@dataclass(frozen=True)
class Command:
    """A process in the `commands` table: its parent, its age in seconds and its full command
    line."""

    parent: int
    seconds: int
    line: str


def undumpable() -> bool:
    """Marks this process non-dumpable and returns whether `prctl` succeeded.

    The process's /proc files then belong to root, so no process of the same user reads its
    environment or memory, nor traces it.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) == 0


def _kib(text: str, key: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(key + ":"):
            fields = line.split()
            if len(fields) >= 2 and fields[1].isdigit():
                return int(fields[1]) * 1024
    return None


def footprint(pid: int) -> int | None:
    """Returns the resident set with the swapped pages, the page tables, which reading a large
    empty mapping fills, and the least that the process's descriptors hold were each a pipe."""
    root = _PROC / str(pid)
    try:
        status = (root / "status").read_text()
    except OSError:
        return None
    resident = _kib(status, "VmRSS")
    if resident is None:
        return None
    beside = sum(_kib(status, key) or 0 for key in ("VmSwap", "VmPTE"))
    return resident + beside + _descriptors(root / "fd") * _PIPE


def _descriptors(folder: Path) -> int:
    """Returns how many descriptors a process has open. Since Linux 6.2 that is the size of its
    `fd` folder, which was 0 before."""
    try:
        return folder.stat().st_size or len(os.listdir(folder))
    except OSError:
        return 0


def shared(pids: Collection[int]) -> int:
    """Returns the most that `pids` hold together outside every resident set: the buffers of the
    sockets in their own network namespaces, and the pages of their shared mappings, which stay
    held once a process drops them from its own page tables. A mapping counts whole, up to all the
    shared memory of the machine, however many pieces a change of protection cut it into."""
    networks: dict[str, int] = {}
    mappings: dict[bytes, int] = {}
    for pid in pids:
        root = _PROC / str(pid)
        with contextlib.suppress(OSError):
            networks.setdefault(os.readlink(root / "ns/net"), pid)
        with contextlib.suppress(OSError):
            for start, end, offset, inode in _ANONYMOUS.findall((root / "maps").read_bytes()):
                size = int(offset, 16) + int(end, 16) - int(start, 16)
                mappings[inode] = max(mappings.get(inode, 0), size)
    with contextlib.suppress(OSError):
        networks.pop(os.readlink(_PROC / "self/ns/net"), None)
    return sum(map(_buffers, networks.values())) + _held(sum(mappings.values()))


def _buffers(pid: int) -> int:
    """Returns the most the sockets in the network namespace of `pid` hold, one in flight between
    two processes included. The kernel reports what TCP and UDP hold on the whole machine, so an
    idle connection adds little; the other sockets count as full."""
    net = _PROC / str(pid) / "net"
    counts: dict[str, int] = {}
    for name in ("sockstat", "sockstat6"):
        with contextlib.suppress(OSError):
            for line in (net / name).read_text().splitlines():
                kind, *fields = line.split()
                for key, value in zip(fields[::2], fields[1::2], strict=False):
                    counts[kind + key] = int(value)
    tcp = counts.get("TCP:inuse", 0) + counts.get("TCP6:inuse", 0)
    udp = counts.get("UDP:inuse", 0) + counts.get("UDP6:inuse", 0)
    page = os.sysconf("SC_PAGE_SIZE")
    return (
        min(tcp * _TCP, counts.get("TCP:mem", 0) * page)
        + min(udp * _SOCKET, counts.get("UDP:mem", 0) * page)
        + max(0, counts.get("sockets:used", 0) - tcp - udp) * _SOCKET
    )


def _held(mapped: int) -> int:
    if not mapped:
        return 0
    try:
        whole = _kib((_PROC / "meminfo").read_text(), "Shmem")
    except OSError:
        whole = None
    return mapped if whole is None else min(mapped, whole)


def cwd(pid: int) -> Path | None:
    """Returns a process's working folder, which tells which workspace a stray process belongs to.
    Another user's is unreadable."""
    try:
        return (_PROC / str(pid) / "cwd").readlink()
    except OSError:
        return None


def name(pid: int) -> str | None:
    """Returns `comm`, which the kernel cuts to 15 bytes, for a log line. A process can set it
    itself, so it identifies nothing."""
    try:
        return (_PROC / str(pid) / "comm").read_text().strip() or None
    except OSError:
        return None


def memory_level() -> int | None:
    """Returns `MemAvailable` as a percent of `MemTotal`, which counts reclaimable cache as
    available."""
    try:
        text = (_PROC / "meminfo").read_text()
    except OSError:
        return None
    available = _kib(text, "MemAvailable")
    total = _kib(text, "MemTotal")
    if available is None or not total:
        return None
    return min(100, available * 100 // total)


def tasks() -> int | None:
    """Returns the number of threads of this process's real user, the count that Linux holds to
    `RLIMIT_NPROC`."""
    uid = os.getuid()
    total = 0
    for entry in _PROC.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / "status").read_text()
        except OSError:
            continue
        fields = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
        real = fields.get("Uid", "").split()[:1]
        threads = fields.get("Threads", "").strip()
        if real == [str(uid)] and threads.isdigit():
            total += int(threads)
    return total or None


def processes() -> dict[int, Entry]:
    """Returns every live process by pid, read from `ps`, leaving out zombies and `ps` itself.

    A listing that fails or times out returns an empty dict.
    """
    try:
        with subprocess.Popen(
            ["ps", "-axo", "pid=,ppid=,pgid=,stat=,lstart="],
            stdout=subprocess.PIPE,
            text=True,
            env=dict(os.environ, LC_ALL="C"),
        ) as lister:
            reader = lister.pid
            try:
                listing, _ = lister.communicate(timeout=_PS_SECONDS)
            except subprocess.TimeoutExpired:
                lister.kill()
                lister.communicate()
                return {}
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, Entry] = {}
    for line in listing.splitlines():
        fields = line.split(None, 4)
        if len(fields) == 5 and all(f.isdigit() for f in fields[:3]):
            pid = int(fields[0])
            if pid != reader and not fields[3].startswith("Z"):
                table[pid] = Entry(int(fields[1]), int(fields[2]), fields[4].strip())
    return table


def elapsed(value: str) -> int:
    """Returns the seconds in a `ps` elapsed time, written `[[days-]hours:]minutes:seconds`."""
    days, _, clock = value.rpartition("-")
    parts = reversed(clock.split(":"))
    return int(days or 0) * 86400 + sum(int(part) * 60**i for i, part in enumerate(parts))


def commands() -> dict[int, Command]:
    """Returns every process by pid with its age in seconds and its command line, read from `ps`."""
    try:
        listing = subprocess.run(
            ["ps", "-wwaxo", "pid=,ppid=,etime=,command="],
            capture_output=True,
            text=True,
            timeout=_PS_SECONDS,
            env=dict(os.environ, LC_ALL="C"),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    table: dict[int, Command] = {}
    for line in listing.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and fields[0].isdigit() and fields[1].isdigit():
            try:
                table[int(fields[0])] = Command(int(fields[1]), elapsed(fields[2]), fields[3])
            except ValueError:
                continue
    return table


def nix() -> Path | None:
    """Returns the `nix` binary on `PATH` or in the default profile, or `None` where Nix is not
    installed."""
    found = shutil.which("nix")
    if found:
        return Path(found)
    return _NIX_PROFILE if _NIX_PROFILE.exists() else None
