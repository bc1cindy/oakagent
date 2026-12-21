"""The home on disk: its layout, and the upkeep that keeps runs, sessions and the Nix store in
bounds."""

import contextlib
import json
import os
import re
import shutil
import signal
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from oakagent import ledger
from oakagent.basis import config as coreconfig
from oakagent.basis import (
    disk,
    errors,
    events,
    host,
    log,
    process,
    stage,
    store,
)
from oakagent.checks import acks
from oakagent.config import Config
from oakagent.feedback import harvest
from oakagent.review import run

HOME_ENV = "OAKAGENT_HOME"
DEFAULT_HOME = "~/.local/share/oakagent"
GB = 1024**3
DAY = 86400
NIX_SECONDS = 900
GC_SECONDS = 900
LOG_BYTES = 64 * 1024**2
# The most the commit caches take in all when `limits.keep_closed_days` does not age them out, and
# the most one crate cache takes before it starts over.
COMMIT_CACHE_BYTES = 8 * GB
CARGO_HOME_BYTES = 8 * GB
TERM_GRACE = 0.5
RUN_NAME = re.compile(r"[0-9a-f]{32}")
# The names `Store.workdir` gives, and those of the folders and audits a checker adds beside them.
WORKDIR = re.compile(r"[0-9a-f]{32}(?![0-9a-f])")
CITED = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
# The stage folders of fix runs, one level deeper than a review's.
FIX_RUNS = "runs/fix/*/*/stages/*"


def default_home() -> Path:
    """Returns the home when `--home` is not given: `$OAKAGENT_HOME`, else
    `~/.local/share/oakagent`."""
    return Path(os.environ.get(HOME_ENV) or DEFAULT_HOME).expanduser()


def layout(home: Path) -> None:
    """Creates the directories every command expects under the home. A new home is private, since
    it holds the token, the config and the service's env file. `codex login` signs in only to a
    folder that exists."""
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("state", "runs", "cache/repos", "codex"):
        (home / name).mkdir(parents=True, exist_ok=True)


def prepare(home: Path, settings: Config, *, short_ok: bool = False) -> None:
    """Runs the upkeep due before any work: it clears leftovers of killed runs and agent sessions
    and trims the Nix store. What needs no room on the disk goes first, and a step that fails, as
    a write to a full disk does, stops none of the others.

    Under `limits.min_free_gb` free it cleans harder: each pull request keeps only its newest run
    besides those its records need, each finished session only the harness's own records, and the
    commit caches keep to `COMMIT_CACHE_BYTES`. When free disk space is still under the floor it
    raises `errors.Error`, or with `short_ok`, as for a tick that still posts what needs no disk,
    records it and goes on."""
    limits = settings.limits
    # A fix holds its own lock and may run longer than a tick: its attempt is not a leftover.
    runtime_age = 2 * max(settings.tick.run_timeout_secs, settings.fix.run_timeout_secs or 0)
    state = home / "state"
    with _apart(home / "runs"):
        sweep(home, runtime_age=runtime_age, keep=limits.keep_runs_per_pr)
    with _apart(state):
        trim_state(home, limits.keep_closed_days)
    with _apart(home / "cache"):
        trim_repos(home)
    with _apart(state):
        if (known := forget(home, limits.keep_closed_days)) is not None:
            acks.forget(store.Disk(state), known)
    trim_nix_store(home, settings.limits)
    if not short_of_disk(home, settings):
        return
    log.info("free disk space under limits.min_free_gb; cleaning harder")
    with _apart(home / "runs"):
        sweep(home, runtime_age=runtime_age, keep=1, left=0)
    with _apart(state):
        trim_state(home, 0)
    if not short_of_disk(home, settings):
        return
    if not short_ok:
        raise errors.Error("insufficient free disk space")
    free = shutil.disk_usage(home).free / GB
    log.info(f"{free:.1f} GB free, under limits.min_free_gb; only posts and ACKs go out")
    with _apart(state):
        events.emit(state, "disk-floor", free_gb=round(free, 1))


def short_of_disk(home: Path, settings: Config) -> bool:
    """Returns whether free disk space is under `limits.min_free_gb`, so no review starts."""
    return shutil.disk_usage(home).free < settings.limits.min_free_gb * GB


