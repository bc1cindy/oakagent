import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from oakagent.basis import host


def test_processes_lists_this_process_with_its_parent():
    entry = host.processes()[os.getpid()]
    assert entry.parent == os.getppid()


def test_commands_list_this_process_with_its_age_and_command_line():
    entry = host.commands()[os.getpid()]
    assert entry.parent == os.getppid()
    assert entry.seconds >= 0 and "python" in entry.line.lower()


def test_elapsed_times_count_days_hours_minutes_and_seconds():
    assert host.elapsed("05") == 5
    assert host.elapsed("01:05") == 65
    assert host.elapsed("2-01:00:05") == 2 * 86400 + 3605


def test_nix_is_none_where_nix_is_not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(host.shutil, "which", lambda name: None)
    monkeypatch.setattr(host, "_NIX_PROFILE", tmp_path / "nix")
    assert host.nix() is None
    (tmp_path / "nix").write_text("")
    assert host.nix() == tmp_path / "nix"


def test_probes_read_a_running_process(tmp_path: Path):
    child = subprocess.Popen(["/bin/sleep", "30"], cwd=tmp_path)
    try:
        footprint = host.footprint(child.pid)
        assert footprint is not None and footprint > 0
        assert host.cwd(child.pid) == tmp_path.resolve()
        assert host.name(child.pid) == "sleep"
    finally:
        child.kill()
        child.wait()


def test_the_memory_level_is_a_percentage():
    level = host.memory_level()
    assert isinstance(level, int) and 0 <= level <= 100


def test_a_missing_process_has_no_probes():
    assert host.footprint(2**22 + 12345) is None
    assert host.cwd(2**22 + 12345) is None
    assert host.name(2**22 + 12345) is None


def test_a_ps_that_never_answers_gives_an_empty_table():
    real = subprocess.Popen

    def stuck(argv, **kwargs):
        return real(["sleep", "30"], **kwargs)

    with (
        patch("oakagent.basis.host._PS_SECONDS", 0.2),
        patch("oakagent.basis.host.subprocess.Popen", stuck),
    ):
        assert host.processes() == {}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux's")
def test_oakagent_hides_its_memory_and_environment_from_its_own_children():
    script = (
        "import os, subprocess, sys\n"
        "from oakagent import cli\n"
        "cli.main(['--help'])\n"
        "probe = f\"open('/proc/{os.getpid()}/environ').read()\"\n"
        "child = subprocess.run([sys.executable, '-c', probe], capture_output=True)\n"
        "print('refused' if child.returncode else 'read')\n"
    )
    found = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "OAKAGENT_MODEL_KEY": "synthetic-secret"},
    )
    assert found.stdout.split()[-1] == "refused"


# Each leaves 64 MB held that the resident set of the process does not show.
UNSEEN = {
    "page tables": """
m = mmap.mmap(-1, 32 << 30, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS | 0x4000, prot=1)
m.madvise(mmap.MADV_NOHUGEPAGE)
for at in range(0, 32 << 30, 2 << 20):
    m[at]
""",
    "descriptors": """
resource.setrlimit(resource.RLIMIT_NOFILE, (9000, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
held = [os.open("/dev/null", os.O_RDONLY) for _ in range(8200)]
""",
}


@pytest.mark.parametrize("held", UNSEEN)
def test_a_footprint_counts_what_the_resident_set_leaves_out(held: str):
    code = (
        "import mmap, os, resource, time\n"
        + UNSEEN[held]
        + "\nprint(1, flush=True)\ntime.sleep(30)"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout is not None and child.stdout.readline() == b"1\n"
            assert (host.footprint(child.pid) or 0) > 64 << 20
        finally:
            child.kill()


SPLIT = """
import ctypes
start = ctypes.addressof(ctypes.c_char.from_buffer(m))
for at in range(0, 64 << 20, 1 << 20):
    assert ctypes.CDLL(None).mprotect(ctypes.c_void_p(start + at), 4096, 1) == 0
"""


@pytest.mark.parametrize("then", ["", SPLIT], ids=["whole", "split"])
def test_shared_pages_a_process_dropped_from_its_tables_are_counted(then: str):
    code = (
        "import mmap, time\n"
        "m = mmap.mmap(-1, 64 << 20)\n"
        "m.write(bytes(64 << 20))\n"
        "m.madvise(mmap.MADV_DONTNEED)\n" + then + "\n"
        "print(1, flush=True)\n"
        "time.sleep(30)"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout is not None and child.stdout.readline() == b"1\n"
            assert (host.footprint(child.pid) or 0) < 64 << 20 <= host.shared([child.pid])
        finally:
            child.kill()
    assert host.shared([child.pid]) == 0


def test_idle_connections_count_as_what_the_kernel_reports(tmp_path: Path, monkeypatch):
    (tmp_path / "7/net").mkdir(parents=True)
    said = "sockets: used 8010\nTCP: inuse 8000 orphan 0 tw 0 mem {}\nUDP: inuse 0 mem 0\n"
    monkeypatch.setattr(host, "_PROC", tmp_path)
    for pages, held in ((25, 25 * os.sysconf("SC_PAGE_SIZE")), (10**9, 8000 * host._TCP)):
        (tmp_path / "7/net/sockstat").write_text(said.format(pages))
        assert host._buffers(7) == held + 10 * host._SOCKET
