"""What a person accepts for a held head. `oakagent entry accept`: the entry points of a head run
in the VM did something out of policy, or a lockfile moved a package to a source the rule does not
accept, the operator read what, and the hold is released, with the acceptance of entry points
recorded beside the proof.
A change of identity a person accepts, for `oakagent identity accept`: the commits of a held
head are recorded as seen and the head is reviewed again at the next tick, its code run this time,
so a lasting change, such as an author moving to another machine, holds no later head."""

import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors
from oakagent.ledger import REVIEWED, Entry, Ledger
from oakagent.review import authorship, entry, guard
from oakagent.runtimes import logs
from oakagent.snapshot import Snapshot

# The shape `identity accept --json` prints; see `cli._show`.
SCHEMA_VERSION = 1
# The most changes of identity shown, and the most characters of each.
SHOWN = 20
LENGTH = 200


def shown(held: guard.Guard) -> list[str]:
    """Returns the changes of identity `held` found, for a person to read. Each names the author
    a stranger wrote in the commit, so control characters become spaces and a long one loses its
    middle, which keeps the commit it names and what changed. Past `SHOWN`, a line counts the
    rest."""
    lines = [" ".join(logs.clean(change).split()) for change in held.identity]
    half = LENGTH // 2
    lines = [x if len(x) <= LENGTH else f"{x[:half]}…{x[-half + 1 :]}" for x in lines]
    more = [f"and {len(lines) - SHOWN} more changes"] if len(lines) > SHOWN else []
    return lines[:SHOWN] + more


def unaccepted(found: Entry, root: Path) -> list[str]:
    """Returns the changes of identity that keep the code of the reviewed head from running, as
    `shown` gives them, or none once they were accepted."""
    held = guard.load(root)
    stops = found.get("status") in REVIEWED and guard.IDENTITY in held.stopping()
    return shown(held) if stops else []


def _expected(key: str, snapshot: Any, head: str | None) -> None:
    """Raises `errors.Error` when `head` is given and the last review of `key` is of another
    head: a push reviewed since the person looked must be looked at again."""
    if head is not None and isinstance(snapshot, dict) and snapshot.get("head") != head:
        now = str(snapshot.get("head"))[:7]
        raise errors.Error(f"{key} was reviewed at {now} since, not at {head[:7]}")


def accept(record: Ledger, key: str, head: str | None = None) -> dict[str, Any]:
    """Records the commits of the last review of pull request `key` as seen, when that review was
    held for a change of identity, and sets the review aside so the next tick reviews the head
    again. Returns the pull request, its head and the changes accepted. Raises `errors.Error`
    when no such hold stands, or when `head` is given and the last review is of another."""
    entry = record.entry(key)
    root = Path(run) if (run := entry.get("run_dir")) else None
    held = guard.load(root) if root else guard.Guard()
    snapshot = entry.get("snapshot")
    _expected(key, snapshot, head)
    if root and held.identity and snapshot:
        commits = disk.read(root / "commits.json", [])
        seen = authorship.seen(entry.get("identities") or {}, commits)
        if record.again(Snapshot(**snapshot), seen):
            return {"pr": key, "head": snapshot["head"], "accepted": shown(held)}
    raise errors.Error(f"{key} has no identity hold to accept")


def accept_entry(record: Ledger, key: str, head: str | None = None) -> dict[str, Any]:
    """Releases what a proof found out of policy in the last review of pull request `key`: an
    effect of its entry points in the VM, whose acceptance is written in the review's
    `entry.json`, or the source of a dependency. The next tick decides the ACK. Returns the pull
    request, its head and the entry points and lockfiles accepted. Raises `errors.Error`
    when no such hold stands, or when `head` is given and the last review is of another."""
    found = record.entry(key)
    root = Path(run) if (run := found.get("run_dir")) else None
    held = guard.load(root) if root else None
    snapshot = found.get("snapshot")
    _expected(key, snapshot, head)
    if not (root and held and snapshot and held.holds()):
        raise errors.Error(f"{key} has no entry point or source hold to accept")
    released: dict[str, str] = {}
    paths: list[str] = []
    if held.moved.get(guard.ENTRY) in guard.PROVEN:
        proof = disk.read(root / entry.RECORD, {})
        disk.write(root / entry.RECORD, proof | {"accepted": {"at": clock.now()}})
        released[guard.ENTRY] = ""
        paths += held.entry_points
    if held.moved.get(guard.SOURCE) in guard.PROVEN:
        released[guard.SOURCE] = ""
        paths += held.sources
    guard.record(root, dataclasses.replace(held, moved={**held.moved, **released}))
    return {"pr": key, "head": snapshot["head"], "accepted": paths}


def entry_summary(found: Mapping[str, Any]) -> str:
    """Returns the acceptance of entry points and sources as text."""
    lines = [f"accepted for {found['pr']} at {str(found['head'])[:7]}:"]
    return "\n".join([*lines, *(f"- {logs.clean(path)}" for path in found["accepted"])])


def summary(found: Mapping[str, Any]) -> str:
    """Returns the acceptance as text: the pull request and head, each change accepted, and that
    the head is reviewed again."""
    lines = [f"accepted for {found['pr']} at {str(found['head'])[:7]}:"]
    changes = [f"- {change}" for change in found["accepted"]]
    return "\n".join([*lines, *changes, "reviewed again at the next tick"])
