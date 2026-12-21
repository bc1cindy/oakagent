import contextlib
import dataclasses
import datetime as dt
import functools
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
from collections import namedtuple
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import fakes
import oakagent
import stages
import world
from fake_github import FakeGitHub
from oakagent import cli, config, ledger, prompts
from oakagent import stages as oak_stages
from oakagent.basis import agents, clock, disk, errors, github, host, once, process, store
from oakagent.basis import config as coreconfig
from oakagent.basis.agents import opencode
from oakagent.basis.stage import Agent
from oakagent.chat import run as chat_run
from oakagent.checks import acks, decisions, description
from oakagent.checks.service import Phase, Service
from oakagent.config import Mode
from oakagent.feedback import harvest, outcomes, replies
from oakagent.ledger import Status
from oakagent.review.context import Context
from oakagent.review.pipeline import Outcome
from oakagent.runtimes import daemon, tick, turns, upkeep
from oakagent.snapshot import Snapshot
from oakagent.stages import hooks

GB = 1024**3


def configured(home: Path, **sections: Any) -> config.Config:
    home.mkdir(parents=True, exist_ok=True)
    disk.write(home / "config.json", {**stages.MINIMAL, **sections})
    return daemon.load(home)


def aged(*paths: Path, days: float = 3) -> None:
    past = time.time() - days * 86400
    for path in paths:
        os.utime(path, (past, past))


def test_build_assembles_the_services_over_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    settings = configured(home, sandbox={"capsem_image": "oak"})
    (home / "github-token").write_text("synthetic-secret\n")
    ctx = daemon.build(home, settings)
    assert isinstance(ctx.store, store.Disk) and ctx.store.root == home / "state"
    assert (ctx.identity.login, ctx.identity.token()) == ("reviewer-bot", "synthetic-secret")
    assert isinstance(ctx.agent.runtime, opencode.OpenCode)
    assert ctx.agent.home == home
    assert ctx.references is None
    assert ctx.mode is Mode.DRY
    assert cast(github.GitHub, ctx.github).user_agent == f"oakagent/{oakagent.__version__}"


def test_a_review_past_the_window_reads_github_under_its_own_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "synthetic-secret")
    ctx = daemon.build(home, configured(home, sandbox={"capsem_image": "oak"}))
    later = ctx.deadline.until(ctx.deadline.end + 600)
    bounded = ctx.within(later)
    assert bounded.deadline is bounded.agent.deadline is later
    assert cast(github.GitHub, bounded.github).deadline is later
    assert cast(github.GitHub, ctx.github).deadline is ctx.agent.deadline is ctx.deadline


def test_agents_get_their_own_crate_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    settings = configured(home, sandbox={"capsem_image": "oak"})
    (home / "github-token").write_text("synthetic-secret\n")
    agent = daemon.build(home, settings).agent
    assert agent.crates == home / "state/cargo-home"


def test_the_home_is_its_user_s_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    settings = configured(home, sandbox={"capsem_image": "oak"})
    (home / "github-token").write_text("synthetic-secret\n")
    home.chmod(0o755)
    daemon.build(home, settings)
    assert home.stat().st_mode & 0o777 == 0o700


def test_a_home_shared_through_an_acl_is_closed_to_others_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.setattr(daemon.disk, "acl", lambda path, default=False: path == home)
    settings = configured(home, sandbox={"capsem_image": "oak"})
    (home / "github-token").write_text("synthetic-secret\n")
    home.chmod(0o775)
    daemon.build(home, settings)
    assert home.stat().st_mode & 0o777 == 0o770


def test_a_forced_mode_overrides_the_configured_one(tmp_path: Path) -> None:
    home = tmp_path / "home"
    configured(home, mode="live", sandbox={"capsem_image": "oak"})
    assert daemon.load(home).mode is Mode.LIVE
    assert daemon.load(home, mode=Mode.DRY).mode is Mode.DRY


def test_a_live_home_with_no_image_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    with pytest.raises(errors.ConfigError, match=r"live mode needs sandbox\.capsem_image"):
        configured(home, mode="live")
    assert daemon.load(home, mode=Mode.DRY).mode is Mode.DRY


def test_the_layout_makes_the_directories_every_command_expects(tmp_path: Path) -> None:
    home = tmp_path / "home"
    upkeep.layout(home)
    upkeep.layout(home)
    assert sorted(str(p.relative_to(home)) for p in home.rglob("*")) == [
        "cache",
        "cache/repos",
        "codex",
        "runs",
        "state",
    ]


