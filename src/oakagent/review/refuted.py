"""Claims the verification refuted at an earlier head of a pull request. A new head's samples
often raise them again; while the file they are about is unchanged since, the curator need not
weigh them, nor the verifier refute them twice."""

from pathlib import Path

from oakagent.basis import errors, text
from oakagent.basis.repository import Repository
from oakagent.basis.store import Store
from oakagent.findings import Review
from oakagent.review import recheck
from oakagent.snapshot import Snapshot

DOCUMENT = "refuted"
KEPT = 100


def remember(
    store: Store, snapshot: Snapshot, candidates: Review, final: Review, root: Path
) -> None:
    """Records the candidates the verification refuted, with its reason and the head it judged.
    One dismissed for what someone said, or that the blind judge of the run at `root` did not
    refute as well when it was asked, is weighed again at the next head: that weighing is what may
    hold the ACK."""
    if (doubted := recheck.doubted(root)) is None:
        return
    by_id = {c["id"]: c for c in candidates["post"] if c.get("id")}
    found = [
        {
            "path": c.get("path"),
            "body": c.get("body", ""),
            "reason": s.get("reason", ""),
            "head": snapshot.head,
        }
        for s in final["suppressed"]
        if s.get("cause") == "refuted"
        and s.get("code") not in recheck.SAID
        and s.get("id") not in doubted
        and (c := by_id.get(s.get("id")))
        and c.get("path")
    ]
    if not found:
        return
    with store.document(DOCUMENT).mutate({}) as kept:
        kept[snapshot.key] = (found + kept.get(snapshot.key, []))[:KEPT]


def unchanged(git: Repository, since: str, head: str, path: str) -> bool:
    """Returns whether the file at `path` is the same at `head` as at `since`. A failed `git diff`
    counts as changed."""
    try:
        return since == head or not git.git("diff", "--name-only", since, head, "--", path)
    except errors.Error:
        return False


def screen(store: Store, snapshot: Snapshot, candidates: Review, git: Repository) -> Review:
    """Moves to the suppressed each candidate refuted at an earlier head on a file unchanged
    since, with that reason. Refuted claims on files that changed since are forgotten."""
    entries = store.document(DOCUMENT).read({}).get(snapshot.key, [])
    holding = [e for e in entries if unchanged(git, e["head"], snapshot.head, e["path"])]
    kept, dropped = [], []
    for c in candidates["post"]:
        match = next(
            (
                e
                for e in holding
                if e["path"] == c.get("path") and text.similar(e["body"], c.get("body", ""))
            ),
            None,
        )
        if match is None:
            kept.append(c)
            continue
        dropped.append(
            {
                "id": c.get("id"),
                "finding": c.get("body", ""),
                "cause": "refuted",
                "reason": f"refuted at {match['head'][:12]}, file unchanged: {match['reason']}",
            }
        )
    if len(holding) != len(entries):
        with store.document(DOCUMENT).mutate({}) as kept_doc:
            kept_doc[snapshot.key] = holding
    return {**candidates, "post": kept, "suppressed": [*candidates["suppressed"], *dropped]}
