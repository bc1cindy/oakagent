import contextlib
import os
import resource
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from oakagent.basis import clock, errors, host, process

HOLD_300 = "import time; x=b'x'*300*1024**2; time.sleep(30)"


def limits(
    *,
    process_mb: int = 10**6,
    agent_mb: int = 10**6,
    stage_mb: int = 10**6,
    below_pct: int = 0,
    free_gb: float = 0,
) -> process.Limits:
    return process.Limits(process_mb, agent_mb, stage_mb, below_pct, free_gb)


def test_denied_group_signal_still_terminates_direct_child():
    with (
        patch("oakagent.basis.process.os.killpg", side_effect=PermissionError),
        pytest.warns(RuntimeWarning),
        pytest.raises(errors.Stalled),
    ):
        process.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1)


def test_denied_group_signal_does_not_turn_success_into_failure():
    with (
        patch("oakagent.basis.process.os.killpg", side_effect=PermissionError),
        pytest.warns(RuntimeWarning),
    ):
        done = process.run([sys.executable, "-c", "print('done')"], timeout=20)
    assert done.out.strip() == "done"


def test_output_and_exit_code_are_returned_separately():
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    done = process.run([sys.executable, "-c", code], timeout=20)
    assert (done.code, done.out.strip(), done.err.strip()) == (3, "out", "err")


@pytest.mark.parametrize("given", [None, "in-"])
def test_a_command_is_given_no_file_to_write_as_its_input(given: str | None):
    code = "import os, stat; m = os.fstat(0).st_mode; print(stat.S_ISREG(m))"
    done = process.run([sys.executable, "-c", code], timeout=20, stdin=given)
    assert done.out.strip() == "False"


def test_input_larger_than_a_pipe_reaches_the_child_whole():
    code = "import sys; print(len(sys.stdin.read()))"
    done = process.run([sys.executable, "-c", code], timeout=20, stdin="x" * 500_000)
    assert done.out.strip() == "500000"


def test_a_child_that_reads_none_of_its_input_ends():
    assert process.run(["true"], timeout=20, stdin="x" * 500_000).code == 0


def test_stdin_and_env_reach_the_child():
    code = "import os, sys; print(sys.stdin.read() + os.environ['WIDGET'])"
    done = process.run(
        [sys.executable, "-c", code], timeout=20, stdin="in-", env={"WIDGET": "docs"}
    )
    assert done.out.strip() == "in-docs"


def test_a_silent_process_is_a_hang():
    with pytest.raises(errors.Stalled):
        process.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=20, hang=0.5)


def test_a_stall_names_the_command_a_wrapper_runs():
    argv = process.Command([sys.executable, "-c", "import time; time.sleep(30)"], name="agent")
    with pytest.raises(errors.Stalled, match=r"^agent made no progress"):
        process.run(argv, timeout=20, hang=0.5)
    with pytest.raises(errors.Stalled, match=r"^agent ran past"):
        process.run(argv, timeout=0.5)


def test_what_a_detached_process_starts_later_is_stopped_too(tmp_path: Path):
    note = tmp_path / "pid"
    late = (
        "import subprocess,time; time.sleep(2.6); "
        f"p=subprocess.Popen(['sleep','60']); open({str(note)!r},'w').write(str(p.pid)); "
        "time.sleep(60)"
    )
    root = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-c',{late!r}],start_new_session=True); time.sleep(3.4)"
    )
    process.run([sys.executable, "-c", root], hang=30, timeout=20)
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(int(note.read_text()), 0)