def test_sweep_removes_orphan_credentials_and_old_builds_only(tmp_path: Path) -> None:
    home = tmp_path
    old = home / "state/runtime/dead"
    old.mkdir(parents=True)
    (old / "opencode.json").write_text('{"apiKey":"x"}')
    live = home / "state/runtime/live"
    live.mkdir()
    build = home / "runs/acme-widget-pr1/id/stages/s/attempt-1/tmp-target"
    build.mkdir(parents=True)
    (build / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    evidence = home / "runs/acme-widget-pr1/id/evidence"
    evidence.mkdir(parents=True)
    aged(old, build, build.parent)
    upkeep.sweep(home, runtime_age=7200)
    assert not old.exists() and live.exists()
    assert not build.exists() and evidence.exists()


@pytest.mark.parametrize("run", ["runs/acme-widget-pr1/id", "runs/fix/acme-widget-pr1/id"])
def test_sweep_removes_what_old_sessions_downloaded(tmp_path: Path, run: str) -> None:
    old = tmp_path / run / "stages/s/attempt-1"
    fresh = tmp_path / run / "stages/s/attempt-2"
    for attempt in (old, fresh):
        (attempt / ".tmp/elan/toolchains").mkdir(parents=True)
        (attempt / "agent.log").write_text("output")
    aged(old)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert not (old / ".tmp").exists() and (old / "agent.log").exists()
    assert (fresh / ".tmp/elan/toolchains").is_dir()


def test_a_run_that_cannot_be_cleaned_stops_neither_the_others_nor_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    attempts = [tmp_path / f"runs/pr{n}/id/stages/s/attempt-1" for n in range(3)]
    for attempt in attempts:
        (attempt / "repo").mkdir(parents=True)
    broken = tmp_path / "runs/pr1" / ("a" * 32)
    broken.mkdir()
    (broken / "failure.json").write_text("{")
    aged(*attempts)
    real = disk.drop_build_caches

    def drop(root: Path) -> None:
        if root == attempts[1]:
            raise OSError(24, "Too many open files")
        real(root)

    monkeypatch.setattr(disk, "drop_build_caches", drop)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert [(a / "repo").exists() for a in attempts] == [False, True, False]
    said = capsys.readouterr().err
    assert f"{attempts[1]} not cleaned" in said and f"{tmp_path / 'runs/pr1'} not cleaned" in said


def test_sweep_never_follows_an_attempt_a_session_linked_elsewhere(tmp_path: Path) -> None:
    host = tmp_path / "host"
    (host / "repo").mkdir(parents=True)
    (host / "target").mkdir()
    (host / "target/CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55")
    (host / "big").write_bytes(b"x" * (disk.EVIDENCE_LIMIT + 1))
    planted = tmp_path / "home/runs/acme-widget-pr1/id/stages/crosscheck/attempt-x"
    planted.parent.mkdir(parents=True)
    planted.symlink_to(host)
    aged(host)
    upkeep.sweep(tmp_path / "home", runtime_age=7200)
    assert (host / "repo").exists() and (host / "target").exists()
    assert (host / "big").stat().st_size == disk.EVIDENCE_LIMIT + 1


def test_sweep_keeps_newest_run_and_strips_stale_workspaces(tmp_path: Path) -> None:
    pr = tmp_path / "runs/acme-widget-pr1"
    superseded = pr / ("a" * 32)
    superseded.mkdir(parents=True)
    (superseded / "final.json").write_text("{}")
    current = pr / ("b" * 32)
    stale = current / "stages/s/attempt-1"
    (stale / "repo").mkdir(parents=True)
    (stale / "agent.log").write_text("output")
    running = current / "stages/s2/attempt-1"
    (running / "repo").mkdir(parents=True)
    aged(superseded, stale)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert not superseded.exists() and current.exists()
    assert not (stale / "repo").exists() and (stale / "agent.log").exists()
    assert (running / "repo").exists()


def test_sweep_strips_what_an_old_session_left_and_keeps_its_records(tmp_path: Path) -> None:
    folder = tmp_path / "runs/acme-widget-pr1" / started(1) / "stages/review-commit"
    attempt = folder / "attempt-1"
    for name in ("repo", "context", "head", "instructions", "evil/nested"):
        for place in (attempt, folder / "input"):
            (place / name).mkdir(parents=True)
            (place / name / "big").write_bytes(b"x" * 100_000)
    (folder / "beside").mkdir()
    (folder / "beside/big").write_bytes(b"x" * 100_000)
    records = [attempt / "agent.log", attempt / "result.json", folder / "input/candidates.json"]
    records += [folder / "codex.log", folder / "attempt-1.egress.jsonl"]
    records += [folder / "proof/proof-0/head.egress.jsonl"]
    (folder / "proof/proof-0/head").mkdir(parents=True)
    (folder / "proof/proof-0/head/big").write_bytes(b"x" * 100_000)
    for record in records:
        record.write_text("{}")
    aged(attempt, folder / "input", folder)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert sorted(p.name for p in attempt.iterdir()) == ["agent.log", "evil", "result.json"]
    # The harder pass runs in the same tick, so the first must leave the folders as old.
    upkeep.sweep(tmp_path, runtime_age=7200, left=0)
    kept = {path for path in folder.rglob("*") if path.is_file()}
    assert kept == set(records)


def test_sweep_removes_the_working_folders_of_killed_checks(tmp_path: Path) -> None:
    state = tmp_path / "state"
    left = [state / "typos" / started(9), state / "commit-messages" / f"{started(8)}-1"]
    left += [state / "commit-messages" / f"{started(7)}.pristine"]
    quoted, live = state / "conversations" / started(6), state / "typos" / started(0)
    cache = state / "commit-cache" / ("a" * 64)
    for folder in (*left, quoted, live, cache):
        (folder / "input/repo").mkdir(parents=True)
    log = str(quoted / "experiments/e1.log")
    disk.write(state / "conversations.json", {"k": {"experiments": [{"log": log}]}})
    audit = left[1].with_name(f"{left[1].name}.egress.jsonl")
    beside = quoted.with_name(f"{quoted.name}.egress.jsonl")
    for path in (audit, beside):
        path.write_text("{}")
    aged(*left, audit, quoted, beside, cache)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert not any(path.exists() for path in (*left, audit))
    assert quoted.exists() and beside.exists() and live.exists() and cache.exists()


def test_a_full_disk_is_cleaned_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forgetting(tmp_path)
    settings = configured(tmp_path, limits={"min_free_gb": 10**6})
    monkeypatch.setattr(host, "nix", lambda: None)
    old = tmp_path / "runs/acme-widget-pr3" / started(2)
    new = tmp_path / "runs/acme-widget-pr3" / started(1)
    for days, run in ((2, old), (1, new)):
        run.mkdir(parents=True)
        aged(run, days=days)
    cache = tmp_path / "state/commit-cache/old"
    cache.mkdir(parents=True)
    aged(cache, days=60)

    def full(*args: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(disk, "replace", full)
    monkeypatch.setattr(disk, "append", full)
    upkeep.prepare(tmp_path, settings, short_ok=True)
    assert not old.exists() and new.exists() and not cache.exists()


def test_sweep_removes_deferred_runs_and_keeps_the_history(tmp_path: Path) -> None:
    pr = tmp_path / "runs/acme-widget-pr1"
    runs = [pr / started(days) for days in (3, 2, 1, 0.5)]
    for run, kind in zip(runs, ("failed", None, "busy", "outage"), strict=True):
        run.mkdir(parents=True)
        if kind:
            disk.write(run / "failure.json", {"error": "x", "kind": kind})
        else:
            disk.write(run / "final.json", {})
    upkeep.sweep(tmp_path, runtime_age=7200, keep=2)
    assert [run.exists() for run in runs] == [True, True, False, False]


def test_upkeep_drops_the_heads_of_closed_pull_requests_from_a_clone(tmp_path: Path) -> None:
    bare = tmp_path / "cache/repos/acme-widget"
    work = tmp_path / "work"
    work.mkdir()

    def git(where: Path, *args: str) -> str:
        email = ["-c", "user.name=a", "-c", "user.email=a@example.org"]
        done = subprocess.run(["git", "-C", str(where), *email, *args], capture_output=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().strip()

    git(work, "init", "-q", "-b", "main")
    git(work, "commit", "-q", "--allow-empty", "-m", "base")
    git(work, "clone", "-q", "--bare", str(work), str(bare))
    for number in (1, 2):
        git(work, "commit", "-q", "--allow-empty", "-m", f"pr {number}")
        git(bare, "fetch", "-q", str(work), f"+HEAD:refs/review/{number}")
    held = ledger.Ledger(store.Disk(tmp_path / "state"))
    held.listed(["acme/widget"], ["acme/widget#1", "acme/widget#2"])
    time.sleep(1.1)
    held.listed(["acme/widget"], ["acme/widget#2"])
    # A fix beside the tick commits onto a clone before it pushes, and no ref reaches its commit.
    tree = git(bare, "rev-parse", "main^{tree}")
    fixed, old = (git(bare, "commit-tree", tree, "-m", said) for said in ("fix", "old"))
    loose = bare / "objects" / old[:2] / old[2:]
    os.utime(loose, (time.time() - 2 * 86400,) * 2)
    upkeep.trim_repos(tmp_path)
    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/review/") == "refs/review/2"
    assert git(bare, "cat-file", "-t", fixed) == "commit"
    assert not loose.exists()


def test_sweep_keeps_runs_that_records_still_cite(tmp_path: Path) -> None:
    pr = tmp_path / "runs/acme-widget-pr1"
    pending, cited, posted, current = (pr / (c * 32) for c in "abcd")
    for run in (pending, cited, posted, current):
        run.mkdir(parents=True)
    (posted / "publication-attempt.json").write_text("{}")
    disk.write(
        tmp_path / "state/state.json",
        {"reviewed": {"acme/widget#1": {"status": "pending", "run_dir": str(pending)}}},
    )
    disk.write(tmp_path / "state/eval/cases/x.json", {"run": str(cited)})
    aged(pending, cited, posted)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert all(run.exists() for run in (pending, cited, posted, current))
    assert {pending.name, cited.name} <= upkeep.referenced_runs(tmp_path)


def test_sweep_keeps_the_newest_fix_runs_and_the_one_the_record_names(tmp_path: Path) -> None:
    request = tmp_path / "runs/fix/acme-widget-pr1"
    acted, old, *newest = (request / (c * 32) for c in "abcd")
    for run in (acted, old, *newest):
        run.mkdir(parents=True)
    disk.write(tmp_path / "state/fixes.json", {"acme/widget#1:5": {"run": str(acted)}})
    aged(acted, old)
    upkeep.sweep(tmp_path, runtime_age=7200, keep=2)
    assert [run.exists() for run in (acted, old, *newest)] == [True, False, True, True]


def test_sweep_removes_a_run_whose_attempt_never_landed(tmp_path: Path) -> None:
    pr = tmp_path / "runs/acme-widget-pr1"
    unposted, current = pr / ("a" * 32), pr / ("b" * 32)
    for run in (unposted, current):
        run.mkdir(parents=True)
    disk.write(unposted / "publication-attempt.json", {"unposted": "2026-10-01T00:00:00Z"})
    aged(unposted)
    upkeep.sweep(tmp_path, runtime_age=7200)
    assert (unposted.exists(), current.exists()) == (False, True)


def started(days: float) -> str:
    """Returns the run name a review started `days` ago would get."""
    return f"{int((time.time() - days * 86400) * 1000):012x}7{'0' * 19}"


def test_sweep_keeps_the_newest_runs_and_of_the_posts_only_the_latest(tmp_path: Path) -> None:
    pr = tmp_path / "runs/acme-widget-pr1"
    runs = [pr / started(days) for days in (9, 8, 7, 6, 5, 4)]
    for run in runs:
        run.mkdir(parents=True)
    posts = []
    # The later post comes first: an earlier one found after a push is appended last.
    for day, run in zip((2, 1), reversed(runs[:2]), strict=True):
        attempt = {"marker": f"m{day}", "at": f"2026-10-0{day}T00:00:00+00:00"}
        disk.write(run / "publication-attempt.json", attempt)
        disk.write(run / "provenance.json", attempt | {"review_id": day})
        posts.append({"key": "acme/widget#1", "run_dir": str(run), **attempt})
    for n, run in enumerate(runs):
        aged(run, days=9 - n)
    entry = {"run_dir": str(runs[-1]), "coverage": {"runs": [str(runs[2])]}}
    state = {"reviewed": {"acme/widget#1": entry}, "publications": posts}
    disk.write(tmp_path / "state/state.json", state)
    upkeep.sweep(tmp_path, runtime_age=7200, keep=2)
    assert [run.exists() for run in runs] == [False, True, True, False, True, True]


def forgetting(home: Path, *, listed: bool = True) -> dict[str, Path]:
    """Writes two pull requests last seen 40 days ago, one of them still listed open today."""
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=40)).isoformat(timespec="seconds")
    runs = {
        name: home / "runs" / folder / started(days)
        for name, folder, days in (
            ("old", "acme-widget-pr1", 41),
            ("cited", "acme-widget-pr1", 40.5),
            ("unsettled", "acme-widget-pr1", 40),
            ("open", "acme-widget-pr2", 40),
        )
    }
    for run in runs.values():
        run.mkdir(parents=True)
    (runs["unsettled"] / "publication-attempt.json").write_text("{}")
    disk.write(home / "state/eval/cases/x.json", {"run": str(runs["cited"])})
    entries = {
        f"acme/widget#{n}": {
            "reviewed_at": old,
            "run_dir": str(runs["unsettled" if n == 1 else "open"]),
        }
        for n in (1, 2)
    }
    posts = [{"key": "acme/widget#1", "at": old, "run_dir": str(runs["old"]), "comments": []}]
    disk.write(home / "state/state.json", {"reviewed": entries, "publications": posts})
    if listed:
        ledger.Ledger(store.Disk(home / "state")).listed(["acme/widget"], ["acme/widget#2"])
    return runs


def test_upkeep_forgets_pull_requests_closed_for_a_while(tmp_path: Path) -> None:
    runs = forgetting(tmp_path)
    assert upkeep.forget(tmp_path, 30) == {"acme/widget#2"}
    held = ledger.Ledger(store.Disk(tmp_path / "state"))
    assert (held.keys(), held.publications()) == (["acme/widget#2"], [])
    assert {name for name, run in runs.items() if run.exists()} == {"cited", "unsettled", "open"}


def test_upkeep_forgets_nothing_without_a_listing_or_with_the_key_off(tmp_path: Path) -> None:
    runs = forgetting(tmp_path, listed=False)
    upkeep.forget(tmp_path, 30)
    assert all(run.exists() for run in runs.values())
    ledger.Ledger(store.Disk(tmp_path / "state")).listed(["acme/widget"], ["acme/widget#2"])
    upkeep.forget(tmp_path, 0)
    assert all(run.exists() for run in runs.values())
    assert len(ledger.Ledger(store.Disk(tmp_path / "state")).keys()) == 2


def test_upkeep_keeps_the_runs_of_a_forgotten_pull_request_reviewed_lately(
    tmp_path: Path,
) -> None:
    runs = forgetting(tmp_path)
    recent = tmp_path / "runs/acme-widget-pr1" / started(1)
    recent.mkdir()
    upkeep.forget(tmp_path, 30)
    assert ledger.Ledger(store.Disk(tmp_path / "state")).keys() == ["acme/widget#2"]
    assert recent.exists() and runs["old"].exists()


def orphan(path: Path | str, cwd: Path | None = None) -> int:
    """Starts a process whose parent exits at once, so init adopts it, as it adopts a detached
    daemon."""
    code = (
        "import subprocess,sys; print(subprocess.Popen([sys.executable,'-c',"
        f"'import time; time.sleep(60)',{str(path)!r}],cwd={cwd and str(cwd)!r},"
        "start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).pid)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    return int(done.stdout)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return host.commands().get(pid) is not None


def test_sweep_stops_processes_a_dead_run_left_behind(tmp_path: Path) -> None:
    stage = tmp_path / "runs/acme-widget-pr1/id/stages/s/attempt-1/evidence"
    stage.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as elsewhere:
        left = orphan(tmp_path / "runs/acme-widget-pr1/id/stages/s/attempt-1/serve")
        # A server started by a relative path names no run: where it runs says whose it is.
        relative = orphan("fake_server.py", cwd=stage)
        foreign = orphan(Path(elsewhere) / "serve")
        try:
            time.sleep(1.2)
            upkeep.sweep(tmp_path, runtime_age=3600)
            assert alive(left) and alive(relative)
            upkeep.sweep(tmp_path, runtime_age=0)
            time.sleep(0.5)
            assert not alive(left) and not alive(relative)
            assert alive(foreign)
        finally:
            for pid in (left, relative, foreign):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 9)


def test_sweep_never_stops_the_tree_it_runs_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `oakagent approve <run>` over SSH: the command names the home's runs, and the login server
    # above it is an old child of init. Another session of that server is not the sweep's either.
    run = f"{tmp_path / 'runs'}/acme-widget-pr1/id"
    me = os.getpid()
    table = {
        10: host.Command(1, 9000, "sshd"),
        11: host.Command(10, 60, "sshd: someone@pts/0"),
        12: host.Command(11, 60, "vim notes.txt"),
        13: host.Command(10, 5, "sshd: someone@notty"),
        me: host.Command(13, 1, f"oakagent approve {run}"),
        20: host.Command(1, 9000, f"python serve.py {run}/stages/s/attempt-1"),
        21: host.Command(20, 9000, "worker"),
    }
    stopped: list[int] = []
    monkeypatch.setattr(host, "commands", lambda: table)
    monkeypatch.setattr(host, "cwd", lambda pid: None)
    monkeypatch.setattr(upkeep.os, "kill", lambda pid, signum: stopped.append(pid))
    monkeypatch.setattr(upkeep.time, "sleep", lambda secs: None)
    upkeep.stop_orphans(tmp_path, 3600)
    assert set(stopped) == {20, 21}


def test_the_store_is_trimmed_only_below_the_threshold_and_only_to_the_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    calls: list[list[str]] = []

    def ran(argv: list[str], **options: Any) -> process.Completed:
        calls.append(argv)
        return process.Completed(0, "", "")

    monkeypatch.setattr(host, "nix", lambda: Path(sys.executable))
    monkeypatch.setattr(process, "run", ran)
    for free in (25, 12):
        monkeypatch.setattr(upkeep.shutil, "disk_usage", lambda path, f=free: usage(0, 0, f * GB))
        upkeep.trim_nix_store(tmp_path, coreconfig.Limits(nix_gc_below_gb=20))
    assert calls == [[sys.executable, "store", "gc", "--max", str(18 * GB)]]


def test_the_store_is_left_alone_unless_trimming_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(host, "nix", lambda: Path(sys.executable))
    monkeypatch.setattr(upkeep.shutil, "disk_usage", lambda path: usage(0, 0, 0))
    monkeypatch.setattr(process, "run", lambda *a, **k: pytest.fail("nix must not run"))
    upkeep.trim_nix_store(tmp_path, coreconfig.Limits())


def test_without_nix_the_store_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(host, "nix", lambda: None)
    monkeypatch.setattr(upkeep.shutil, "disk_usage", lambda path: usage(0, 0, 0))
    monkeypatch.setattr(process, "run", lambda *a, **k: pytest.fail("nix must not run"))
    upkeep.trim_nix_store(tmp_path, coreconfig.Limits())


def test_too_little_disk_stops_the_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = configured(tmp_path, limits={"min_free_gb": 10**6})
    monkeypatch.setattr(host, "nix", lambda: None)
    with pytest.raises(errors.Error, match="insufficient free disk space"):
        upkeep.prepare(tmp_path, settings)


def test_a_tick_short_of_disk_cleans_harder_and_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = configured(tmp_path, limits={"min_free_gb": 10**6, "keep_runs_per_pr": 3})
    monkeypatch.setattr(host, "nix", lambda: None)
    pr = tmp_path / "runs/acme-widget-pr1"
    runs = [pr / started(days) for days in (3, 2, 1)]
    for days, run in zip((3, 2, 1), runs, strict=True):
        run.mkdir(parents=True)
        disk.write(run / "final.json", {})
        aged(run, days=days)
    upkeep.prepare(tmp_path, settings, short_ok=True)
    assert [run.exists() for run in runs] == [False, False, True]
    [event] = fakes.events_of(tmp_path / "state")
    assert event["kind"] == "disk-floor" and event["free_gb"] > 0


def test_disk_is_watched_by_default() -> None:
    assert coreconfig.Limits().min_free_gb > 0


def test_upkeep_trims_unused_commit_caches_and_the_usage_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caches = tmp_path / "state/commit-cache"
    for name in ("old", "used", "new"):
        (caches / name / "samples").mkdir(parents=True)
    month = time.time() - 31 * 86400
    for path in (caches / "old", caches / "old/samples", caches / "used"):
        os.utime(path, (month, month))
    usage = tmp_path / "state/eval/context-usage.jsonl"
    usage.parent.mkdir()
    usage.write_text("{}\n" * 10)
    wishes = usage.with_name("wishes.jsonl")
    wishes.write_text("{}\n" * 10)
    monkeypatch.setattr(upkeep, "LOG_BYTES", 8)
    upkeep.trim_state(tmp_path, 30)
    assert sorted(p.name for p in caches.iterdir()) == ["new", "used"]
    assert not usage.exists() and usage.with_name("context-usage.1.jsonl").exists()
    assert not wishes.exists() and wishes.with_name("wishes.1.jsonl").exists()
    upkeep.trim_state(tmp_path, 0)
    assert len(list(caches.iterdir())) == 2


def test_without_an_age_the_commit_caches_keep_to_a_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caches = tmp_path / "state/commit-cache"
    for age, name in enumerate(("newest", "middle", "oldest")):
        (caches / name / "samples").mkdir(parents=True)
        (caches / name / "samples/1.json").write_bytes(b"x" * 100)
        moment = time.time() - age * 3600
        os.utime(caches / name / "samples", (moment, moment))
        os.utime(caches / name, (moment, moment))
    monkeypatch.setattr(upkeep, "COMMIT_CACHE_BYTES", 250)
    upkeep.trim_state(tmp_path, 0)
    assert sorted(p.name for p in caches.iterdir()) == ["middle", "newest"]


def test_a_crate_cache_past_its_cap_starts_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crates = tmp_path / "state/cargo-home"
    for name, bytes_ in (("public", 300), ("private", 100)):
        (crates / name / "registry").mkdir(parents=True)
        (crates / name / "registry/crate").write_bytes(b"x" * bytes_)
    monkeypatch.setattr(upkeep, "CARGO_HOME_BYTES", 200)
    upkeep.trim_state(tmp_path, 30)
    assert [p.name for p in crates.iterdir()] == ["private"]


def test_upkeep_forgets_the_settling_and_cut_records_of_closed_pull_requests(
    tmp_path: Path,
) -> None:
    held = store.Disk(tmp_path / "state")
    keys = ["acme/widget#1", "acme/widget#2", "acme/other#3"]
    for name in ("settling", "cut-reviews"):
        disk.write(held.root / f"{name}.json", {key: {"head": "h"} for key in keys})
    ledger.Ledger(held).listed(["acme/widget"], ["acme/widget#2"])
    upkeep.trim_state(tmp_path, 30)
    for name in ("settling", "cut-reviews"):
        assert sorted(held.document(name).read({})) == ["acme/other#3", "acme/widget#2"]


class Adopting:
    def __init__(self, ctx: Any, recipe: str) -> None:
        self.ctx, self.recipe = ctx, recipe


def test_reviews_are_kept_across_a_recipe_change_only_from_the_named_recipe(
    tmp_path: Path,
) -> None:
    world = stages.World(tmp_path)
    ctx = world.context()
    old, new, other = "a" * 64, "b" * 64, "c" * 64
    first, second = (Snapshot("acme/widget", n, "h", "b", "main") for n in (1, 2))
    ctx.ledger.finish(first, old, tmp_path, Status.CLEAN, mode=Mode.LIVE)
    ctx.ledger.finish(second, other, tmp_path, Status.CLEAN, mode=Mode.LIVE)
    engine = cast(Any, Adopting(dataclasses.replace(ctx, mode=Mode.LIVE), new))
    dry = cast(Any, Adopting(dataclasses.replace(ctx, mode=Mode.DRY), new))
    with ctx.store.document("state").mutate({}) as data:
        data["reviewed"]["acme/widget#1"]["posted"] = 2
    assert tick.adopt(dry, old) == 1
    stored = ctx.store.document("state").read({})["reviewed"]
    assert stored["acme/widget#1"]["recipe"] == old
    assert tick.adopt(engine, old) == 1
    entry = ctx.ledger.entry("acme/widget#1")
    assert (entry["recipe"], entry["adopted"]["from"]) == (new, [old])
    assert "posted" not in entry and not entry["adopted"]["keeps_acks"]
    assert ctx.ledger.entry("acme/widget#2")["recipe"] == other
    assert ctx.ledger.reviewed(first, new)
    assert tick.adopt(engine, old) == 0
    with pytest.raises(errors.Error, match="full earlier recipe"):
        tick.adopt(engine, "0f1e8ce548")


def test_an_adopted_review_keeps_every_recipe_and_may_ack_only_if_each_change_kept_acks(
    tmp_path: Path,
) -> None:
    ctx = dataclasses.replace(stages.World(tmp_path).context(), mode=Mode.LIVE)
    first, second, third = "a" * 64, "b" * 64, "c" * 64
    one, two = (Snapshot("acme/widget", n, "h", "b", "main") for n in (1, 2))
    ctx.ledger.finish(one, first, tmp_path, Status.CLEAN, mode=Mode.LIVE)
    tick.adopt(cast(Any, Adopting(ctx, second)), first)
    ctx.ledger.finish(two, second, tmp_path, Status.CLEAN, mode=Mode.LIVE)
    assert tick.adopt(cast(Any, Adopting(ctx, third)), second, keeps_acks=True) == 2
    chained, kept = (ctx.ledger.entry(s.key)["adopted"] for s in (one, two))
    assert (chained["from"], chained["keeps_acks"]) == ([first, second], False)
    assert (kept["from"], kept["keeps_acks"]) == ([second], True)
    assert ledger.earlier_recipe(ctx.ledger.entry(one.key))
    assert not ledger.earlier_recipe(ctx.ledger.entry(two.key))
    ctx.ledger.finish(one, third, tmp_path, Status.CLEAN, mode=Mode.LIVE)
    assert "adopted" not in ctx.ledger.entry(one.key)


def test_an_adoption_recorded_before_the_list_still_holds_the_ack() -> None:
    entry = cast(ledger.Entry, {"adopted": {"from": "a" * 64, "at": "2026-11-23T00:00:00+00:00"}})
    assert ledger.adopted_from(entry) == ["a" * 64]
    assert ledger.earlier_recipe(entry)


def test_adopt_recipe_takes_keeps_acks() -> None:
    parsed = cli.parser().parse_args(["adopt-recipe", "a" * 64, "--keeps-acks"])
    assert parsed.keeps_acks
    assert not cli.parser().parse_args(["adopt-recipe", "a" * 64]).keeps_acks


def test_the_queue_is_recorded_oldest_first_beside_the_ones_left_out(tmp_path: Path) -> None:
    world = stages.World(tmp_path)
    base = {"sha": "b", "ref": "main", "repo": {"full_name": "acme/widget"}}
    pr = {"number": 3, "created_at": "2026-01-01", "head": {"sha": "h"}, "base": base}

    class Listing:
        ctx = world.context()
        recipe = "r"

        def sweep(self) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
            bot = pr | {"number": 4, "user": {"login": "dependabot[bot]"}, "draft": True}
            return [pr | {"user": {"login": "alice"}}], [(bot, "skip-author")]

    assert len(tick.record_queue(cast(Any, Listing()))) == 1
    listed = disk.read(world.store.root / "queue.json")
    shown = {"repo": "acme/widget", "head": "h", "created_at": "2026-01-01"}
    assert listed["queue"] == [
        shown | {"number": 3, "author": "alice", "draft": False, "recipe": "r"}
    ]
    assert listed["skipped"] == [
        shown | {"number": 4, "author": "dependabot[bot]", "draft": True, "reason": "skip-author"}
    ]
    assert dt.datetime.fromisoformat(listed["at"]).tzinfo is not None


BOT = "reviewer-bot"


def pr(number: int, *, asked: bool = False) -> dict[str, Any]:
    return {
        "number": number,
        "created_at": f"2026-01-0{number}T00:00:00Z",
        "head": {"sha": f"h{number}"},
        "base": {"sha": "b", "ref": "main", "repo": {"full_name": "acme/widget"}},
        "requested_reviewers": [{"login": BOT}] if asked else [],
    }


class Engine:
    """The pipeline as the review loop sees it: a scripted review per pull request number."""

    recipe = "r"

    def __init__(self, ctx: Context, review: Callable[[int], Outcome]) -> None:
        self.ctx, self.script = ctx, review
        self.calls: list[int] = []
        self.fresh: list[int] = []
        self.deadlines: list[clock.Deadline] = []

    def within(self, deadline: clock.Deadline) -> "Engine":
        self.deadlines.append(deadline)
        return self

    def review(self, repo: str, number: int, *, fresh: bool = False) -> Outcome:
        self.calls.append(number)
        self.fresh.extend([number] * fresh)
        return self.script(number)


class Queue:
    """Six open pull requests: the first and third reviewed, the second backing off a failure."""

    def __init__(self, tmp_path: Path) -> None:
        self.world = stages.World(tmp_path)
        self.store = self.world.store
        held = ledger.Ledger(self.store)
        snapshot = functools.partial(Snapshot, "acme/widget", base="b", base_ref="main")
        for number in (1, 3):
            held.finish(snapshot(number, f"h{number}"), "r", tmp_path, Status.CLEAN, mode=Mode.LIVE)
        held.failed(snapshot(2, "h2"), "boom", recipe="r")
        self.asked: int | None = None
        self.memory: int | None = None

    def context(self, caps: dict[str, Any] | None = None, **tick: Any) -> Context:
        raw = {**stages.LIVE, "tick": tick}
        if caps:
            raw["limits"] = {**raw.get("limits", {}), **caps}
        settings = config.parse(raw)
        return dataclasses.replace(
            self.world.context(),
            config=settings,
            mode=Mode.LIVE,
            deadline=clock.Deadline(settings.tick.run_timeout_secs),
        )

    def tick(
        self, monkeypatch: pytest.MonkeyPatch, review: Callable[[int], Outcome], **limits: Any
    ) -> tuple[Engine, tick.Reviewed]:
        monkeypatch.setattr(host, "memory_level", lambda: self.memory)
        engine = Engine(self.context(limits.pop("caps", None), **limits), review)
        queue = [pr(n, asked=n == self.asked) for n in range(1, 7)]
        return engine, tick.reviews(cast(Any, engine), queue)

    def cut(self) -> dict[str, Any]:
        return self.store.document("cut-reviews").read({})


@pytest.fixture
def waiting(tmp_path: Path) -> Queue:
    return Queue(tmp_path)


def published(number: int) -> Outcome:
    return Outcome.PUBLISHED


@pytest.mark.parametrize("on", [True, False])
def test_a_reviewed_head_owed_coverage_is_reviewed_again(tmp_path: Path, on: bool) -> None:
    run = tmp_path / "run"
    disk.write(run / "commits.json", [{"sha": f"c{n}"} for n in range(7)])
    review = {"max_commits_per_pr": 6, "coverage": on}
    settings = config.parse({**stages.LIVE, "review": review})
    ctx = dataclasses.replace(stages.World(tmp_path).context(), config=settings, mode=Mode.LIVE)
    snapshot = Snapshot("acme/widget", 1, "h1", "b", "main")
    ctx.ledger.finish(snapshot, "r", run, Status.CLEAN, mode=Mode.LIVE)
    engine = Engine(ctx, lambda number: Outcome.CLEAN)
    tick.reviews(cast(Any, engine), [pr(1)])
    assert engine.calls == ([1] if on else [])


def test_a_chunk_waits_for_a_new_head_in_dry_mode_too(tmp_path: Path) -> None:
    run = tmp_path / "run"
    disk.write(run / "commits.json", [{"sha": f"c{n}"} for n in range(7)])
    review = {"max_commits_per_pr": 6, "coverage": True}
    settings = config.parse({**stages.MINIMAL, "mode": "dry", "review": review})
    ctx = dataclasses.replace(stages.World(tmp_path).context(), config=settings, mode=Mode.DRY)
    snapshot = Snapshot("acme/widget", 1, "h1", "b", "main")
    ctx.ledger.finish(snapshot, "r", run, Status.CLEAN, mode=Mode.DRY)
    engine = Engine(ctx, lambda number: Outcome.CLEAN)
    tick.reviews(cast(Any, engine), [pr(1), pr(2)])
    assert engine.calls == [2, 1]


def test_a_tick_that_leaves_reviews_waiting_asks_for_the_next_at_once(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, done = waiting.tick(monkeypatch, published, max_prs=1)
    assert (engine.calls, done.next, done.waiting) == ([4], tick.Next.NOW, True)


def test_a_tick_that_emptied_the_queue_waits_for_the_schedule(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, done = waiting.tick(monkeypatch, published, max_prs=5)
    assert (engine.calls, done.next, done.attempted) == ([4, 5, 6], tick.Next.SCHEDULE, 3)
    assert not done.waiting


def test_a_tick_without_a_finished_review_waits_for_the_schedule(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(number: int) -> Outcome:
        raise errors.ProviderError("provider down")

    engine, done = waiting.tick(monkeypatch, down, max_prs=1)
    assert (engine.calls, done.next) == ([4], tick.Next.SCHEDULE)


def slow(number: int) -> Outcome:
    time.sleep(1.2)
    return Outcome.PUBLISHED


def past_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Moves the clock past a 60-second window, however long the tick has really taken."""
    now = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: now() + 61)


def test_a_tick_closed_by_its_window_asks_for_the_next_at_once(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late(number: int) -> Outcome:
        past_the_window(monkeypatch)
        return Outcome.PUBLISHED

    engine, done = waiting.tick(
        monkeypatch, late, max_prs=5, run_timeout_secs=60, review_cap_secs=600
    )
    assert (engine.calls, done.next) == ([4], tick.Next.NOW)


def test_a_stop_file_starts_no_review(waiting: Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    (waiting.store.root / tick.STOP_AFTER_TICK).touch()
    engine, _ = waiting.tick(monkeypatch, lambda number: Outcome.PUBLISHED, max_prs=5)
    assert engine.calls == []


def test_a_tick_that_only_cut_a_review_asks_for_the_next_at_once(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cut(number: int) -> Outcome:
        past_the_window(monkeypatch)
        raise errors.Expired("cut")

    engine, done = waiting.tick(
        monkeypatch, cut, max_prs=5, run_timeout_secs=60, review_cap_secs=600
    )
    assert (engine.calls, done.next) == ([4], tick.Next.NOW)


def test_a_review_cut_by_the_deadline_goes_first_in_the_next_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk.write(
        waiting.store.root / "cut-reviews.json", {"acme/widget#5": {"head": "h5", "times": 1}}
    )

    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Expired("cut")
        return Outcome.PUBLISHED

    engine, _ = waiting.tick(monkeypatch, review, max_prs=5)
    assert engine.calls[0] == 5
    assert waiting.cut() == {"acme/widget#4": {"head": "h4", "times": 1}}


def test_a_requested_review_goes_before_everything_else(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting.asked = 6
    engine, _ = waiting.tick(monkeypatch, published, max_prs=5)
    assert engine.calls[0] == 6


def test_a_review_asked_for_after_the_last_one_starts_over(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting.asked = 1
    monkeypatch.setattr(acks, "asked_again", lambda ctx, snapshot, pr: snapshot.number == 1)
    engine, _ = waiting.tick(monkeypatch, published, max_prs=5)
    assert (engine.calls[0], engine.fresh) == (1, [1])
    monkeypatch.setattr(acks, "asked_again", lambda ctx, snapshot, pr: False)
    again, _ = waiting.tick(monkeypatch, published, max_prs=5)
    assert 1 not in again.calls


def test_a_review_cut_twice_waits_behind_the_rest_of_the_queue(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk.write(
        waiting.store.root / "cut-reviews.json", {"acme/widget#5": {"head": "h5", "times": 1}}
    )

    def review(number: int) -> Outcome:
        if number == 5:
            raise errors.Expired("cut")
        return Outcome.PUBLISHED

    engine, _ = waiting.tick(monkeypatch, review, max_prs=5)
    assert engine.calls[0] == 5
    assert waiting.cut()["acme/widget#5"] == {"head": "h5", "times": 2}
    with waiting.store.document("state").mutate({}) as data:
        data["reviewed"]["acme/widget#5"]["retry_after"] = 0
    again, _ = waiting.tick(monkeypatch, review, max_prs=5)
    assert (again.calls[-1], 5 in again.calls[:-1]) == (5, False)


def test_a_review_cut_again_at_one_head_backs_off_without_exhausting_it(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Expired("cut")
        return Outcome.PUBLISHED

    first, _ = waiting.tick(monkeypatch, review, max_prs=5)
    second, _ = waiting.tick(monkeypatch, review, max_prs=5)
    third, _ = waiting.tick(monkeypatch, review, max_prs=5)
    assert (4 in first.calls, 4 in second.calls, 4 in third.calls) == (True, True, False)
    entry = ledger.Ledger(waiting.store).entry("acme/widget#4")
    assert (entry["status"], entry["failures"], entry["host_failures"]) == ("failed", 0, 1)
    assert not ledger.Ledger(waiting.store).exhausted()
    moved = Snapshot("acme/widget", 4, "h4b", "b", "main")
    assert not ledger.Ledger(waiting.store).deferred(moved)


def test_a_review_that_never_got_a_vm_slot_is_not_counted_as_cut(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Unslotted("no VM slot came free")
        return Outcome.PUBLISHED

    ticks = [waiting.tick(monkeypatch, review, max_prs=5)[0] for _ in range(3)]
    assert all(4 in engine.calls for engine in ticks)
    assert waiting.cut() == {}
    assert "host_failures" not in ledger.Ledger(waiting.store).entry("acme/widget#4")


def test_a_recipe_change_reviews_only_so_many_heads_again_a_day(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Engine, "recipe", "r2")
    held = ledger.Ledger(waiting.store)

    def finished(number: int) -> Outcome:
        snapshot = Snapshot("acme/widget", number, f"h{number}", "b", "main")
        held.finish(snapshot, "r2", waiting.store.root, Status.CLEAN, mode=Mode.LIVE)
        return Outcome.CLEAN

    def calls(**limits: Any) -> list[int]:
        return waiting.tick(monkeypatch, finished, max_prs=10, **limits)[0].calls

    # 2 keeps backing off the failure it had under the earlier recipe.
    assert calls() == [4, 5, 6]
    engine, done = waiting.tick(monkeypatch, finished, max_prs=10, max_recipe_reviews_per_day=1)
    assert (engine.calls, done.waiting, done.next) == ([1], False, tick.Next.SCHEDULE)
    assert calls(max_recipe_reviews_per_day=1) == []
    yesterday = {"taken": {"acme/widget#1@h1": time.time() - 86400}}
    disk.write(waiting.store.root / "recipe-reviews.json", yesterday)
    assert calls(max_recipe_reviews_per_day=1) == [3]


def test_the_recipe_places_of_a_day_open_one_at_a_time(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Engine, "recipe", "r2")
    held = ledger.Ledger(waiting.store)

    def finished(number: int) -> Outcome:
        snapshot = Snapshot("acme/widget", number, f"h{number}", "b", "main")
        held.finish(snapshot, "r2", waiting.store.root, Status.CLEAN, mode=Mode.LIVE)
        return Outcome.CLEAN

    for number in (4, 5, 6):
        finished(number)

    def calls() -> list[int]:
        engine, _ = waiting.tick(monkeypatch, finished, max_prs=10, max_recipe_reviews_per_day=4)
        return engine.calls

    assert calls() == [1]
    assert calls() == []
    record = waiting.store.root / "recipe-reviews.json"
    disk.write(record, {"taken": {"acme/widget#1@h1": time.time() - 6 * 3600}})
    assert calls() == [3]


def test_a_recipe_place_is_given_back_when_its_review_does_not_start(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Engine, "recipe", "r2")
    held = ledger.Ledger(waiting.store)
    for number in (4, 5, 6):
        snapshot = Snapshot("acme/widget", number, f"h{number}", "b", "main")
        held.finish(snapshot, "r2", waiting.store.root, Status.CLEAN, mode=Mode.LIVE)

    def busy(number: int) -> Outcome:
        if number == 1:
            raise errors.Busy("lock held")
        return Outcome.CLEAN

    engine, _ = waiting.tick(monkeypatch, busy, max_prs=5, max_recipe_reviews_per_day=1)
    assert engine.calls == [1, 3]
    places = waiting.store.document("recipe-reviews")
    assert list(places.read({})["taken"]) == ["acme/widget#3@h3"]
    disk.write(waiting.store.root / "recipe-reviews.json", {})
    disk.write(waiting.store.root / f"{turns.BUSY}.json", {})
    waiting.tick(
        monkeypatch,
        slow,
        max_prs=5,
        max_recipe_reviews_per_day=2,
        run_timeout_secs=1,
        review_cap_secs=600,
    )
    # The window closed after 1 started, so 3 gives its place back.
    assert list(places.read({})["taken"]) == ["acme/widget#1@h1"]


def test_busy_reviews_do_not_count_toward_the_cap(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Busy("lock held")
        return Outcome.PUBLISHED

    engine, _ = waiting.tick(monkeypatch, review, max_prs=1)
    assert engine.calls == [4, 5]


def test_a_busy_head_waits_a_few_minutes_before_the_next_tick_tries_it(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Busy("lock held")
        return Outcome.PUBLISHED

    waiting.tick(monkeypatch, review, max_prs=1)
    told = [
        (e["kind"], e.get("number"), e.get("outcome")) for e in fakes.events_of(waiting.store.root)
    ]
    assert told == [
        ("review-started", 4, None),
        ("lock-held", 4, None),
        ("review-ended", 4, "busy"),
        ("review-started", 5, None),
        ("review-ended", 5, "published"),
    ]
    engine, _ = waiting.tick(monkeypatch, review, max_prs=1)
    assert 4 not in engine.calls
    record = waiting.store.document(turns.BUSY).read({})
    assert record["acme/widget#4"]["until"] > time.time() + turns.BUSY_SECONDS - 60


def test_failed_reviews_count_toward_the_cap(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        raise errors.Error("provider down")

    engine, _ = waiting.tick(monkeypatch, review, max_prs=1)
    assert engine.calls == [4]


def test_a_crashed_review_does_not_end_the_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise RuntimeError("unexpected")
        return Outcome.PUBLISHED

    engine, _ = waiting.tick(monkeypatch, review, max_prs=2)
    assert engine.calls == [4, 5]


def test_a_bug_in_a_review_is_logged_with_its_traceback_and_counted(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise KeyError("head")
        return Outcome.PUBLISHED

    engine, done = waiting.tick(monkeypatch, review, max_prs=2)
    err = capsys.readouterr().err
    assert engine.calls == [4, 5]
    assert done.crashed == 1
    assert "review crashed: acme/widget#4" in err
    assert "Traceback (most recent call last)" in err and "KeyError: 'head'" in err


def test_an_operational_failure_is_one_line_and_not_counted_as_a_crash(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Error("provider down")
        return Outcome.PUBLISHED

    engine, done = waiting.tick(monkeypatch, review, max_prs=2)
    err = capsys.readouterr().err
    assert (engine.calls, done.crashed) == ([4, 5], 0)
    assert "review failed; retry backs off: acme/widget#4: provider down" in err
    assert "Traceback" not in err


def test_the_tick_tallies_what_became_of_its_reviews(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Error("provider down")
        if number == 6:
            raise errors.Expired("the tick is over")
        return Outcome.PUBLISHED

    _, done = waiting.tick(monkeypatch, review, max_prs=3)
    assert done.counts == {"failed": 1, "reviewed": 1, "posted": 1, "cut": 1}


def test_a_review_started_in_the_window_runs_past_it_under_its_own_cap(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    left: list[float] = []
    holder: list[Engine] = []

    def review(number: int) -> Outcome:
        time.sleep(1.5)
        left.append(holder[0].deadlines[-1].left())
        return Outcome.PUBLISHED

    monkeypatch.setattr(host, "memory_level", lambda: None)
    engine = Engine(waiting.context(max_prs=1, run_timeout_secs=1, review_cap_secs=600), review)
    holder.append(engine)
    tick.reviews(cast(Any, engine), [pr(n) for n in range(1, 7)])
    assert engine.calls == [4]
    assert left[0] > 500


def test_the_work_after_the_reviews_gets_a_short_grace_not_the_cap(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet(monkeypatch, [])
    given: list[clock.Deadline] = []
    monkeypatch.setattr(
        tick, "side", lambda pipeline, queue, rows: given.append(pipeline.ctx.deadline) or (0, [])
    )
    monkeypatch.setattr(
        tick, "reviews", lambda pipeline, queue, **_: slow(1) and tick.Reviewed(1, tick.Next.NOW)
    )
    ctx = waiting.context(run_timeout_secs=1, review_cap_secs=600, after_reviews_secs=300)
    tick.tick(ctx, [pr(1)])
    before, after = given
    assert before.end < ctx.deadline.end and ctx.deadline.left() == 0
    assert 200 < after.left() <= 300 and after.stop is ctx.deadline.stop


def test_measuring_keeps_the_end_of_the_grace_for_itself(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet(monkeypatch, [])
    given: list[clock.Deadline] = []
    monkeypatch.setattr(
        tick, "side", lambda pipeline, queue, rows: given.append(pipeline.ctx.deadline) or (0, [])
    )
    monkeypatch.setattr(tick, "measure", lambda pipeline: given.append(pipeline.ctx.deadline))
    monkeypatch.setattr(tick, "record_queue", lambda pipeline: [pr(1)])
    monkeypatch.setattr(tick, "totals", lambda ctx: {})
    monkeypatch.setattr(
        tick, "reviews", lambda pipeline, queue, **_: slow(1) and tick.Reviewed(1, tick.Next.NOW)
    )
    ctx = waiting.context(run_timeout_secs=1, review_cap_secs=600, after_reviews_secs=300)
    tick.tick(ctx)
    _, checks, measuring = given
    assert measuring.end - checks.end == pytest.approx(300 * tick.MEASURING, abs=1)


def timed(marks: list[tuple[str, int, float]]) -> Callable[[int], Outcome]:
    def review(number: int) -> Outcome:
        marks.append(("start", number, time.time()))
        time.sleep(0.4)
        marks.append(("end", number, time.time()))
        return Outcome.PUBLISHED

    return review


def starts(marks: list[tuple[str, int, float]]) -> list[float]:
    return sorted(t for kind, _, t in marks if kind == "start")


def test_parallel_reviews_run_two_at_a_time(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    marks: list[tuple[str, int, float]] = []
    engine, _ = waiting.tick(monkeypatch, timed(marks), max_prs=2, review_concurrency=2)
    assert sorted(engine.calls) == [4, 5]
    first, second = starts(marks)
    assert second - first < 0.2


def test_parallel_reviews_serialize_when_memory_runs_low(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting.memory = 10
    marks: list[tuple[str, int, float]] = []
    engine, _ = waiting.tick(monkeypatch, timed(marks), max_prs=2, review_concurrency=2)
    assert engine.calls == [4, 5]
    first, second = starts(marks)
    assert second - first > 0.35
    shed = [e for e in fakes.events_of(waiting.store.root) if e["kind"] == "memory-shed"]
    assert [(e["free_pct"], e["width"]) for e in shed] == [(10, 1)]


def test_memory_is_sampled_while_a_batch_runs_and_narrows_the_next(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tick, "MEMORY_SAMPLE_SECONDS", 0.05)
    waiting.memory = 50

    def review(number: int) -> Outcome:
        # The batch peaks inside, and memory is back to plenty by the time it ends.
        waiting.memory = 10
        time.sleep(0.3)
        waiting.memory = 50
        return Outcome.PUBLISHED

    waiting.tick(monkeypatch, review, max_prs=4, review_concurrency=2)
    shed = [e for e in fakes.events_of(waiting.store.root) if e["kind"] == "memory-shed"]
    assert [(e["free_pct"], e["width"]) for e in shed] == [(10, 1)]


def test_narrowed_reviews_widen_only_past_a_margin_above_the_floor() -> None:
    assert tick._width(2, 2, 20, 25) == 1
    assert tick._width(1, 2, 30, 25) == 1
    assert tick._width(1, 2, 25 + tick.MEMORY_MARGIN_PCT, 25) == 2
    assert tick._width(2, 2, 30, 25) == 2
    assert tick._width(1, 2, None, 25) == 1


def test_a_parallel_batch_never_exceeds_the_tick_limit(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _ = waiting.tick(monkeypatch, published, max_prs=1, review_concurrency=2)
    assert engine.calls == [4]


def test_parallel_reviews_skip_busy_and_continue(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def review(number: int) -> Outcome:
        if number == 4:
            raise errors.Busy("lock held")
        return Outcome.PUBLISHED

    engine, _ = waiting.tick(monkeypatch, review, max_prs=2, review_concurrency=2)
    assert sorted(engine.calls) == [4, 5, 6]


class Forge(FakeGitHub):
    """One organization repository with one open pull request; nothing else to read."""

    def get(self, path: str) -> Any:
        if path == "/user" or path.startswith("/repos/acme/widget/pulls/1"):
            return super().get(path)
        raise github.APIError("not found", status=404)

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path.startswith("/orgs/acme/repos"):
            return [{"full_name": "acme/widget"}]
        if path.endswith("/pulls?state=open"):
            return [super().get("/repos/acme/widget/pulls/1")]
        try:
            return super().pages(path, field)
        except AssertionError:
            return []


def proven(work: Path) -> None:
    (work / "evidence").mkdir(exist_ok=True)
    (work / "evidence/proof.txt").write_text("new independent source proof")


def sample(work: Path, log: Path, turn: agents.Turn) -> None:
    proven(work)
    disk.write(work / "result.json", world.Reviewer.sample(work, ""))


def keep(work: Path, log: Path, turn: agents.Turn) -> None:
    proven(work)
    disk.write(work / "result.json", disk.read(work / "candidates.json"))


def verify(work: Path, log: Path, turn: agents.Turn) -> None:
    proven(work)
    candidates = disk.read(work / "candidates.json")
    disk.write(work / "result.json", {"verdicts": [stages.confirm(c) for c in candidates]})


def test_tick_with_fakes_publishes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    w = world.build(tmp_path, monkeypatch)
    forge = Forge(w.snapshot)
    runtime = fakes.FakeRuntime(
        {
            "review-commit": [sample],
            "review-curate": [keep],
            "review-challenge": [keep],
            "review-verify": [verify],
            "review-crosscheck": [verify],
            "*": [None],
        }
    )
    settings = config.parse(stages.LIVE)
    held = w.ctx.store
    agent = Agent(
        config.stage_settings(settings),
        held,
        runtime,
        fakes.Unconfined(),
        w.ctx.deadline,
        home=w.ctx.home,
        hooks=hooks(settings, held),
        prompts=prompts.loader,
    )
    ctx = dataclasses.replace(
        w.ctx, config=settings, github=cast(Any, forge), agent=agent, mode=Mode.LIVE
    )
    report = tick.tick(ctx)
    assert (report.queued, report.attempted, report.next) == (1, 1, tick.Next.SCHEDULE)
    assert len(forge.sent) == 1
    assert len(forge.sent[0]["comments"]) == 1
    assert ctx.ledger.entry("acme/widget#1")["status"] == Status.PUBLISHED.value
    assert "[oakagent] totals: {'acks': " in capsys.readouterr().err
    again = tick.tick(ctx)
    assert (again.attempted, len(forge.sent)) == (0, 1)


class Wire:
    """The forge behind a real client: a read is served, and every other request is recorded."""

    def __init__(self, forge: Forge) -> None:
        self.forge = forge
        self.writes: list[tuple[str, str]] = []

    def __call__(self, req: Any, timeout: float) -> Any:
        url = urllib.parse.urlsplit(req.full_url)
        query = "&".join(p for p in url.query.split("&") if p and p != "per_page=100")
        path = url.path + (f"?{query}" if query else "")
        if req.get_method() != "GET" and path != "/graphql":
            self.writes.append((req.get_method(), path))
            raise AssertionError(f"{req.get_method()} {path}")
        if path == "/graphql":
            threads = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}
            data = {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
        elif "per_page=100" in url.query:
            data = self.forge.pages(path)
        else:
            try:
                data = self.forge.get(path)
            except github.APIError as error:
                raise urllib.error.HTTPError(req.full_url, 404, "", Message(), None) from error
        return Reply(data)


class Reply:
    def __init__(self, data: Any) -> None:
        self.body, self.status, self.headers = json.dumps(data).encode(), 200, {}

    def read(self) -> bytes:
        return self.body

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *args: object) -> None:
        pass


def test_a_dry_tick_through_the_real_client_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    wire = Wire(Forge(w.snapshot))
    runtime = fakes.FakeRuntime(
        {
            "review-commit": [sample],
            "review-curate": [keep],
            "review-challenge": [keep],
            "review-verify": [verify],
            "review-crosscheck": [verify],
            "*": [None],
        }
    )
    settings = config.parse({**stages.MINIMAL, "mode": "dry"})
    held = w.ctx.store
    agent = Agent(
        config.stage_settings(settings),
        held,
        runtime,
        fakes.Unconfined(),
        w.ctx.deadline,
        home=w.ctx.home,
        hooks=hooks(settings, held),
        prompts=prompts.loader,
    )
    client = github.GitHub(w.ctx.identity, user_agent="t/1", opener=wire, dry=True)
    ctx = dataclasses.replace(w.ctx, config=settings, github=client, agent=agent, mode=Mode.DRY)
    report = tick.tick(ctx)
    assert (report.queued, report.attempted) == (1, 1)
    assert wire.writes == []
    assert ctx.ledger.entry("acme/widget#1")["status"] == Status.PENDING.value


# A deployment's config with each check that posts turned on.
SHADOW = {
    **stages.MINIMAL,
    "ack": {"run": "live"},
    "mentions": {"run": "live"},
    "outcomes": {"run": "live"},
    "chat": {"run": "live"},
    "conversations": {"run": "live"},
    "mode": "live",
}


@pytest.mark.parametrize("source", ["flag", "environment", "config"])
def test_a_shadow_config_under_global_dry_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    w = world.build(tmp_path, monkeypatch)
    wire = Wire(Forge(w.snapshot))
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "synthetic-secret")
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.setattr(daemon.github, "GitHub", functools.partial(github.GitHub, opener=wire))
    if source == "environment":
        monkeypatch.setenv("OAKAGENT_DRY_RUN", "1")
    home = w.ctx.home
    disk.write(
        home / "config.json",
        SHADOW
        | {"mode": "dry" if source == "config" else "live", "sandbox": {"capsem_image": "oak"}},
    )
    # `--dry` reaches the daemon as this forced mode.
    settings = daemon.load(home, mode=Mode.DRY if source == "flag" else None)
    assert (settings.ack.run, settings.mentions.run) == (config.Running.LIVE,) * 2
    ctx = daemon.build(home, settings)
    runtime = fakes.FakeRuntime(
        {
            "review-commit": [sample],
            "review-curate": [keep],
            "review-challenge": [keep],
            "review-verify": [verify],
            "review-crosscheck": [verify],
            "*": [None],
        }
    )
    agent = Agent(
        config.stage_settings(settings),
        ctx.store,
        runtime,
        fakes.Unconfined(),
        ctx.deadline,
        home=home,
        hooks=hooks(settings, ctx.store),
        prompts=prompts.loader,
    )
    ctx = dataclasses.replace(ctx, agent=agent)
    assert ctx.mode is Mode.DRY
    report = tick.tick(ctx)
    assert (report.queued, report.attempted) == (1, 1)
    # The requests an ACK and a chat answer would send never leave the client.
    comments = "/repos/acme/widget/issues/1/comments"
    with pytest.raises(github.DryRun):
        acks.deliver(ctx, once.outbox(comments, {"body": "ACK"}, comments, "m"), lambda: None)
    with pytest.raises(github.DryRun):
        ctx.github.post("/repos/acme/widget/issues/1/comments", {"body": "answer"})
    assert wire.writes == []


def test_build_makes_a_dry_client_in_dry_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "synthetic-secret")
    home = tmp_path / "home"
    for mode, dry in ((Mode.DRY, True), (Mode.LIVE, False)):
        settings = dataclasses.replace(configured(home, sandbox={"capsem_image": "oak"}), mode=mode)
        assert cast(github.GitHub, daemon.build(home, settings).github).dry is dry


def quiet(monkeypatch: pytest.MonkeyPatch, recorded: list[str]) -> None:
    """Makes the feedback's collaborators read nothing and record each call they get."""
    monkeypatch.setattr(
        harvest,
        "harvest",
        lambda ctx, keys, updated: recorded.append("harvest") or {"updated": 0, "failures": []},
    )
    monkeypatch.setattr(replies, "read_replies", lambda ctx: recorded.append("replies") or {})
    monkeypatch.setattr(
        outcomes,
        "read_outcomes",
        lambda ctx, limit: recorded.append(f"outcomes {limit}") or {},
    )


@pytest.mark.parametrize(
    ("mode", "scoped", "expected"),
    [
        (Mode.LIVE, False, ["harvest", "replies"]),
        (Mode.DRY, False, ["harvest", "replies"]),
        (Mode.LIVE, True, ["harvest"]),
    ],
)
def test_feedback_harvests_and_reads_replies_unless_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: Mode, scoped: bool, expected: list[str]
) -> None:
    recorded: list[str] = []
    quiet(monkeypatch, recorded)
    ctx = dataclasses.replace(stages.World(tmp_path).context(), mode=mode)
    tick.feedback(cast(Any, Engine(ctx, published)), [], scoped=scoped)
    assert recorded == expected


@pytest.mark.parametrize(
    ("run", "scoped", "expected"),
    [
        ("live", False, ["harvest", "replies", "outcomes 4"]),
        ("dry", False, ["harvest", "replies", "outcomes 4"]),
        ("off", False, ["harvest", "replies"]),
        ("live", True, ["harvest"]),
    ],
)
def test_feedback_reads_outcomes_when_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str, scoped: bool, expected: list[str]
) -> None:
    recorded: list[str] = []
    quiet(monkeypatch, recorded)
    ctx = dataclasses.replace(
        stages.World(tmp_path).context(),
        config=config.parse({**stages.MINIMAL, "outcomes": {"run": run, "per_tick": 4}}),
    )
    tick.feedback(cast(Any, Engine(ctx, published)), [], scoped=scoped)
    assert recorded == expected


@pytest.mark.parametrize(
    "failure", [errors.Busy("feedback is locked"), errors.Error("search unavailable"), OSError()]
)
def test_feedback_held_or_failing_leaves_the_tick_to_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    recorded: list[str] = []
    quiet(monkeypatch, recorded)

    def busy(ctx: Any, keys: Any, updated: Any) -> Any:
        raise failure

    monkeypatch.setattr(harvest, "harvest", busy)
    ctx = stages.World(tmp_path).context()
    tick.feedback(cast(Any, Engine(ctx, published)), [])
    assert recorded == []


def test_a_bug_in_the_check_against_github_leaves_the_tick_to_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[str] = []
    quiet(monkeypatch, recorded)

    def broken(ctx: Any) -> Any:
        raise KeyError("created_at")

    monkeypatch.setattr(tick.checked, "check", broken)
    ctx = stages.World(tmp_path).context()
    assert tick.feedback(cast(Any, Engine(ctx, published)), [])
    assert recorded == ["harvest", "replies"]


def test_the_acceptance_report_leaves_out_development_pull_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet(monkeypatch, [])
    excluded: list[Any] = []
    monkeypatch.setattr(
        tick.acceptance, "acceptance_report", lambda store, exclude: excluded.append(exclude)
    )
    ctx = dataclasses.replace(
        stages.World(tmp_path).context(),
        config=config.parse({**stages.MINIMAL, "metrics": {"exclude_prs": ["acme/widget#2"]}}),
    )
    tick.feedback(cast(Any, Engine(ctx, published)), [])
    assert excluded == [("acme/widget#2",)]


def test_the_totals_count_what_each_check_recorded(tmp_path: Path) -> None:
    ctx = stages.World(tmp_path).context()
    with ctx.store.document(description.DOCUMENT).mutate({}) as record:
        record["acme/widget#1"] = {"issues": ["stale"]}
    found = tick.totals(ctx)
    assert found["descriptions"] == {"checked": 1, "out_of_date": 1}
    assert found["acks"]["posted"] == 0
    assert found["questions"] == {"review_asked": 0}


def test_a_tick_checks_decisions_before_acks(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet(monkeypatch, [])
    ctx = waiting.context(max_prs=1)
    engine = Engine(ctx, published)
    cast(Any, engine).secret = None
    cast(Any, engine).sweep = lambda: ([pr(1)], [])
    called: list[str] = []
    for name, module in (("description", description), ("decisions", decisions), ("acks", acks)):
        monkeypatch.setattr(
            module, "run", lambda pipeline, queue, name=name: called.append(name) or []
        )
    monkeypatch.setattr(tick, "Pipeline", lambda ctx: engine)
    monkeypatch.setattr(host, "memory_level", lambda: None)
    tick.tick(ctx)
    assert called[:3] == ["description", "decisions", "acks"]


HEAD = "a" * 40
STEPS = {
    "description": ("description checks", ("acme/widget#5", {"issues": [1], "head": HEAD})),
    "decisions": ("decisions checks", ("acme/widget#5", {"issues": [], "head": HEAD})),
    "acks": ("ACKs", ("acme/widget#5", {"kind": "ACK", "posted": False, "head": HEAD})),
    "typos": (
        "typos",
        ("acme/widget#5", {"body": "b", "published": "b", "head": HEAD, "items": [1, 2]}),
    ),
    "commit_messages": ("commit message checks", (f"acme/widget@{HEAD}", {"issues": []})),
    "conversations": (
        "conversations",
        ("acme/widget#5:21", {"verdict": "recorded", "kind": "question"}),
    ),
}


def side_tick(
    waiting: Queue,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[str], Any],
    *,
    reviews: bool = True,
) -> tick.TickReport:
    quiet(monkeypatch, [])
    ctx = waiting.context()
    modules = {
        "description": description,
        "decisions": decisions,
        "acks": acks,
        "typos": tick.typos,
        "commit_messages": tick.commit_messages,
        "conversations": tick.answers,
    }
    for name, module in modules.items():
        monkeypatch.setattr(module, "run", lambda pipeline, queue, n=name: run(n))
    if reviews:
        monkeypatch.setattr(
            tick, "reviews", lambda pipeline, queue, **_: tick.Reviewed(0, tick.Next.SCHEDULE)
        )
    return tick.tick(ctx, [pr(1)])


def test_the_checks_before_reviews_get_a_third_of_the_window_and_outcomes_go_last(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    quiet(monkeypatch, [])
    settings = config.parse({**stages.LIVE, "outcomes": {"run": "live", "per_tick": 2}})
    ctx = dataclasses.replace(waiting.context(), config=settings, deadline=clock.Deadline(3000))
    order: list[str] = []

    def seen(name: str, result: Any = ()) -> Callable[..., Any]:
        return lambda *args, **_: order.append(name) or result

    for name, module in (("description", description), ("decisions", decisions), ("acks", acks)):
        monkeypatch.setattr(module, "run", seen(name))
    monkeypatch.setattr(tick, "reviews", seen("reviews", tick.Reviewed(0, tick.Next.SCHEDULE)))
    monkeypatch.setattr(tick.typos, "run", seen("typos"))

    def expired(ctx: Any, limit: int) -> Any:
        order.append("outcomes")
        raise errors.Expired("time is up")

    monkeypatch.setattr(outcomes, "read_outcomes", expired)
    engine = Engine(ctx, published)
    cast(Any, engine).secret = None
    cast(Any, engine).sweep = lambda: ([pr(1)], [])
    monkeypatch.setattr(tick, "Pipeline", lambda ctx: engine)
    report = tick.tick(ctx)
    assert order.index("outcomes") > order.index("typos") > order.index("reviews")
    early, feedback, checks, measuring = engine.deadlines
    assert 900 < early.end - (ctx.deadline.end - 3000) < 1100
    assert 400 < feedback.end - (ctx.deadline.end - 3000) < 600
    assert checks.end < ctx.deadline.end <= measuring.end
    assert report.crashed == 0


def test_a_tick_goes_on_when_its_feedback_runs_out_of_time(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late(*args: Any, **kwargs: Any) -> Any:
        raise errors.Expired("time is up")

    monkeypatch.setattr(harvest, "harvest", late)
    ctx = waiting.context()
    tick.feedback(cast(Any, Engine(ctx, published)), [])


@pytest.mark.parametrize(
    "step",
    [(harvest, "harvest"), (replies, "read_replies"), (outcomes, "read_outcomes"), None],
)
def test_a_stopped_run_ends_the_tick_from_feedback_or_a_check(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, step: Any
) -> None:
    def stopped(*args: Any, **kwargs: Any) -> Any:
        raise errors.Expired("the run was stopped")

    quiet(monkeypatch, [])
    settings = config.parse({**stages.MINIMAL, "outcomes": {"run": "live"}})
    ctx = dataclasses.replace(waiting.context(), config=settings)
    ctx.deadline.stop.set()
    engine = cast(Any, Engine(ctx, published))
    with pytest.raises(errors.Expired):
        if step:
            monkeypatch.setattr(*step, stopped)
            tick.feedback(engine, [])
        else:
            tick.side(engine, [], [Service("typos", Phase.AFTER, stopped, str)])


def test_a_long_review_does_not_hold_back_the_conversations(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    again = threading.Event()
    real = tick.repeating

    def often(name: str, every: float, work: Callable[[], None]) -> Any:
        return real(name, 0.01 if every else 0, work)

    def answered(name: str) -> list[Any]:
        ran.append(name)
        if ran.count("conversations") > 1:
            again.set()
        return []

    def review(pipeline: Any, queue: Any, **_: Any) -> tick.Reviewed:
        assert again.wait(10), "no conversation was answered while the review ran"
        ran.append("reviewed")
        return tick.Reviewed(0, tick.Next.SCHEDULE)

    quiet(monkeypatch, [])
    monkeypatch.setattr(tick, "repeating", often)
    monkeypatch.setattr(tick, "reviews", review)
    monkeypatch.setattr(tick, "record_queue", lambda pipeline: [pr(1)])
    monkeypatch.setattr(tick.answers, "run", lambda pipeline, queue: answered("conversations"))
    tick.tick(waiting.context())
    assert ran.index("conversations") < ran.index("reviewed")
    assert ran.count("conversations") > 1


def test_converse_secs_is_zero_or_at_least_a_minute() -> None:
    with pytest.raises(errors.ConfigError, match=r"tick\.converse_secs"):
        config.parse({**stages.MINIMAL, "tick": {"converse_secs": 30}})
    assert config.parse({**stages.MINIMAL, "tick": {"converse_secs": 0}}).tick.converse_secs == 0


def test_a_tick_first_settles_posts_whose_answer_was_lost(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(tick.publish, "orphans", lambda ctx: ran.append("orphans"))
    side_tick(waiting, monkeypatch, lambda name: ran.append(name) or [])
    assert ran[:2] == ["orphans", "description"]


def test_each_tick_step_logs_as_before(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    side_tick(waiting, monkeypatch, lambda name: [STEPS[name][1]])
    assert fakes.untimed(capsys.readouterr().err) == [
        "[oakagent] feedback: 0 refreshed; 0 failed PRs",
        "[oakagent] description out of date: acme/widget#5 aaaaaaa",
        "[oakagent] decisions consistent: acme/widget#5 aaaaaaa",
        "[oakagent] ACK recorded: acme/widget#5 aaaaaaa",
        "[oakagent] conversation recorded: acme/widget#5:21 (question)",
        "[oakagent] typos posted: acme/widget#5 aaaaaaa (2)",
        "[oakagent] commit message holds: acme/widget@aaaaaaa",
    ]


@pytest.mark.parametrize("step", list(STEPS))
def test_an_operational_error_in_a_step_is_one_line(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], step: str
) -> None:
    def run(name: str) -> list:
        if name == step:
            raise errors.Error("boom")
        return []

    side_tick(waiting, monkeypatch, run)
    err = fakes.untimed(capsys.readouterr().err)
    assert f"[oakagent] {STEPS[step][0]} skipped: boom" in err
    assert len(err) == 2


def test_the_loop_ticks_at_once_while_reviews_wait_and_stops_on_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = [
        tick.TickReport(2, 1, tick.Next.NOW),
        tick.TickReport(1, 1, tick.Next.SCHEDULE),
    ]
    ticks: list[Mode | None] = []
    paused: list[float] = []
    stopped: list[str] = []
    stops: list[Any] = []

    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        ticks.append(mode)
        stops.append(stop)
        return reports.pop(0)

    def pause(seconds: float) -> None:
        paused.append(seconds)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(daemon, "pause", pause)
    monkeypatch.setattr(process, "stop_children", lambda signum: stopped.append("children"))
    monkeypatch.setattr(process, "stop_descendants", lambda: stopped.append("descendants"))
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as exited:
        daemon.loop(tmp_path, 900, mode=Mode.DRY)
    assert exited.value.code == 0
    assert (ticks, paused, stopped) == ([Mode.DRY, Mode.DRY], [900], ["children", "descendants"])
    assert stops[0] is stops[1] and stops[0].is_set()
    assert signal.getsignal(signal.SIGTERM) == before


def test_a_failed_tick_waits_for_the_schedule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        raise errors.ConfigError("no GitHub token")

    def pause(seconds: float) -> None:
        raise SystemExit(0)

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(daemon, "pause", pause)
    monkeypatch.setattr(process, "stop_descendants", lambda: None)
    with pytest.raises(SystemExit):
        daemon.loop(tmp_path, 60)


def test_a_crashed_tick_does_not_end_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ticks: list[int] = []

    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        ticks.append(1)
        raise TypeError("unexpected")

    def pause(seconds: float) -> None:
        if len(ticks) == 2:
            raise SystemExit(0)

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(daemon, "pause", pause)
    monkeypatch.setattr(process, "stop_descendants", lambda: None)
    with pytest.raises(SystemExit):
        daemon.loop(tmp_path, 60)
    assert ticks == [1, 1]
    err = capsys.readouterr().err
    assert "tick crashed" in err and "Traceback" in err and "TypeError: unexpected" in err


def test_a_tick_beside_a_held_lock_cleans_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world.build(tmp_path, monkeypatch)
    configured(tmp_path)
    monkeypatch.setattr(daemon, "build", lambda *a, **k: w.ctx)
    monkeypatch.setattr(upkeep, "prepare", lambda *a, **k: pytest.fail("cleaned live runs"))
    with w.ctx.store.lock("tick"), pytest.raises(errors.Busy):
        daemon.once(tmp_path)


def test_the_prompt_override_is_read_from_the_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "prompts/contracts").mkdir(parents=True)
    (home / "prompts/contracts/review-curate.md").write_text("Curate as $bot.\n")
    try:
        configured(home, prompts={"dir": "prompts"})
        assert prompts.contract("review-curate", bot="b") == "Curate as b.\n"
    finally:
        prompts.configure(None)


def test_a_bug_in_one_side_check_leaves_the_rest_of_the_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []

    def run(name: str) -> list:
        if name == "description":
            raise KeyError("head")
        ran.append(name)
        return []

    monkeypatch.setattr(
        tick,
        "reviews",
        lambda pipeline, queue, **_: ran.append("reviews") or tick.Reviewed(0, tick.Next.SCHEDULE),
    )
    report = side_tick(waiting, monkeypatch, run, reviews=False)
    err = capsys.readouterr().err
    assert "description checks crashed: KeyError: 'head'" in err and "Traceback" in err
    assert ran == ["decisions", "acks", "conversations", "reviews", "typos", "commit_messages"]
    assert report.crashed == 1


def test_an_expired_side_check_keeps_todays_line(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(name: str) -> list:
        if name == "description":
            raise errors.Expired("run deadline exceeded")
        return []

    report = side_tick(waiting, monkeypatch, run)
    err = fakes.untimed(capsys.readouterr().err)
    assert "[oakagent] description checks skipped: run deadline exceeded" in err
    assert report.crashed == 0


def test_a_rate_limit_in_a_side_check_ends_the_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    def run(name: str) -> list:
        if name == "decisions":
            raise github.Limited("rate limited for 600 s")
        ran.append(name)
        return []

    with pytest.raises(github.Limited):
        side_tick(waiting, monkeypatch, run)
    assert ran == ["description"]


def test_a_rate_limit_in_a_review_ends_the_queue_and_blames_no_one(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def review(number: int) -> Outcome:
        calls.append(number)
        raise github.Limited("rate limited for 600 s")

    with pytest.raises(github.Limited):
        waiting.tick(monkeypatch, review, max_prs=5)
    assert calls == [4]
    assert ledger.Ledger(waiting.store).entry("acme/widget#4") == {}


def test_a_mode_runs_its_stages_on_its_runtime_and_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(daemon.capsem, "Capsem", lambda *a, **k: fakes.Unconfined())
    monkeypatch.delenv("OAKAGENT_GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("OTHER_KEY", "other-secret")
    other = {
        "id": "other",
        "npm": "@ai-sdk/openai-compatible",
        "base_url": "https://other.example/v1",
        "api_key_env": "OTHER_KEY",
    }
    settings = configured(
        home, sandbox={"capsem_image": "oak"}, agents={"alternates": {"other": other}}
    )
    (home / "github-token").write_text("synthetic-secret\n")
    ctx = daemon.build(home, settings)
    mode = config.ChatMode(model="m2", runtime="other")

    agent = ctx.agent_for(mode, {"comment-chat"})

    runtime = cast(opencode.OpenCode, agent.runtime)
    assert runtime.settings.provider.id == "other"
    assert runtime.key() == "other-secret"
    assert agent.settings.model_for("comment-chat") == "m2"
    assert agent.settings.model == ctx.agent.settings.model
    assert agent.settings.limits == ctx.agent.settings.limits
    assert agent.sandbox is ctx.agent.sandbox
    assert ctx.agent_for(mode, {"comment-chat-verify"}).runtime is runtime
    assert ctx.agent_for(None, {"comment-chat"}) is ctx.agent
    primary = ctx.agent_for(config.ChatMode(model="m3"), {"comment-chat"})
    assert primary.runtime is ctx.agent.runtime
    assert primary.settings.model_for("comment-chat") == "m3"


def unscoped_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, ran: list[str], **chat: Any
) -> tick.TickReport:
    quiet(monkeypatch, [])
    monkeypatch.setattr(tick, "record_queue", lambda pipeline: [])
    monkeypatch.setattr(
        tick, "reviews", lambda pipeline, queue, **_: tick.Reviewed(0, tick.Next.SCHEDULE)
    )
    for module in (description, decisions, acks, tick.typos, tick.commit_messages):
        monkeypatch.setattr(module, "run", lambda pipeline, queue: [])
    monkeypatch.setattr(
        tick.answers, "run", lambda pipeline, queue: ran.append("conversations") or []
    )
    monkeypatch.setattr(chat_run, "run", lambda pipeline: ran.append("chat") or [])
    ctx = waiting.context()
    ctx = dataclasses.replace(ctx, config=config.parse({**stages.LIVE, **chat}))
    return tick.tick(ctx)


def test_chat_runs_after_conversations_when_on(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    unscoped_tick(waiting, monkeypatch, ran, chat={"run": "dry"})
    assert ran == ["conversations", "chat"]


def test_chat_is_skipped_when_the_tick_is_scoped(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(chat_run, "run", lambda pipeline: ran.append("chat") or [])
    side_tick(waiting, monkeypatch, lambda name: [])
    assert ran == []


def test_chat_off_runs_nothing(waiting: Queue, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []
    quiet(monkeypatch, [])
    monkeypatch.setattr(tick, "record_queue", lambda pipeline: [])
    monkeypatch.setattr(
        tick, "reviews", lambda pipeline, queue, **_: tick.Reviewed(0, tick.Next.SCHEDULE)
    )
    for module in (
        description,
        decisions,
        acks,
        tick.typos,
        tick.commit_messages,
        tick.answers,
    ):
        monkeypatch.setattr(module, "run", lambda pipeline, queue: [])
    monkeypatch.setattr(chat_run.answer, "answer", lambda *a, **k: ran.append("answered"))
    report = tick.tick(waiting.context())
    assert ran == [] and report.crashed == 0


def test_chat_on_but_not_installed_ends_the_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "oakagent.chat.run", None)
    with pytest.raises(errors.ConfigError, match="chat is missing from this oakagent-bot install"):
        unscoped_tick(waiting, monkeypatch, [], chat={"run": "dry"})


def test_a_new_head_waits_until_it_has_stood_long_enough(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, settle_minutes=10)
    assert engine.calls == []
    seen = waiting.store.document("heads-seen")
    assert seen.read({})
    disk.write(
        waiting.store.root / "heads-seen.json",
        dict.fromkeys(seen.read({}), "2026-01-01T00:00:00+00:00"),
    )
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, settle_minutes=10)
    assert engine.calls == [4, 5, 6]


def test_an_unavailable_endpoint_ends_the_reviews_of_the_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(number: int) -> Outcome:
        raise errors.Unavailable("the model endpoint failed: [{'status_code': 503}]")

    engine, done = waiting.tick(monkeypatch, down, max_prs=10)
    assert engine.calls == [4]
    assert done.next is tick.Next.SCHEDULE


def test_no_model_review_starts_past_the_daily_token_cap(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    used = waiting.store.log("eval/context-usage")
    used.append(
        {"at": clock.now(), "stage": "commit", "cache_read_tokens": 900, "output_tokens": 200}
    )
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, caps={"max_tokens_per_day": 1000})
    assert engine.calls == []
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, caps={"max_tokens_per_day": 5000})
    assert engine.calls == [4, 5, 6]


def test_short_of_disk_only_pending_posts_go_out(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upkeep, "short_of_disk", lambda home, settings: True)
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10)
    assert engine.calls == []
    snapshot = Snapshot("acme/widget", 5, "h5", "b", "main")
    held = ledger.Ledger(waiting.store)
    held.finish(snapshot, "r", waiting.store.root, Status.PENDING, mode=Mode.LIVE)
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10)
    assert engine.calls == [5]


def test_the_daily_tokens_count_the_rotated_log_too(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    held.log(oak_stages.ROTATED).append({"at": clock.now(), "output_tokens": 300})
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 200})
    held.log(oak_stages.USAGE).append({"at": "2026-01-01T00:00:00+00:00", "output_tokens": 9})
    assert oak_stages.billed(held) == 500


def test_the_daily_tokens_count_a_total_only_without_a_split(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    used = held.log(oak_stages.USAGE)
    record = {"at": clock.now(), "source": "review", "run": "r1"}
    used.append(record | {"total_tokens": 900})
    used.append(record | {"input_tokens": 60, "output_tokens": 40, "total_tokens": 100})
    assert oak_stages.billed(held) == oak_stages.review_cost(held) == 1000
    settings = config.parse({**stages.MINIMAL, "limits": {"max_tokens_per_day": 1000}})
    assert not oak_stages.affordable(held, settings)


def test_the_days_usage_is_read_on_from_where_the_last_read_stopped(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    log = tmp_path / f"{oak_stages.USAGE}.jsonl"
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 0})
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 1})
    assert oak_stages.billed(held) == 1
    # A line read once is not read again: rewriting it changes nothing.
    log.write_text(log.read_text().replace('"output_tokens": 1', '"output_tokens": 7'))
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 2})
    # A line still being written is read once it is whole.
    line = json.dumps({"at": clock.now(), "output_tokens": 4}) + "\n"
    with log.open("a") as handle:
        handle.write(line[:10])
    assert oak_stages.billed(held) == 3
    with log.open("a") as handle:
        handle.write(line[10:])
    assert oak_stages.billed(held) == 7
    os.replace(log, tmp_path / f"{oak_stages.ROTATED}.jsonl")
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 8})
    assert oak_stages.billed(held) == 15
    assert [r["output_tokens"] for r in oak_stages.usage(held)] == [0, 1, 2, 4, 8]


