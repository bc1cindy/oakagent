"""Labels of posted comments from what their merged pull requests did, decided with no person.

A comment is `confirmed` as a real defect only when its pull request's merge reached the default
branch, its line changed, the outcome reader read it as implemented at a quoted line of the final
head, and a second model confirmed that reading from the code alone. It is `rejected` when a
reply by the pull request's author or a trusted person, quoted word for word, turned it down and
the line stayed. Anything else is `undecided`, with the reason, and labels nothing: a missing or
contested signal abstains rather than guess. Rejected measures acceptance, not falsehood."""

from collections.abc import Callable, Mapping
from typing import Any

from oakagent.basis import github

CLASSES = ("confirmed", "rejected", "undecided")


class Landing:
    """Tells whether a merged pull request's merge commit is on its repository's default branch,
    asking GitHub once per repository and once per pull request. A pull request merged into
    another branch lands once that branch's history reaches the default branch."""

    def __init__(self, client: github.Client) -> None:
        self.client = client
        self.defaults: dict[str, str] = {}
        self.known: dict[tuple[str, int], bool] = {}

    def __call__(self, repo: str, number: int) -> bool:
        if (repo, number) not in self.known:
            self.known[repo, number] = self._landed(repo, number)
        return self.known[repo, number]

    def _landed(self, repo: str, number: int) -> bool:
        if repo not in self.defaults:
            self.defaults[repo] = self.client.get(f"/repos/{repo}")["default_branch"]
        default = self.defaults[repo]
        pull = self.client.get(f"/repos/{repo}/pulls/{number}")
        sha = pull.get("merge_commit_sha")
        if not pull.get("merged") or not sha:
            return False
        if pull["base"]["ref"] == default:
            return True
        compared = self.client.get(f"/repos/{repo}/compare/{default}...{sha}")
        return compared.get("status") in ("behind", "identical")


def classify(entry: Mapping[str, Any], *, landed: bool | None) -> dict[str, Any] | None:
    """Returns the label of one comment, or None when its pull request is not closed and merged.
    `landed` tells whether the merge reached the default branch."""
    settled = entry.get("settled") or {}
    if not (settled.get("final") and settled.get("merged")):
        return None
    head = settled.get("head")
    reader = settled.get("reader") or {}
    changed = (settled.get("signals") or {}).get("line_changed")

    def undecided(reason: str) -> dict[str, Any]:
        return {"class": "undecided", "reason": reason, "head": head}

    if not landed:
        return undecided("the merge is not on the default branch")
    verdict = reader.get("verdict")
    if verdict == "implemented":
        crossed = reader.get("crossed") or {}
        if crossed.get("verdict") != "confirm":
            return undecided("one model's reading, never cross-checked")
        if not changed:
            return undecided("the commented line did not change")
        return {
            "class": "confirmed",
            "reason": f"implemented at the final head, confirmed by {crossed.get('by')}",
            "head": head,
            "evidence": reader["evidence"],
            "quote": reader["quote"],
        }
    if verdict == "unclear" and (reader.get("crossed") or {}).get("verdict"):
        return undecided("the two models disagree")
    if verdict == "rejected":
        if changed:
            return undecided("rejected in words, but the commented line changed")
        return {
            "class": "rejected",
            "reason": f"a reply by {reader.get('by')} rejects it and the line did not change",
            "head": head,
            "quote": reader["quote"],
        }
    return undecided(f"no reading: {settled.get('how')}")


def report(
    labels: Mapping[str, Mapping[str, Any]], landed: Callable[[str, int], bool]
) -> dict[str, Any]:
    """Returns the label of every comment on a closed, merged pull request, by its key, with how
    many fell in each class. Records that are not comments are left out."""
    found: dict[str, dict[str, Any]] = {}
    for key, entry in sorted(labels.items()):
        settled = entry.get("settled")
        if not isinstance(settled, Mapping) or "comment_id" not in entry:
            continue
        if not (settled.get("final") and settled.get("merged")):
            continue
        repo, rest = key.split("#", 1)
        label = classify(entry, landed=landed(repo, int(rest.split(":", 1)[0])))
        if label is not None:
            found[key] = label
    counts = {c: sum(1 for v in found.values() if v["class"] == c) for c in CLASSES}
    return {"counts": counts, "labels": found}