def referenced_runs(home: Path) -> set[str]:
    """Returns the runs that the ledger, the fix record or evaluation cases still point to. Of a
    pull request's publications only the latest counts, because its run holds the evidence of the
    bot's last words on it."""
    state = home / "state"
    recorded = disk.read(state / "state.json", ledger.empty())
    posts = sorted(recorded.get("publications", []), key=lambda p: p.get("at", ""))
    latest = {p.get("key"): p for p in posts}
    records = [
        *state.glob("state-*.json"),
        state / f"{ledger.FIXES}.json",
        *(state / "eval/cases").glob("*.json"),
    ]
    texts = [
        json.dumps(recorded | {"publications": list(latest.values())}),
        *(path.read_text(errors="replace") for path in records if path.is_file()),
    ]
    return {name for text in texts for name in CITED.findall(text)}


def forget(home: Path, days: int) -> set[str] | None:
    """Forgets the pull requests no listing found open for `days`: their records, the bulk of their
    feedback, and their runs once none started in that time. A run an evaluation case cites, or
    whose post is unsettled, stays. Returns the pull requests still known, or `None` when nothing
    may be forgotten."""
    held = store.Disk(home / "state")
    known = ledger.Ledger(held).prune(days)
    if known is None:
        return None
    harvest.forget(held, known)
    folders = {run.folder(*_split(key)) for key in known}
    cited = referenced_runs(home)
    for pr in (home / "runs").glob("*"):
        runs = runs_of(pr)
        if pr.name in folders or not runs or time.time() - max(map(started, runs)) < days * DAY:
            continue
        for path in runs:
            with _apart(path):
                if path.name not in cited and not unsettled(path):
                    disk.remove_tree(path)
        with contextlib.suppress(OSError):
            pr.rmdir()
    return known


@contextlib.contextmanager
def _apart(path: Path) -> Iterator[None]:
    """Logs an error met cleaning `path` instead of raising it, so one run's folder stops neither
    the cleaning of the others nor the tick."""
    try:
        yield
    except (*errors.OPERATIONAL, ValueError) as error:
        log.info(f"{path} not cleaned: {error}")


def _split(key: str) -> tuple[str, int]:
    repo, number = key.rsplit("#", 1)
    return repo, int(number)


def runs_of(pr: Path) -> list[Path]:
    """Returns a pull request's run folders, the ones named as a run id."""
    if not pr.is_dir():
        return []
    return [path for path in pr.iterdir() if path.is_dir() and RUN_NAME.fullmatch(path.name)]


def started(path: Path) -> float:
    """Returns a run's start in seconds. A run's name is a UUIDv7, which begins with its start in
    milliseconds."""
    return int(path.name[:12], 16) / 1000


def sweep(home: Path, *, runtime_age: float, keep: int = 1, left: int = disk.LEFT_LIMIT) -> None:
    """Removes the credentials in runtime dirs, the working folders and the build caches that
    killed runs leave behind.

    Results and logs are kept; only regenerable or secret material goes. Attempts older than the
    runtime age are stripped to `left` bytes each, and each PR keeps its `keep` most
    recent runs plus every run that a record still cites. A run deferred through no fault of its
    pull request, as when a lock was held, goes at once and takes none of those places. The fix
    runs of each pull request or issue are kept by the same count, plus the run the fix record
    names for each request, which a live fix still acts from.
    """
    stop_orphans(home, runtime_age)
    moment = time.time()
    kept = referenced_runs(home)
    for path in (home / "state/runtime").glob("*"):
        with _apart(path):
            if path.is_dir() and moment - path.stat().st_mtime > runtime_age:
                disk.remove_tree(path)
    with _apart(home / "state"):
        sweep_workdirs(home, runtime_age)
    # A run killed mid-build leaves its caches and its sessions' temporary files behind. An attempt
    # newer than `runtime_age` may still be building, so it is left alone.
    for folder in [*home.glob("runs/*/*/stages/*"), *home.glob(FIX_RUNS)]:
        with _apart(folder):
            works = [p for p in (folder / "input", *folder.glob("attempt-*")) if p.is_dir()]
            old = [p for p in (folder, *works) if moment - _changed(p, moment) > runtime_age]
            for path in old:
                with _apart(path), _dated(path):
                    if path == folder:
                        stage.cap_beside(path, left)
                    else:
                        stage.strip(path, left)
    for pr in (home / "runs").glob("*"):
        with _apart(pr):
            deferred, runs = [], []
            for path in runs_of(pr):
                (deferred if run.deferred(path) else runs).append(path)
            runs.sort(key=lambda path: path.stat().st_mtime)
            for stale in [*deferred, *runs[:-keep]]:
                if stale.name not in kept and not unsettled(stale):
                    disk.remove_tree(stale)
    for request in (home / "runs/fix").glob("*"):
        with _apart(request):
            runs = sorted(runs_of(request), key=lambda path: path.stat().st_mtime)
            for stale in runs[:-keep]:
                if stale.name not in kept:
                    disk.remove_tree(stale)


