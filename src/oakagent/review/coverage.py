"""Cutting a pull request's net diff into the files its newest commits do not account for."""

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from oakagent import config, ledger
from oakagent.basis import diff, disk, text
from oakagent.config import Mode
from oakagent.review import generate
from oakagent.review.context import Context
from oakagent.review.pack import Pack
from oakagent.review.run import Run
from oakagent.snapshot import Snapshot

CUT = (
    "Reviewed the {sampled} newest of {commits} commits; "
    "the rest of the pull request will be reviewed in the next cycles."
)
OLDER = "Reviewed the {sampled} newest of {commits} commits; the older ones were not reviewed."
FULL = (
    "Reviewed the pull request in full: "
    "the {sampled} newest of {commits} commits, then the rest of its changes."
)

# An earlier version marked done by the head run files that older commits changed too.
VERSION = 3


def sentence(note: Mapping[str, Any], *, full: bool) -> str:
    """Returns the note a cut review posts: read in full, more to come in later cycles, or older
    commits left unread."""
    said = FULL if full else CUT if note.get("later", True) else OLDER
    return said.format(sampled=note["sampled"], commits=note["commits"])


def sections(patch: str) -> dict[str, str]:
    """Splits a diff into each file's section, keyed by path."""
    return {file.path: file.text for file in diff.files(patch) if file.path}


def unreviewed(net: str, older: Collection[str], newest: Collection[str]) -> dict[str, str]:
    """Returns the sections of the net diff still owed a review: each file that an `older` commit
    changed, or that the `newest` did not, under any of its names. Only a file the newest commits
    alone changed holds nothing but reviewed lines."""
    return {
        file.path: file.text
        for file in diff.files(net)
        if file.path and not (file.names.isdisjoint(older) and file.names <= set(newest))
    }


def progress(record: Mapping[str, Any]) -> dict[str, Any]:
    """Returns the files a record holds done. A record of an earlier version keeps only its chunk
    runs' files."""
    held = record.get("files", record.get("earlier", {}))
    if record.get("version") == VERSION:
        return held
    chunks = record.get("runs", [])[1:]
    return {path: file for path, file in held.items() if file.get("run") in chunks}


def files(
    net: str, cut: Mapping[str, str], earlier: Mapping[str, Any], head: str
) -> dict[str, dict[str, Any]]:
    """Returns the state of each file of the net diff, a done file with the run that covered it.
    A file only the newest commits changed is done by the head run. Any other file keeps its
    earlier run while its section is unchanged."""
    state = {}
    for path, section in sections(net).items():
        digest = text.digest(section)
        held = earlier.get(path, {})
        if path not in cut:
            state[path] = {"digest": digest, "done": True, "run": head}
        elif held.get("done") and held.get("digest") == digest:
            state[path] = dict(held)
        else:
            state[path] = {"digest": digest, "done": False}
    return state


def chunk(files: Mapping[str, Mapping[str, Any]], size: int) -> list[str]:
    """Returns up to `size` files still owed a review, in path order."""
    return sorted(path for path, file in files.items() if not file["done"])[:size]


def complete(state: Mapping[str, Any]) -> bool:
    """Returns whether a coverage record of the current `VERSION` holds every file of the net diff
    done. A record of an older version is never complete."""
    files = state.get("files")
    return (
        files is not None
        and state.get("version") == VERSION
        and all(file["done"] for file in files.values())
    )


def runs(entry: Mapping[str, Any], head: str, root: Path) -> list[str]:
    """Returns the runs reviewed at this head, head run first, ending with this chunk run. A head
    run settled since the last chunk joins them."""
    record = entry.get("coverage") or {}
    earlier = record.get("runs", []) if record.get("head") == head else []
    latest = [] if entry["run_dir"] in earlier else [entry["run_dir"]]
    return [*earlier, *latest, str(root)]


def owed(ctx: Context, snapshot: Snapshot) -> bool:
    """Returns whether the reviewed head of a cut pull request still has files, or its note, to
    finish."""
    return owing(ctx.config.review, ctx.ledger.entry(snapshot.key), snapshot.head, ctx.mode)


def owing(review: config.Review, entry: ledger.Entry, head: str, mode: Mode) -> bool:
    """Returns `owed` for a ledger entry, read without a context."""
    if not review.coverage:
        return False
    record = entry.get("coverage") or {}
    if record.get("head") == head:
        # A dry run never edits the note.
        note = None if mode is Mode.DRY else record.get("note")
        return not complete(record) or bool(note and not note["full"])
    run = ledger.reviewed_run(entry, head, ("commits.json",))
    return run is not None and len(disk.read(run / "commits.json")) > review.max_commits_per_pr


def note(ctx: Context, run: Run) -> dict[str, Any] | None:
    """Returns the note the first post on a cut head makes about how much of the pull request it
    read. Without `review.coverage` the rest is never read, and the note says so."""
    review = ctx.config.review
    commits = len(disk.read(run.root / "commits.json", []))
    sampled = review.max_commits_per_pr
    record = ctx.ledger.entry(run.snapshot.key).get("coverage") or {}
    if record.get("head") != run.snapshot.head:
        record = {}
    if commits <= sampled or "note" in record:
        return None
    if not review.coverage:
        return {"commits": commits, "sampled": sampled, "full": False, "later": False}
    return {"commits": commits, "sampled": sampled, "full": complete(record)}


def plan(
    record: Mapping[str, Any],
    runs: Sequence[str],
    pack: Pack,
    snapshot: Snapshot,
    settings: config.Config,
) -> tuple[dict[str, Any], list[generate.Change]]:
    """Returns the record's fields and a change for each of the next chunks. The record holds the
    head's files, with those chunks already marked done by the last of `runs`. A file keeps its
    earlier progress while its section of the net diff is unchanged."""
    review = settings.review
    parent = pack.git.merge_base(snapshot.base, snapshot.head)
    # What the head run sampled, which another listing of the commits may order differently.
    listed = disk.read(Path(runs[0]) / "commits.json", [])
    sampled = {commit["sha"] for commit in listed[-review.max_commits_per_pr :]}
    commits = pack.git.commits(snapshot.base, snapshot.head, merges=True)
    older = {path for commit in commits if commit.sha not in sampled for path in commit.files}
    newest = {
        path for sha in sampled for path in pack.git.changed(pack.git.before(sha, pack.tip), sha)
    }
    cut = unreviewed(pack.patch, older, newest)
    state = files(pack.patch, cut, progress(record), runs[0])
    changes = []
    for _ in range(review.coverage_chunks):
        taken = chunk(state, review.coverage_chunk_files)
        if not taken:
            break
        for path in taken:
            state[path] = {**state[path], "done": True, "run": runs[-1]}
        patch = "".join(cut[path] for path in taken)
        changes.append(
            generate.Change(snapshot.head, parent, patch, tuple(taken), text.digest(patch))
        )
    return {"files": state, "version": VERSION}, changes
