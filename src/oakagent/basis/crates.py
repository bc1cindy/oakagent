"""Crates for agents, apart from the user's own: fetched before a stage, read-only inside it, so
neither an agent nor the code it builds changes the crates a later review compiles.

Each set of manifests and lockfiles has a cache of its own."""

import hashlib
import json
import os
import re
import time
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path

from oakagent.basis import clock, errors, log, process
from oakagent.basis.sandbox import Network, Proxied, Sandbox

# `TIMEOUT` is one budget for every lockfile of a stage. `MAX_LOCKS` bounds how many lockfiles a
# tree may make it fetch.
TIMEOUT = 600
MAX_LOCKS = 16
# How long the crates a fetch in a VM could not get are left missing before it is tried again.
RETRY = 600
# A target's name, which names its source file. A manifest is the pull request's text, so a name of
# any other form could lead outside its folder.
NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _built(lock: Path, root: Path) -> bool:
    """Returns whether `lock` lies in a build's output: a `target` folder beside a `Cargo.toml`."""
    folders = lock.relative_to(root).parents
    return any(
        (root / f).name == "target" and (root / f).parent.joinpath("Cargo.toml").is_file()
        for f in folders
    )


def roots(inputs: Path) -> list[Path]:
    """Returns the folders of a stage's inputs that may hold cargo projects."""
    return [inputs / "repo", inputs / "context"]


def pinned(folders: Sequence[Path]) -> dict[str, bytes]:
    """Returns the manifests and lockfiles under `folders`, outside build output, each by the
    index of its folder and its path there. A link is left out, since it could name a file of the
    host. Empty without a lockfile."""
    found = {
        f"{index}/{path.relative_to(folder)}": path.read_bytes()
        for index, folder in enumerate(folders)
        for name in ("Cargo.lock", "Cargo.toml")
        for path in sorted(folder.rglob(name))
        if path.is_file() and not path.is_symlink() and not _built(path, folder)
    }
    return found if any(Path(name).name == "Cargo.lock" for name in found) else {}


def key(files: Mapping[str, bytes]) -> str:
    """Returns the name of the cache `fetch` fills from `files`."""
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()[:32]


def _failed(cache: Path) -> Path:
    return cache.with_name(f"{cache.name}.failed")


def settled(cache: Path) -> bool:
    """Returns whether `cache` needs no fetch: it holds every crate, or a fetch that missed some
    ended less than `RETRY` ago."""
    try:
        return cache.is_dir() and time.time() - _failed(cache).stat().st_mtime < RETRY
    except FileNotFoundError:
        return True


# The folder where cargo looks for a target of each kind that names no path.
TARGETS = {"bin": "src/bin", "example": "examples", "test": "tests", "bench": "benches"}


def _skeleton(files: Mapping[str, bytes], into: Path) -> None:
    """Writes `files` under `into`, with an empty source for each target cargo looks for before
    it reads a manifest's dependencies."""
    for name, data in files.items():
        path = into / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if path.name != "Cargo.toml":
            continue
        sources = ["src/lib.rs", "src/main.rs"]
        try:
            manifest = tomllib.loads(data.decode())
            for kind, folder in TARGETS.items():
                named = [
                    target["name"] for target in manifest.get(kind, []) if "path" not in target
                ]
                sources += [f"{folder}/{target}.rs" for target in named if NAME.fullmatch(target)]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass  # Cargo reports what is wrong with the manifest.
        for source in sources:
            (path.parent / source).parent.mkdir(parents=True, exist_ok=True)
            (path.parent / source).touch()


# Fetches for each manifest after the first two arguments, cargo and the folder the crates are
# left in, and prints a line for each that failed. Cargo's tags would mark the crates as a build
# cache, and the copy turns the links git makes between and inside its checkouts into plain files:
# neither a tagged folder nor a link leaves a VM.
FETCH = """
cargo=$1 kept=$2; shift 2
for manifest; do
  said=$("$cargo" fetch --locked --manifest-path "$manifest" 2>&1) ||
    printf '%s: %s\\n' "$manifest" "$(printf '%s' "$said" | tail -n 1)"
done
mkdir -p "$CARGO_HOME"
rm -f "$CARGO_HOME"/registry/CACHEDIR.TAG "$CARGO_HOME"/git/CACHEDIR.TAG
cp -rL "$CARGO_HOME" "$kept"
"""


def fetch(
    files: Mapping[str, bytes],
    cache: Path,
    *,
    cargo: str,
    sandbox: Sandbox,
    network: Network | Proxied,
    env: Mapping[str, str],
    work: Path,
    hidden: Sequence[Path],
    deadline: clock.Deadline,
    limits: process.Limits,
) -> None:
    """Fetches into `cache` the crates of the first `MAX_LOCKS` lockfiles of `files` (`pinned`),
    in one session of a VM, whose writes reach no cache of the host by themselves.

    What the VM returns is not checked, so `cache` is named for everything the VM was given
    (`key`): only a review of the same manifests and lockfiles reads what theirs made. A failure
    leaves crates missing until a fetch after `RETRY`."""
    inputs, home, kept = work / "input", work / "home", work / "kept"
    _skeleton(files, inputs)
    found = sorted((n for n in files if Path(n).name == "Cargo.lock"), key=lambda n: n.count("/"))
    if len(found) > MAX_LOCKS:
        log.info(f"{len(found)} lockfiles; fetching for the first {MAX_LOCKS}")
    manifests = [str((inputs / name).with_name("Cargo.toml")) for name in found[:MAX_LOCKS]]
    argv = ["/bin/sh", "-c", FETCH, "fetch", cargo, str(kept), *manifests]
    try:
        with sandbox.session(argv, work=work, network=network, hidden=hidden, keep=[kept]) as vm:
            done = process.run(
                vm,
                cwd=work,
                env={**env, "CARGO_HOME": str(home)},
                timeout=TIMEOUT,
                deadline=deadline,
                limits=limits,
            )
        failures = [line.replace(f"{inputs}/", "") for line in done.out.splitlines()]
        if done.code or not kept.is_dir():
            failures.append(done.err.strip()[-300:] or f"the fetch exited {done.code}")
    except (errors.ConfigError, errors.Error) as error:
        failures = [str(error)]
    for failure in failures[: MAX_LOCKS + 1]:
        log.info(f"crates not fetched for {failure[:300]}")
    kept.mkdir(exist_ok=True)
    cache.parent.mkdir(parents=True, exist_ok=True)
    if failures:
        _failed(cache).touch()
    else:
        _failed(cache).unlink(missing_ok=True)
    if cache.exists():
        os.rename(cache, work / "replaced")
    os.rename(kept, cache)