def _changed(path: Path, gone: float) -> float:
    """Returns when `path` last changed, or `gone` once another process removed it."""
    try:
        return path.lstat().st_mtime
    except FileNotFoundError:
        return gone


@contextlib.contextmanager
def _dated(path: Path) -> Iterator[None]:
    """Keeps the time of `path` through its cleaning, so a harder pass still finds it old."""
    found = path.lstat()
    try:
        yield
    finally:
        os.utime(path, ns=(found.st_atime_ns, found.st_mtime_ns), follow_symlinks=False)


def sweep_workdirs(home: Path, age: float) -> None:
    """Removes the working folders under the state older than `age`, which only a process killed
    before its cleanup leaves. One a record in the state names stays: a reply quotes the
    experiments logged there."""
    state, moment = home / "state", time.time()
    old = [
        path
        for path in state.glob("*/*")
        if WORKDIR.match(path.name) and moment - _changed(path, moment) > age
    ]
    if not old:
        return
    records = [path.read_text(errors="replace") for path in state.glob("*.json")]
    named = {name for text in records for name in CITED.findall(text)}
    for path in old:
        with _apart(path):
            if path.name[:32] not in named:
                disk.remove_tree(path)


def trim_state(home: Path, days: int) -> None:
    """Removes the commit caches no review used for `days`; with no `days`, the least recently
    used past `COMMIT_CACHE_BYTES` in all. The context-usage and wishes logs start over past
    `LOG_BYTES`, each keeping its previous part. A crate cache past `CARGO_HOME_BYTES` starts over,
    and the settling and cut records forget the pull requests no longer open."""
    held = store.Disk(home / "state")
    for name in ("eval/context-usage", "eval/wishes"):
        log = held.log(name).path
        with contextlib.suppress(FileNotFoundError):
            if log.stat().st_size > LOG_BYTES:
                os.replace(log, log.with_suffix(".1.jsonl"))
    for crates in (held.root / "cargo-home").glob("*"):
        if crates.is_dir() and size(crates) > CARGO_HOME_BYTES:
            with contextlib.suppress(errors.Busy, OSError), held.lock("cargo-home"):
                disk.remove_tree(crates)
    moment = time.time()

    def used(cache: Path) -> float:
        return max(path.stat().st_mtime for path in (cache, cache / "samples") if path.exists())

    caches = sorted((held.root / "commit-cache").glob("*"), key=used)
    if days:
        stale = [cache for cache in caches if moment - used(cache) > days * DAY]
    else:
        sizes = [size(cache) for cache in caches]
        total, stale = sum(sizes), []
        for cache, bytes_ in zip(caches, sizes, strict=True):
            if total <= COMMIT_CACHE_BYTES:
                break
            stale.append(cache)
            total -= bytes_
    for cache in stale:
        with contextlib.suppress(errors.Busy, OSError), held.lock("cache-" + cache.name):
            disk.remove_tree(cache)
    trim_records(held)


def size(folder: Path) -> int:
    """Returns the bytes of the files under `folder`, links not followed."""
    total = 0
    for current, _, files in os.walk(folder):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(current, name)).st_size
    return total