def test_a_server_backgrounded_from_a_group_of_its_own_is_stopped_with_the_stage(tmp_path: Path):
    (tmp_path / "evidence").mkdir()
    # The subshell exits at once, so init adopts the server before any census sees it.
    tool = (
        "import subprocess,time; "
        "subprocess.Popen(['sh','-c','(sleep 600 >/dev/null 2>&1 & echo $! > pid)'],"
        f"cwd={str(tmp_path / 'evidence')!r},start_new_session=True).wait(); time.sleep(2.5)"
    )
    process.run([sys.executable, "-c", tool], cwd=tmp_path, hang=30, timeout=20)
    process.stop_strays(tmp_path)
    time.sleep(0.3)
    server = int((tmp_path / "evidence/pid").read_text())
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(server, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(server, 9)


def test_a_stage_s_orphan_is_stopped_whichever_service_manager_adopted_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    me = os.getpid()
    table = {
        1: host.Entry(0, 1, "a"),
        10: host.Entry(1, 10, "b"),
        11: host.Entry(1, 11, "c"),
        12: host.Entry(10, 12, "d"),
        me: host.Entry(12, me, "e"),
        20: host.Entry(1, 20, "f"),
        21: host.Entry(10, 21, "g"),
        22: host.Entry(11, 22, "h"),
        23: host.Entry(12, 23, "i"),
    }
    names = {1: "systemd", 10: "systemd", 11: "systemd", 12: "bash"}
    stopped: list[int] = []

    def kill(pid: int) -> None:
        stopped.append(pid)
        del table[pid]

    monkeypatch.setattr(host, "processes", lambda: dict(table))
    monkeypatch.setattr(host, "name", names.get)
    monkeypatch.setattr(host, "cwd", lambda pid: tmp_path.resolve() if pid >= 20 else None)
    monkeypatch.setattr(process, "_kill", kill)
    process.stop_strays(tmp_path)
    # 11 is another user's manager, and 12 a shell that still looks after its child.
    assert stopped == [20, 21]


def test_a_process_with_a_live_parent_in_the_stage_dir_is_left_alone(tmp_path: Path):
    visitor = subprocess.Popen(["sleep", "60"], cwd=tmp_path)
    try:
        process.run([sys.executable, "-c", "pass"], cwd=tmp_path, hang=30, timeout=20)
        process.stop_strays(tmp_path)
        assert visitor.poll() is None
    finally:
        visitor.kill()
        visitor.wait()


def test_stop_descendants_kills_what_this_process_started():
    child = subprocess.Popen(["sleep", "60"])
    try:
        process.stop_descendants()
        assert child.wait(timeout=5) == -9
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_a_stage_that_outgrows_its_memory_is_killed_and_stops():
    bounds = limits(process_mb=100, agent_mb=100)
    with pytest.raises(errors.OutOfMemory, match="the stage itself"):
        process.run([sys.executable, "-c", HOLD_300], timeout=20, limits=bounds)
    assert len(bounds.killed) == 1


def test_a_command_killed_for_memory_and_run_again_stops_the_stage_at_the_second_kill():
    again = (
        "import subprocess,sys\n"
        "while True:\n"
        f"    subprocess.run([sys.executable,'-c',{HOLD_300!r}])\n"
    )
    bounds = limits(process_mb=100, agent_mb=600)
    began = time.monotonic()
    with pytest.raises(errors.OutOfMemory, match="killed for memory"):
        process.run([sys.executable, "-c", again], timeout=60, limits=bounds)
    assert len(bounds.killed) == process.KILLS
    assert time.monotonic() - began < 30


def test_a_kill_names_the_process_and_whether_it_was_the_stage_itself():
    with patch("oakagent.basis.log.info") as info, pytest.raises(errors.OutOfMemory):
        process.run(
            [sys.executable, "-c", HOLD_300],
            timeout=20,
            limits=limits(process_mb=100, agent_mb=100),
        )
    assert "the stage itself" in info.call_args_list[0].args[0]
    assert info.call_args_list[0].args[0].startswith("killed process ")


def test_the_stage_itself_has_its_own_bound():
    bounds = limits(process_mb=100, agent_mb=600)
    held = "import time; x=b'x'*300*1024**2; time.sleep(3); print('done')"
    assert process.run([sys.executable, "-c", held], timeout=20, limits=bounds).out.strip() == (
        "done"
    )
    child = f"import subprocess,sys; subprocess.run([sys.executable,'-c',{HOLD_300!r}])"
    with patch("oakagent.basis.log.info") as info:
        process.run([sys.executable, "-c", child], timeout=20, limits=bounds)
    assert "the stage itself" not in info.call_args_list[0].args[0]


def test_scarce_memory_takes_the_largest_process_of_any_stage():
    began = time.monotonic()
    ended: dict[str, int] = {}

    def scarce_once_both_report() -> int:
        return 5 if time.monotonic() - began > 3 else 50

    def stage(name: str, mb: int) -> None:
        code = f"import time; x=b'x'*{mb}*1024**2; time.sleep(6)"
        try:
            ended[name] = process.run(
                [sys.executable, "-c", code], timeout=20, limits=limits(below_pct=10)
            ).code
        except errors.OutOfMemory:
            ended[name] = -9

    with (
        patch("oakagent.basis.host.memory_level", scarce_once_both_report),
        patch.object(process, "_SHED", [0.0]),
    ):
        stages = [
            threading.Thread(target=stage, args=item) for item in (("small", 50), ("large", 300))
        ]
        for thread in stages:
            thread.start()
        for thread in stages:
            thread.join()
    assert ended == {"small": 0, "large": -9}


def test_scarce_memory_spares_stages_that_hold_little():
    """The kill would free nothing and lose the review."""
    with (
        patch("oakagent.basis.host.memory_level", lambda: 5),
        patch.object(process, "_SHED", [0.0]),
    ):
        done = process.run(["sleep", "3"], timeout=20, limits=limits(below_pct=10))
    assert done.code == 0


def test_a_filling_disk_stops_the_stage():
    with pytest.raises(errors.Error, match="disk nearly full"):
        process.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=20,
            limits=limits(free_gb=10**9),
        )


