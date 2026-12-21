"""The identity of a pull request at one head and base."""

import dataclasses
from typing import Any, TypedDict


class Record(TypedDict):
    """`Snapshot` as the ledger and the run manifests store it."""

    repo: str
    number: int
    head: str
    base: str
    base_ref: str


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """A pull request at one head and base. A new push or a moved base makes a different snapshot,
    so a review done at one never stands for another."""

    repo: str
    number: int
    head: str
    base: str
    base_ref: str

    @property
    def key(self) -> str:
        """Identifies the pull request across its snapshots, as `owner/repo#number`."""
        return f"{self.repo}#{self.number}"

    @classmethod
    def from_pr(cls, pr: dict[str, Any]) -> "Snapshot":
        """Reads the snapshot from a GitHub pull request object. The repository is the base's, so a
        pull request from a fork keys under the repository it targets."""
        base = pr["base"]
        return cls(
            base["repo"]["full_name"],
            int(pr["number"]),
            pr["head"]["sha"],
            base["sha"],
            base["ref"],
        )

    def as_dict(self) -> Record:
        """Returns the snapshot as a `Record`; two records compare equal exactly when the snapshots
        do."""
        return Record(**dataclasses.asdict(self))