def open_now(listing: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    """Returns the repositories `open-prs.json` holds a full listing of, and the pull requests
    their last listing found open."""
    times, opened = listing.get("at", {}), listing.get("open", {})
    found = {k for k, seen in opened.items() if seen >= times.get(k.rsplit("#", 1)[0], "~")}
    return set(times), found


def trim_records(held: store.Store) -> None:
    """Forgets the settling and cut records of the pull requests their repository's last full
    listing did not find open."""
    repos, found = open_now(held.document("open-prs").read({}))

    def gone(key: str) -> bool:
        return key.rsplit("#", 1)[0] in repos and key not in found

    for name in ("settling", "cut-reviews"):
        document = held.document(name)
        if any(map(gone, document.read({}))):
            with document.mutate({}) as record:
                for key in [k for k in record if gone(k)]:
                    del record[key]


def trim_repos(home: Path) -> None:
    """Deletes from each clone under `cache/repos` the heads of the pull requests its repository's
    last full listing did not find open, then collects what no ref reaches any more and the
    worktrees left behind. A clone a fetch holds waits for a later tick."""
    repos, found = open_now(disk.read(home / "state/open-prs.json", {}))
    cache = home / "cache/repos"
    for repo in repos:
        path = cache / repo.replace("/", "-")
        if not path.is_dir():
            continue
        kept = {k.rsplit("#", 1)[1] for k in found if k.rsplit("#", 1)[0] == repo}
        try:
            with disk.lock(cache / f"{path.name}.lock"):
                listed = _git(path, "for-each-ref", "--format=%(refname)", "refs/review/")
                stale = [ref for ref in listed.split() if ref.rsplit("/", 1)[1] not in kept]
                if stale:
                    _git(
                        path, "update-ref", "--stdin", stdin="".join(f"delete {r}\n" for r in stale)
                    )
                    # A fix beside the tick holds commits no ref reaches until it pushes them.
                    _git(path, "gc", "--prune=1.day.ago", "--quiet", timeout=GC_SECONDS)
                    log.info(f"{repo}: dropped {len(stale)} closed pull request heads")
                _git(path, "worktree", "prune")
        except (errors.Busy, *errors.OPERATIONAL) as error:
            log.info(f"{repo}: clone not trimmed: {error}")


def _git(path: Path, *args: str, stdin: str | None = None, timeout: float = 120) -> str:
    done = process.run(
        ["git", f"--git-dir={path}", *args], env=process.git_env(), stdin=stdin, timeout=timeout
    )
    if done.code != 0:
        raise errors.Error(done.err.strip() or f"git exited {done.code}")
    return done.out


def unsettled(path: Path) -> bool:
    """Returns whether a post was tried from this run with no record yet of whether it landed."""
    attempt = path / "publication-attempt.json"
    return attempt.is_file() and not run.settled(path, disk.read(attempt, {}))


def _within(path: Path | None, roots: list[Path]) -> bool:
    return path is not None and any(path == root or root in path.parents for root in roots)


def stop_orphans(home: Path, age: float) -> None:
    """Stops the processes a stage detached and init adopted before the stage's census saw them.

    Only init's children older than `age` are stopped, since no live run reaches them. Each must
    also run in, name, or have a descendant naming, this home's runs or runtime dirs. A build tool
    gives its path away by its working directory, the test binary it starts by its own name, and a
    server started by a relative path only by where it runs.

    A child of init that this process descends from is never stopped. A command given a run's
    path names the runs itself, and the login server it was started through is an old child of
    init: without this, the command would stop every session of that server, its own included.
    """
    table = host.commands()
    places = (f"{home / 'runs'}/", f"{home / 'state/runtime'}/")
    # The kernel reports where a process runs with every link resolved.
    resolved = [Path(os.path.realpath(place)) for place in places]
    children: dict[int, list[int]] = {}
    for pid, entry in table.items():
        children.setdefault(entry.parent, []).append(pid)

    def tree(pid: int) -> list[int]:
        found, stack = [], [pid]
        while stack:
            found.append(stack.pop())
            stack.extend(children.get(found[-1], []))
        return found

    doomed: set[int] = set()
    for pid, entry in table.items():
        if (
            entry.parent == 1
            and entry.seconds > age
            and os.getpid() not in tree(pid)
            and (
                _within(host.cwd(pid), resolved)
                or any(place in table[p].line for p in tree(pid) if p in table for place in places)
            )
        ):
            doomed.update(tree(pid))
    for signum in (signal.SIGTERM, signal.SIGKILL):
        for pid in doomed:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signum)
        if signum == signal.SIGTERM and doomed:
            time.sleep(TERM_GRACE)
    if doomed:
        log.info(f"stopped {len(doomed)} processes left by finished runs")


def trim_nix_store(home: Path, limits: coreconfig.Limits) -> None:
    """Collects garbage in the Nix store, which keeps every closure the reviews build. Below
    `nix_gc_below_gb` free, unreferenced paths are deleted until `nix_gc_target_gb` is free
    again."""
    free = shutil.disk_usage(home).free
    below, target = limits.nix_gc_below_gb, limits.nix_gc_target_gb
    nix = host.nix()
    if not below or free >= below * GB or nix is None:
        return
    argv = [str(nix), "store", "gc", "--max", str(int(target * GB - free))]
    try:
        done = process.run(argv, timeout=NIX_SECONDS)
    except errors.OPERATIONAL as error:
        log.info(f"nix store not trimmed: {error}")
        return
    if done.code != 0:
        log.info(f"nix store not trimmed: {done.err.strip() or f'nix exited {done.code}'}")
        return
    log.info(
        f"nix store trimmed: {free / GB:.0f} -> {shutil.disk_usage(home).free / GB:.0f} GB free"
    )