@pytest.mark.parametrize("grown", [1, 40])
def test_a_log_given_the_inode_of_one_rotated_away_is_read_from_its_start(
    tmp_path: Path, grown: int
) -> None:
    held = store.Disk(tmp_path)
    log = tmp_path / f"{oak_stages.USAGE}.jsonl"
    for _ in range(20):
        held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 1})
    assert oak_stages.billed(held) == 20
    # Writing in place keeps the inode, as the file system may give it to the next log.
    record = {"at": clock.now(), "output_tokens": 100, "error": "a\u2028b"}
    log.write_text((json.dumps(record, ensure_ascii=False) + "\n") * grown)
    assert oak_stages.billed(held) == 20 + 100 * grown


def test_a_record_of_the_days_usage_from_an_older_release_is_read_anew(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    held.log(oak_stages.USAGE).append({"at": clock.now(), "output_tokens": 5})
    inode = (tmp_path / f"{oak_stages.USAGE}.jsonl").stat().st_ino
    kept = {"parts": [{"inode": inode, "offset": 9}], "records": [{"output_tokens": 5}]}
    disk.write(tmp_path / f"{oak_stages.RECENT}.json", kept)
    assert oak_stages.billed(held) == 5


def test_new_model_work_keeps_room_for_the_reviews_that_may_run(tmp_path: Path) -> None:
    held = store.Disk(tmp_path)
    for run, used in (("r1", 100), ("r1", 100), ("r2", 400)):
        record = {"at": clock.now(), "source": "review", "run": run, "output_tokens": used}
        held.log(oak_stages.USAGE).append(record)
    assert oak_stages.review_cost(held) == 300
    settings = config.parse(
        {
            **stages.MINIMAL,
            "limits": {"max_tokens_per_day": 1500},
            "tick": {"review_concurrency": 3},
        }
    )
    assert oak_stages.within(599, 300, settings)
    assert not oak_stages.within(600, 300, settings)
    assert not oak_stages.affordable(held, settings)
    hooks = oak_stages.hooks(settings, held)
    hooks.start("review-commit", ("runs", "acme-widget-pr1", "r3", "stages", "s"))
    for place in (("state", "chat", "x"), ("runs", "fix", "acme-widget-pr1", "r4"), None):
        with pytest.raises(oak_stages.OverBudget):
            hooks.start("chat-answer", place)
    assert [e["kind"] for e in fakes.events_of(tmp_path)] == ["budget-hit"] * 3
    roomy = dataclasses.replace(
        settings, limits=dataclasses.replace(settings.limits, max_tokens_per_day=2000)
    )
    oak_stages.hooks(roomy, held).start("chat-answer", ("state", "chat", "x"))


def test_no_review_starts_once_the_reserve_reaches_the_budget(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    used = waiting.store.log("eval/context-usage")
    for run in ("r1", "r2"):
        used.append({"at": clock.now(), "source": "review", "run": run, "output_tokens": 300})
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, caps={"max_tokens_per_day": 900})
    assert engine.calls == []
    assert [e["kind"] for e in fakes.events_of(waiting.store.root)].count("budget-hit") == 1
    engine, _ = waiting.tick(monkeypatch, published, max_prs=10, caps={"max_tokens_per_day": 901})
    assert engine.calls


def test_an_ack_in_the_conversation_counts_as_a_review_of_its_head() -> None:
    head = "ac4a500b6aaf56a85c6ea4518e9391ec59d7b4ec"
    said = lambda body, login=stages.BOT.login: {"user": {"login": login}, "body": body}  # noqa: E731
    assert tick.acked(said("ACK ac4a500\n\n<sub><code>oak · automated</code></sub>"), head)
    assert tick.acked(said("ACK ac4a500: nothing blocking (2 set aside)"), head)
    assert tick.acked(said(f"ACK {head}: nothing blocking (2 set aside)"), head)
    assert tick.acked(said("ACK AC4A500 (automated): reviewed 1 commit; no findings."), head)
    assert not tick.acked(said("ACK ac4a50"), head)
    assert not tick.acked(said("ACK e647534"), head)
    assert not tick.acked(said("Reviewed ac4a500 again: ACK"), head)


def elsewhere(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, posted: dict[str, list[dict[str, Any]]]
) -> None:
    """Makes GitHub hold these reviews and conversation comments."""
    monkeypatch.setattr(
        waiting.world.github, "pages", lambda path, field=None: posted.get(path, []), raising=False
    )


def test_a_head_the_login_reviewed_elsewhere_is_left(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere(
        waiting,
        monkeypatch,
        {
            "/repos/acme/widget/pulls/4/reviews": [
                {"id": 40, "user": {"login": BOT}, "commit_id": "h4"}
            ],
            "/repos/acme/widget/pulls/5/reviews": [
                {"id": 50, "user": {"login": BOT}, "commit_id": "old"}
            ],
            "/repos/acme/widget/pulls/6/reviews": [
                {"id": 60, "user": {"login": "someone"}, "commit_id": "h6"}
            ],
        },
    )
    engine, _ = waiting.tick(monkeypatch, published, max_prs=3)
    assert engine.calls == [4, 5, 6]
    engine, _ = waiting.tick(monkeypatch, published, max_prs=3, skip_heads_reviewed_elsewhere=True)
    assert engine.calls == [5, 6]


def test_an_ack_the_login_posted_elsewhere_leaves_the_head(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = "ac4a500b6aaf56a85c6ea4518e9391ec59d7b4ec"
    snapshot = Snapshot("acme/widget", 4, head, "b", "main")
    comments = "/repos/acme/widget/issues/4/comments"
    posted = {comments: [{"id": 7, "user": {"login": "someone"}, "body": f"ACK {head[:7]}"}]}
    elsewhere(waiting, monkeypatch, posted)
    pipeline = cast(Any, Engine(waiting.context(), published))
    assert not tick.reviewed_elsewhere(pipeline, snapshot)
    posted[comments].append({"id": 8, "user": {"login": BOT}, "body": f"ACK {head[:7]}"})
    assert tick.reviewed_elsewhere(pipeline, snapshot)
    # The ACK this home posted itself is not one from elsewhere.
    disk.write(waiting.store.root / "acks.json", {snapshot.key: {"head": head, "comment_id": 8}})
    assert not tick.reviewed_elsewhere(pipeline, snapshot)


def test_a_review_this_home_posted_is_not_one_from_elsewhere(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = {"id": 40, "user": {"login": BOT}, "commit_id": "h4"}
    elsewhere(waiting, monkeypatch, {"/repos/acme/widget/pulls/4/reviews": [review]})
    snapshot = Snapshot("acme/widget", 4, "h4", "b", "main")
    ledger.Ledger(waiting.store).landed(snapshot, 40, "m", [], waiting.store.root)
    engine, _ = waiting.tick(monkeypatch, published, max_prs=3, skip_heads_reviewed_elsewhere=True)
    assert engine.calls == [4, 5, 6]


def owned_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool, **review: Any):
    """Sets up pull request 1 at h1, reviewed and posted on by this home under recipe `r`, with
    the login's review on that head. With `recorded`, the review is in this home's ledger;
    without it, the ledger lost it."""
    settings = config.parse(
        {
            **stages.MINIMAL,
            "mode": "live",
            "review": review,
            "tick": {"skip_heads_reviewed_elsewhere": True, "max_recipe_reviews_per_day": 1},
        }
    )
    world_ = stages.World(tmp_path)
    ctx = dataclasses.replace(world_.context(), config=settings, mode=Mode.LIVE)
    run = tmp_path / "run"
    disk.write(run / "commits.json", [{"sha": f"c{n}"} for n in range(7)])
    snapshot = Snapshot("acme/widget", 1, "h1", "b", "main")
    ctx.ledger.finish(snapshot, "r", run, Status.CLEAN, mode=Mode.LIVE)
    if recorded:
        ctx.ledger.published(snapshot, 11, "m", [])
    reviews = [{"id": 11, "user": {"login": BOT}, "commit_id": "h1"}]
    monkeypatch.setattr(
        world_.github,
        "pages",
        lambda path, field=None: reviews if path.endswith("/pulls/1/reviews") else [],
        raising=False,
    )
    return ctx


@pytest.mark.parametrize("recorded", [True, False])
def test_a_chunked_review_goes_on_at_a_head_this_home_posted_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    ctx = owned_head(tmp_path, monkeypatch, recorded, max_commits_per_pr=6, coverage=True)
    engine = Engine(ctx, lambda number: Outcome.CLEAN)
    tick.reviews(cast(Any, engine), [pr(1)])
    assert engine.calls == [1]


@pytest.mark.parametrize("recorded", [True, False])
def test_a_recipe_review_of_a_head_this_home_reviewed_is_not_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    monkeypatch.setattr(Engine, "recipe", "r2")
    ctx = owned_head(tmp_path, monkeypatch, recorded)
    engine = Engine(ctx, lambda number: Outcome.CLEAN)
    tick.reviews(cast(Any, engine), [pr(1)])
    assert engine.calls == [1]


def test_a_failed_read_of_reviews_elsewhere_reviews_the_head(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(path: str, field: str | None = None) -> list[Any]:
        raise errors.Error("GitHub down")

    monkeypatch.setattr(waiting.world.github, "pages", down, raising=False)
    engine, _ = waiting.tick(monkeypatch, published, max_prs=3, skip_heads_reviewed_elsewhere=True)
    assert engine.calls == [4, 5, 6]


class Relisting:
    """A tick whose queue is listed again: the review of pull request 5 takes two minutes, during
    which pull request 4 moves to a new head and 7 opens."""

    def __init__(self, waiting: Queue, monkeypatch: pytest.MonkeyPatch) -> None:
        self.waiting, self.monkeypatch = waiting, monkeypatch
        self.ahead = 0.0
        real = time.monotonic
        monkeypatch.setattr(tick.time, "monotonic", lambda: real() + self.ahead)
        moved = {**pr(4), "head": {"sha": "h4b"}}
        self.listed = [pr(n) for n in range(1, 7)]
        self.later = [pr(1), pr(2), pr(3), moved, pr(5), pr(6), pr(7)]
        self.lists = 0

    def review(self, number: int) -> Outcome:
        if number == 5:
            self.ahead += 120
            self.listed = self.later
        return Outcome.PUBLISHED

    def refresh(self) -> list[dict[str, Any]]:
        self.lists += 1
        return self.listed

    def tick(self, refresh: Callable[[], list[dict[str, Any]]], **limits: Any) -> list[int]:
        self.monkeypatch.setattr(host, "memory_level", lambda: None)
        engine = Engine(self.waiting.context(**limits), self.review)
        tick.reviews(cast(Any, engine), [pr(n) for n in range(1, 7)], refresh=refresh)
        return engine.calls


def test_a_queue_listed_again_takes_new_heads_in_the_same_tick(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    relisting = Relisting(waiting, monkeypatch)
    calls = relisting.tick(relisting.refresh, max_prs=10, queue_refresh_secs=60)
    # 4 again at its new head and 7, new; 5, taken at its head already, is not taken again.
    assert calls == [4, 5, 4, 6, 7]
    assert relisting.lists == 1


def test_a_queue_listed_again_keeps_to_the_caps(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    relisting = Relisting(waiting, monkeypatch)
    assert relisting.tick(relisting.refresh, max_prs=3, queue_refresh_secs=60) == [4, 5, 4]
    relisting = Relisting(waiting, monkeypatch)
    two = {"review_concurrency": 2, "queue_refresh_secs": 60}
    assert sorted(relisting.tick(relisting.refresh, max_prs=10, **two)) == [4, 4, 5, 6, 7]
    relisting = Relisting(waiting, monkeypatch)
    assert sorted(relisting.tick(relisting.refresh, max_prs=4, **two)) == [4, 4, 5, 6]
    # Past the window no review starts, and the queue is not listed again.
    relisting = Relisting(waiting, monkeypatch)
    late = {"queue_refresh_secs": 60, "run_timeout_secs": 60}
    assert relisting.tick(relisting.refresh, max_prs=10, **late) == [4, 5]
    assert relisting.lists == 0


def test_a_long_tick_keeps_recording_the_queue_after_its_window(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readers see the queue `queue.json` holds, so it is recorded again past the tick's window,
    each time within a deadline of its own, and a listing that fails is left for the next."""
    ctx = dataclasses.replace(waiting.context(queue_refresh_secs=60), deadline=clock.Deadline(0))
    lists: list[float] = []
    twice = threading.Event()

    def record(pipeline: Any) -> list[dict[str, Any]]:
        lists.append(pipeline.ctx.deadline.remaining())
        if len(lists) == 2:
            twice.set()
        if len(lists) == 1:
            raise errors.Error("GitHub is down")
        return []

    class Soon(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            return super().wait(0.01)

    monkeypatch.setattr(tick, "record_queue", record)
    monkeypatch.setattr(tick, "threading", SimpleNamespace(Event=Soon, Thread=threading.Thread))
    with tick.listing(cast(Any, SimpleNamespace(ctx=ctx, within=ctx_within(ctx)))):
        assert twice.wait(5)
    assert all(left > 60 for left in lists[:2])


def ctx_within(ctx: Context) -> Callable[[clock.Deadline], Any]:
    return lambda deadline: SimpleNamespace(ctx=dataclasses.replace(ctx, deadline=deadline))


def test_a_queue_is_listed_once_per_tick_unless_asked(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    relisting = Relisting(waiting, monkeypatch)
    assert relisting.tick(relisting.refresh, max_prs=10) == [4, 5, 6]
    assert relisting.lists == 0


@pytest.mark.parametrize(
    "failure", [errors.Error("GitHub down"), errors.Expired("run deadline exceeded")]
)
def test_a_queue_that_cannot_be_listed_again_is_kept(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    relisting = Relisting(waiting, monkeypatch)
    said: list[str] = []
    monkeypatch.setattr(tick.log, "info", said.append)

    def down() -> list[dict[str, Any]]:
        relisting.lists += 1
        raise failure

    assert relisting.tick(down, max_prs=10, queue_refresh_secs=60) == [4, 5, 6]
    assert relisting.lists == 1
    assert any(str(failure) in line for line in said)


def test_a_stopped_tick_is_not_kept_going_by_a_failed_listing(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    relisting = Relisting(waiting, monkeypatch)
    ctx = waiting.context(max_prs=10, queue_refresh_secs=60)

    def stopped() -> list[dict[str, Any]]:
        ctx.deadline.stop.set()
        raise errors.Expired("the run was stopped")

    engine = Engine(ctx, relisting.review)
    with pytest.raises(errors.Expired):
        tick.reviews(cast(Any, engine), [pr(n) for n in range(1, 7)], refresh=stopped)


def test_the_check_for_reviews_left_waiting_lists_nothing_again(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    lists: list[int] = []
    engine = Engine(waiting.context(queue_refresh_secs=60), published)
    reviewing = tick._Reviewing(
        cast(Any, engine),
        [pr(4)],
        refresh=lambda: lists.append(1) or [pr(4)],
        fetched=time.monotonic() - 3600,
    )
    assert reviewing.pick(take=False) is not None
    assert lists == []
    assert reviewing.taken == set()


def test_a_queue_listed_again_asks_github_once_per_head_reviewed_elsewhere(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def pages(path: str, field: str | None = None) -> list[Any]:
        asked.append(path)
        return (
            [{"id": 60, "user": {"login": BOT}, "commit_id": "h6"}] if "/pulls/6/" in path else []
        )

    monkeypatch.setattr(waiting.world.github, "pages", pages, raising=False)
    relisting = Relisting(waiting, monkeypatch)
    elsewhere = {"skip_heads_reviewed_elsewhere": True, "queue_refresh_secs": 60}
    assert relisting.tick(relisting.refresh, max_prs=10, **elsewhere) == [4, 5, 4, 7]
    assert asked.count("/repos/acme/widget/pulls/6/reviews") == 1


@pytest.mark.parametrize("secs", [-1, 1, 59])
def test_the_queue_refresh_is_off_or_at_least_a_minute(secs: int) -> None:
    with pytest.raises(errors.ConfigError, match="queue_refresh_secs"):
        config.parse({**stages.MINIMAL, "tick": {"queue_refresh_secs": secs}})
    assert config.parse({**stages.MINIMAL, "tick": {"queue_refresh_secs": 60}})


@pytest.mark.parametrize(("failing", "again"), [(5, True), (4, False)])
def test_a_pick_out_of_time_leaves_reviews_waiting_and_the_tick_going_on(
    waiting: Queue, monkeypatch: pytest.MonkeyPatch, failing: int, again: bool
) -> None:
    def pages(path: str, field: str | None = None) -> list[Any]:
        if f"/pulls/{failing}/" in path:
            raise errors.Expired("run deadline exceeded")
        return []

    monkeypatch.setattr(waiting.world.github, "pages", pages, raising=False)
    # The tick does not fail: what it could not choose waits, and its after-work still runs.
    _, reviewed = waiting.tick(
        monkeypatch, published, max_prs=10, skip_heads_reviewed_elsewhere=True
    )
    assert reviewed.waiting
    assert reviewed.next is (tick.Next.NOW if again else tick.Next.SCHEDULE)


@pytest.mark.parametrize(("again", "paused"), [(True, []), (False, [60])])
def test_the_loop_ticks_at_once_after_a_tick_out_of_time_only_after_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: bool, paused: list[float]
) -> None:
    ticks: list[int] = []
    waited: list[float] = []

    def once(home: Path, *, mode: Mode | None = None, stop: Any = None) -> tick.TickReport:
        ticks.append(1)
        if len(ticks) > 1:
            raise SystemExit(0)
        raise tick.OutOfTime("run deadline exceeded", again=again)

    monkeypatch.setattr(daemon, "once", once)
    monkeypatch.setattr(daemon, "pause", waited.append)
    monkeypatch.setattr(process, "stop_descendants", lambda: None)
    with pytest.raises(SystemExit):
        daemon.loop(tmp_path, 60)
    assert (len(ticks), waited) == (2, paused)