def test_no_child_starts_once_the_run_is_stopped():
    deadline = clock.Deadline(60)
    deadline.stop.set()
    with pytest.raises(errors.Expired):
        process.run([sys.executable, "-c", "pass"], timeout=20, deadline=deadline)


def outlived(deadline: clock.Deadline | None) -> list[Any]:
    """What a sleeping child's run ended in once its children were killed."""
    outcome: list[Any] = []

    def sleep() -> None:
        try:
            outcome.append(
                process.run(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    timeout=20,
                    deadline=deadline,
                )
            )
        except errors.Expired as error:
            outcome.append(error)

    thread = threading.Thread(target=sleep)
    thread.start()
    time.sleep(1)
    if deadline:
        deadline.stop.set()
    process.stop_children(9)
    thread.join(timeout=10)
    return outcome


def test_stop_children_signals_a_running_child():
    assert outlived(None)[0].code == -9


def test_a_stopped_run_raises_expired_once_its_child_is_gone():
    assert isinstance(outlived(clock.Deadline(60))[0], errors.Expired)


def test_log_kept_after_hang(tmp_path: Path):
    log = tmp_path / "agent.log"
    code = "import time; print('partial', flush=True); time.sleep(30)"
    with pytest.raises(errors.Stalled):
        process.run([sys.executable, "-c", code], timeout=20, hang=1, log=log)
    assert log.read_text().strip() == "partial"


def test_log_merges_both_streams_and_returns_no_output(tmp_path: Path):
    log = tmp_path / "agent.log"
    code = "import sys; print('out', flush=True); print('err', file=sys.stderr)"
    done = process.run([sys.executable, "-c", code], timeout=20, log=log)
    assert (done.code, done.out, done.err) == (0, "", "")
    assert sorted(log.read_text().split()) == ["err", "out"]


def test_alive_prevents_hang():
    began = time.monotonic()
    done = process.run(
        [sys.executable, "-c", "import time; time.sleep(2); print('done')"],
        timeout=20,
        hang=1,
        alive=time.monotonic,
    )
    assert done.out.strip() == "done"
    assert time.monotonic() - began >= 2


def test_owns_strays_stopped(tmp_path: Path):
    (tmp_path / "evidence").mkdir()
    tool = (
        "import subprocess,time; "
        "subprocess.Popen(['sh','-c','(sleep 600 >/dev/null 2>&1 & echo $! > pid)'],"
        f"cwd={str(tmp_path / 'evidence')!r},start_new_session=True).wait(); time.sleep(2.5)"
    )
    process.run([sys.executable, "-c", tool], cwd=tmp_path, hang=30, timeout=20, owns=[tmp_path])
    time.sleep(0.3)
    server = int((tmp_path / "evidence/pid").read_text())
    try:
        with pytest.raises(ProcessLookupError):
            os.kill(server, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(server, 9)


def test_an_expired_deadline_raises_expired():
    deadline = clock.Deadline(0)
    with pytest.raises(errors.Expired):
        process.run([sys.executable, "-c", "pass"], deadline=deadline)


def test_deadline_expiring_mid_run_raises_expired():
    with pytest.raises(errors.Expired):
        process.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=20,
            deadline=clock.Deadline(0.5),
        )


def test_a_log_planted_as_a_link_is_replaced_not_written_through(tmp_path: Path):
    target = tmp_path / "rc"
    target.write_text("mine\n")
    log = tmp_path / "agent-continued.log"
    log.symlink_to(target)
    process.run([sys.executable, "-c", "print('out')"], log=log)
    assert target.read_text() == "mine\n"
    assert not log.is_symlink() and log.read_text() == "out\n"


