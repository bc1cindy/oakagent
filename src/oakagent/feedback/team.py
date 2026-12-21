"""The team's answers to earlier bot comments, written as a corpus the verifier reads."""

import datetime as dt
import functools
import os
import re
import tempfile
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent.basis import clock, disk, errors, identity
from oakagent.basis.store import Store
from oakagent.feedback import acceptance
from oakagent.feedback.labels import Label, Outcome, Standing
from oakagent.ledger import Ledger
from oakagent.review import corpus

INLINE = re.compile(r"^(?P<repo>[^#]+)#(?P<pr>\d+):c\d+$")
ANSWERED = (Outcome.PUSHBACK, Outcome.ACK, Outcome.RESOLVED)
EXCERPT = 280


def _day(value: str) -> dt.datetime:
    return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(), dt.UTC)


def _outcome(entry: Label, annotation: Mapping[str, Any] | None) -> Outcome | None:
    reading = acceptance.interpretation(entry, annotation) or {}
    if reading.get("status") == Standing.CURRENT and reading.get("human_reviewed") is True:
        return reading.get("outcome")
    return entry.get("observed_outcome")


def _author(ledger: Ledger, pr: str) -> str | None:
    """Returns who opened a pull request, as any recorded run of it holds the pull request."""
    run = ledger.entry(pr).get("run_dir")
    for path in sorted(Path(run).parent.glob("*/pr.json")) if run else ():
        if login := identity.author(disk.read(path)):
            return login
    return None


def _note(answer: Mapping[str, Any]) -> str:
    entry = answer["entry"]
    where = entry.get("path") or "the pull request"
    if entry.get("line"):
        where += f":{entry['line']}"
    said = textwrap.shorten(entry["comment"].get("body") or "", EXCERPT, placeholder="...")
    grounds = f", {answer['grounds']}" if answer["grounds"] else ""
    return (
        f"# {answer['repo']}#{answer['pr']} {where}\n\n"
        f"The bot said:\n\n> {said}\n\n"
        f"The team answered ({answer['outcome']}{grounds}):\n\n{answer['body'].strip()}\n"
    )


def answers(store: Store, *, before: str, today: str, days: int) -> dict[str, dict[str, Any]]:
    """Returns every human reply on an inline comment the team decided, before the cut and within
    `days` of today, from someone whose words count toward the comment's outcome other than the
    pull request's author."""
    cut, oldest = _day(before), _day(today) - dt.timedelta(days=days)
    labels = store.document(acceptance.LABELS).read({})
    readings = acceptance.annotations(store)
    author = functools.cache(functools.partial(_author, Ledger(store)))
    found = {}
    for key, entry in sorted(labels.items()):
        match = INLINE.fullmatch(key)
        # The corpus is public: a repository not known to be public stays out.
        if not match or entry.get("deleted") or entry.get("private") is not False:
            continue
        outcome = _outcome(entry, readings.get(key))
        if outcome not in ANSWERED:
            continue
        repo, pr = match["repo"], int(match["pr"])
        bot = (entry.get("comment") or {}).get("user")
        opened = author(key.split(":", 1)[0])
        for r in entry.get("replies", []):
            who, at = r.get("user"), r.get("created_at")
            if not who or who == bot or who.endswith("[bot]") or not at or not opened:
                continue
            # A passer-by's reply is not the team's answer. A reply stored without the mark of
            # who is heard stays out.
            if not r.get("heard"):
                continue
            if who == opened or not oldest <= clock.parse(at) < cut:
                continue
            note = re.sub(r"[^a-z0-9]+", "-", f"{repo}-{pr}-{r['id']}".lower())
            found[note] = {
                "repo": repo,
                "pr": pr,
                "reactor": who,
                "pr_author": opened,
                "at": at,
                "outcome": outcome,
                "grounds": entry.get("observed_grounds"),
                "body": r.get("body") or "",
                "entry": entry,
            }
    return found


def _replaceable(target: Path) -> bool:
    """Returns whether `target` is absent, empty or holds only an earlier export."""
    if not target.exists():
        return True
    if not target.is_dir():
        return False
    held = list(target.iterdir())
    return not held or (
        corpus.notes(target / "index.json") is not None
        and all(
            p.is_file() and not p.is_symlink() and (p.name == "index.json" or p.suffix == ".md")
            for p in held
        )
    )


def export(store: Store, target: Path, *, before: str, today: str, days: int = 90) -> int:
    """Replaces the notes in the corpus's live folder, never its pinned copy, in one rename.
    Returns how many notes it wrote."""
    target = target.expanduser().resolve()
    if target.is_relative_to((store.root / "references").resolve()):
        raise errors.Error("team-export writes the corpus's source folder, not its pinned copy")
    if not _replaceable(target):
        raise errors.Error(f"{target} holds files no team export wrote; name an empty folder")
    found = answers(store, before=before, today=today, days=days)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}-", dir=target.parent))
    old = staging.with_name(staging.name + "-old")
    try:
        index = {}
        for note, answer in found.items():
            (staging / f"{note}.md").write_text(_note(answer))
            index[note] = {k: v for k, v in answer.items() if k not in ("body", "entry")}
        disk.write(staging / "index.json", {"format": corpus.FORMAT, "notes": index})
        staging.chmod(0o755)
        if target.exists():
            os.rename(target, old)
        try:
            os.rename(staging, target)
        except OSError:
            if old.exists():
                os.rename(old, target)
            raise
    finally:
        disk.remove_tree(staging)
        disk.remove_tree(old)
    return len(found)
