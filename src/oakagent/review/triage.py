"""The deterministic decision whether a change needs a deep review."""

import dataclasses
import enum

from oakagent.basis import disk
from oakagent.basis.repository import trivial_diff
from oakagent.review.pack import Pack
from oakagent.review.run import Run

REASON = "deterministic trivial-change allowlist; uncertainty requires review"


class Depth(enum.Enum):
    """Whether the change gets a deep review."""

    SKIP = "skip"
    DEEP = "deep"


@dataclasses.dataclass(frozen=True)
class Triage:
    """The triage decision and its reason, recorded in the run."""

    depth: Depth
    reason: str


def decide(pack: Pack) -> Triage:
    """Skips the deep review only for a diff `trivial_diff` allows. Any doubt gets a deep review."""
    return Triage(Depth.SKIP if trivial_diff(pack.patch) else Depth.DEEP, REASON)


def record(run: Run, triage: Triage) -> None:
    """Writes the decision to the run's `triage.json`."""
    disk.write(
        run.root / "triage.json", {"deep": triage.depth is Depth.DEEP, "reason": triage.reason}
    )
