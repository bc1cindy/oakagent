"""A run directory: where one review of one snapshot keeps everything it reads and writes."""

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, store
from oakagent.config import Mode
from oakagent.review.context import Context
from oakagent.snapshot import Snapshot

# The kinds in `failure.json` of a run that ended through no fault of its pull request: cut by the
# tick, a lock held, GitHub's rate limit or a model endpoint down. The pull request is tried again.
DEFERRED = ("cut", "busy", "moved", "rate-limit", "outage")


@dataclasses.dataclass(frozen=True)
class Run:
    """A review in progress: its folder, the snapshot it reviews and the recipe it runs under."""

    root: Path
    snapshot: Snapshot
    recipe: str


def folder(repo: str, number: int) -> str:
    """Returns the folder under `runs/` that holds a pull request's runs."""
    return f"{repo.replace('/', '-')}-pr{number}"


def start(ctx: Context, snapshot: Snapshot, recipe: str) -> Run:
    """Creates the run's directory. Its name is a UUIDv7, so runs sort by when they began and never
    share a name."""
    root = ctx.home / "runs" / folder(snapshot.repo, snapshot.number) / store.uuid7()
    root.mkdir(parents=True)
    disk.write(
        root / "reference-manifest.json", ctx.references.manifest() if ctx.references else {}
    )
    manifest: dict[str, Any] = {
        "snapshot": snapshot.as_dict(),
        "recipe": recipe,
        "created_at": clock.now(),
        "run_id": root.name,
        "dry_run": ctx.mode is Mode.DRY,
    }
    disk.write(root / "manifest.json", manifest)
    return Run(root, snapshot, recipe)


def settled(root: Path, attempt: Mapping[str, Any]) -> bool:
    """Returns whether GitHub answered the post this run tried. The post is settled when it never
    landed or when its marker was recorded."""
    marker = attempt.get("marker")
    recorded = disk.read(root / "provenance.json", {}).get("marker")
    return bool(attempt.get("unposted")) or (marker is not None and marker == recorded)


def deferred(root: Path) -> bool:
    """Returns whether the run in `root` ended through no fault of its pull request."""
    return disk.read(root / "failure.json", {}).get("kind") in DEFERRED