def test_the_open_file_limit_rises_toward_what_a_burst_of_connections_needs(
    monkeypatch: pytest.MonkeyPatch,
):
    limits = {"now": (1024, 1048576)}
    tried: list[int] = []

    def setrlimit(kind: int, value: tuple[int, int]) -> None:
        tried.append(value[0])
        limits["now"] = value

    monkeypatch.setattr(process.resource, "getrlimit", lambda kind: limits["now"])
    monkeypatch.setattr(process.resource, "setrlimit", setrlimit)
    assert process.more_files() == 65536 and tried == [65536]
    limits["now"] = (1024, 4096)
    assert process.more_files() == 4096
    limits["now"] = (100000, 1048576)
    tried.clear()
    assert process.more_files() == 100000 and tried == []


def test_a_bounded_run_cannot_start_processes_past_its_cap(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process, "_ROOM", 20)
    code = (
        "import subprocess\n"
        "started = 0\n"
        "for _ in range(60):\n"
        "    try:\n"
        "        subprocess.Popen(['sleep', '5'])\n"
        "        started += 1\n"
        "    except OSError:\n"
        "        break\n"
        "print(started)\n"
    )
    done = process.run([sys.executable, "-c", code], timeout=60, limits=limits())
    assert int(done.out.strip()) < 60


def test_a_bounded_run_keeps_only_the_tail_of_its_output(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process, "_TAIL", 1000)
    code = "import sys; print('a' * 5000 + 'end'); print('b' * 5000 + 'end', file=sys.stderr)"
    done = process.run([sys.executable, "-c", code], limits=limits(), timeout=20)
    assert len(done.out) == len(done.err) == 1000
    assert done.out.endswith("aend\n") and done.err.endswith("bend\n")
    assert len(process.run([sys.executable, "-c", code], timeout=20).out) > 5000


def test_a_bounded_run_that_floods_its_output_is_stopped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process, "_OUTPUT_LIMIT", 10**6)
    flood = "import sys, time\nwhile True: sys.stdout.write('x' * 65536); time.sleep(0.001)"
    with pytest.raises(errors.Error, match="more than"):
        process.run([sys.executable, "-c", flood], limits=limits(), timeout=20)


def test_an_unbounded_run_keeps_its_users_process_limit():
    code = "import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[1])"
    done = process.run([sys.executable, "-c", code], timeout=20)
    assert int(done.out.strip()) == resource.getrlimit(resource.RLIMIT_NPROC)[1]


def test_git_runs_no_hook_or_monitor_a_tree_configures(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    ran = tmp_path / "ran"
    hooks = tree / ".git/hooks"
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch {ran}\n")
    (hooks / "post-checkout").chmod(0o755)
    config = tree / ".git/config"
    config.write_text(config.read_text() + f"[core]\n\tfsmonitor = touch {ran}\n")
    (tree / "a").write_text("a\n")
    env = process.git_env()
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == os.devnull
    for argv in (["add", "a"], ["status"], ["checkout", "-q", "-b", "other"]):
        assert (
            process.run(["git", "-C", str(tree), f"--git-dir={tree / '.git'}", *argv], env=env).code
            == 0
        )
    assert not ran.exists()


def test_output_past_the_most_a_caller_reads_is_refused_unread():
    flood = "import sys, time\nwhile True: sys.stdout.write('x' * 65536); time.sleep(0.001)"
    with pytest.raises(errors.TooLarge, match="more than 1 MB"):
        process.run([sys.executable, "-c", flood], timeout=20, most=2**20)
    ended = [sys.executable, "-c", "print('x' * 2 ** 21)"]
    with pytest.raises(errors.TooLarge):
        process.run(ended, timeout=20, most=2**20)
    assert len(process.run(ended, timeout=20, most=2**22).out) == 2**21 + 1


def test_a_disk_that_fills_between_two_censuses_stops_the_stage(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process, "_CENSUS_SECONDS", 60)
    free = iter([10**12] * 5)
    usage = type(process.shutil.disk_usage("/"))
    monkeypatch.setattr(process.shutil, "disk_usage", lambda path: usage(0, 0, next(free, 0)))
    began = time.monotonic()
    with pytest.raises(errors.Error, match="disk nearly full"):
        process.run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=20,
            limits=limits(free_gb=1),
        )
    assert time.monotonic() - began < 10


def test_the_kernel_kills_a_bounded_run_before_oakagent():
    shown = [sys.executable, "-c", "print(open('/proc/self/oom_score_adj').read())"]
    own = int(process.run(shown, timeout=20).out)
    assert int(process.run(shown, timeout=20, limits=limits()).out) == max(own, 500)
