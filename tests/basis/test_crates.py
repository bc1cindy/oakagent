import contextlib
import os
import shutil
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import clock, crates, errors, process, sandbox

LIMITS = process.Limits(4096, 4096, 6144, 0, 0)


def tree(root: Path, manifest: str = "", lock: str = "") -> Path:
    root.mkdir(parents=True)
    (root / "Cargo.toml").write_text(manifest)
    (root / "Cargo.lock").write_text(lock)
    return root


def test_a_cache_is_named_for_every_manifest_and_lockfile_and_nothing_else(tmp_path: Path):
    names = {
        crates.key(crates.pinned([tree(tmp_path / name, manifest, lock)]))
        for name, manifest, lock in (("a", "", ""), ("b", "x", ""), ("c", "", "x"))
    }
    assert len(names) == 3
    same = tree(tmp_path / "d")
    (same / "build.rs").write_text("fn main() {}")
    (same / "target/debug").mkdir(parents=True)
    (same / "target/debug/Cargo.toml").write_text("built")
    assert crates.key(crates.pinned([same, tmp_path / "missing"])) in names


def test_a_linked_manifest_is_not_sent_and_no_lockfile_needs_no_fetch(tmp_path: Path):
    (tmp_path / "secret").write_text("canary")
    root = tree(tmp_path / "repo")
    (root / "inner").mkdir()
    (root / "inner/Cargo.toml").symlink_to(tmp_path / "secret")
    assert set(crates.pinned([root])) == {"0/Cargo.toml", "0/Cargo.lock"}
    (root / "Cargo.lock").unlink()
    assert crates.pinned([root]) == {}


FAKE_CARGO = """#!/bin/sh
for manifest; do :; done
folder=$(dirname "$manifest")
test -f "$folder/src/bin/tool.rs" && test -f "$folder/src/lib.rs" || exit 9
grep -q broken "$manifest" && { echo "no such crate" >&2; exit 101; }
mkdir -p "$CARGO_HOME/registry/src/one"
echo tagged > "$CARGO_HOME/registry/CACHEDIR.TAG"
echo source > "$CARGO_HOME/registry/src/one/lib.rs"
ln "$CARGO_HOME/registry/src/one/lib.rs" "$CARGO_HOME/registry/src/one/hard.rs"
ln -s lib.rs "$CARGO_HOME/registry/src/one/soft.rs"
"""


class Open:
    """Runs a session's command as given."""

    @contextlib.contextmanager
    def session(self, argv: Sequence[str], **_: Any) -> Iterator[list[str]]:
        yield list(argv)


def fetched(tmp_path: Path, manifest: str) -> Path:
    """Fetches for one project with a stand-in cargo and returns its cache."""
    cargo = tmp_path / "cargo"
    cargo.write_text(FAKE_CARGO)
    cargo.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    cache = tmp_path / "caches/key"
    crates.fetch(
        {"0/Cargo.toml": manifest.encode(), "0/Cargo.lock": b""},
        cache,
        cargo=str(cargo),
        sandbox=Open(),
        network=sandbox.Network.NONE,
        env={"PATH": "/usr/bin:/bin"},
        work=work,
        hidden=[],
        deadline=clock.Deadline(30),
        limits=LIMITS,
    )
    shutil.rmtree(work)
    return cache


TOOL = """[[bin]]
name = "tool"
[[bin]]
name = "../../../../escaped"
"""


def test_fetched_crates_come_back_as_plain_untagged_files(tmp_path: Path):
    cache = fetched(tmp_path, TOOL)
    kept = cache / "registry/src/one"
    assert not (cache / "registry/CACHEDIR.TAG").exists()
    for name in ("lib.rs", "hard.rs", "soft.rs"):
        assert (kept / name).read_text() == "source\n"
        assert not (kept / name).is_symlink() and (kept / name).stat().st_nlink == 1
    assert crates.settled(cache)
    assert not list(tmp_path.rglob("escaped.rs"))


def test_a_fetch_that_missed_crates_is_tried_again_only_later(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    cache = fetched(tmp_path, TOOL + "# broken")
    assert "crates not fetched for 0/Cargo.toml: no such crate" in capsys.readouterr().err
    assert crates.settled(cache)
    old = time.time() - crates.RETRY - 1
    os.utime(cache.with_name("key.failed"), (old, old))
    assert not crates.settled(cache)
    assert crates.settled(fetched(tmp_path, TOOL))
    assert (cache / "registry/src/one/lib.rs").exists()
    assert not cache.with_name("key.failed").exists()


def test_a_tree_of_many_lockfiles_fetches_the_first_few_under_the_limits_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    ran: list[tuple[list[str], dict[str, Any]]] = []

    def run(argv: list[str], **options: Any) -> process.Completed:
        ran.append((argv, options))
        raise errors.Stalled("cargo ran past 600s")

    monkeypatch.setattr(process, "run", run)
    names = ["0", *(f"0/vendor/c{i:02}" for i in range(crates.MAX_LOCKS + 5))]
    crates.fetch(
        {f"{name}/{file}": b"" for name in names for file in ("Cargo.toml", "Cargo.lock")},
        tmp_path / "caches/key",
        cargo="/bin/cargo",
        sandbox=Open(),
        network=sandbox.Network.NONE,
        env={},
        work=tmp_path / "work",
        hidden=[],
        deadline=clock.Deadline(30),
        limits=LIMITS,
    )
    [(argv, options)] = ran
    manifests = [word for word in argv if word.endswith("/Cargo.toml")]
    assert len(manifests) == crates.MAX_LOCKS
    assert manifests[0] == str(tmp_path / "work/input/0/Cargo.toml")
    assert options["limits"] == LIMITS and options["timeout"] == crates.TIMEOUT
    err = capsys.readouterr().err
    assert f"fetching for the first {crates.MAX_LOCKS}" in err and "cargo ran past 600s" in err


def test_a_stopped_run_stops_the_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def run(argv: list[str], **_: Any) -> process.Completed:
        raise errors.Expired("the run was stopped")

    monkeypatch.setattr(process, "run", run)
    with pytest.raises(errors.Expired):
        fetched(tmp_path, TOOL)
