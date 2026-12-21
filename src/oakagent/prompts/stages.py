"""Every stage oakagent runs, declared once with what the rest of the code asks of it.

A stage is a contract under `contracts/`, a kickoff message of the same name under `messages/`, or
both.
A stage that declares nothing is outside the review's recipe, reads no corpus and runs under the
full timeout, so a new one changes no review until it says so.
"""

import dataclasses
import enum
from collections.abc import Callable

from oakagent.basis.prompts import MESSAGES


class Recipe(enum.Enum):
    """Which reviews a change to the stage's prompt or model makes due again."""

    NONE = "none"
    # The samples cached for a commit, and so every review made from them.
    GENERATION = "generation"
    # Every published review, without regenerating samples.
    REVIEW = "review"


@dataclasses.dataclass(frozen=True, slots=True)
class Stage:
    """One stage.

    `decides`: it weighs candidates, which takes minutes, so it runs under the shorter decision
    timeout and a session that takes much longer is lost.
    `verifies`: it runs on `models.verify` unless `models.stages` names it.
    `reads`: a corpus may name it.
    `guarded`: its output is checked against private corpora, through `reference_refs` and the
    leak guard, so it may receive one, and receives every public corpus without being named.
    `private_by_default`: it receives a private corpus without being named. The verifier's
    contract needs public specifications on the web, which an isolated session cannot reach, so
    it is left out.
    """

    name: str
    recipe: Recipe = Recipe.NONE
    decides: bool = False
    verifies: bool = False
    reads: bool = False
    guarded: bool = False
    private_by_default: bool = False

    def __post_init__(self) -> None:
        if self.private_by_default and not self.guarded:
            raise ValueError(f"{self.name}: only a guarded stage receives a private corpus")
        if self.guarded and not self.reads:
            raise ValueError(f"{self.name}: a guarded stage reads corpora")

    def prompts(self) -> tuple[str, str]:
        """Returns the names its contract and its message go by in `Prompts.names`."""
        return self.name, MESSAGES + self.name


_declared: dict[str, Stage] = {}


def declare(*stages: Stage) -> None:
    """Adds `stages`, in order. A name declared twice is refused."""
    for stage in stages:
        if stage.name in _declared:
            raise ValueError(f"stage declared twice: {stage.name}")
        _declared[stage.name] = stage


def declared() -> tuple[Stage, ...]:
    """Returns every stage, in the order declared."""
    return tuple(_declared.values())


def named(wanted: Callable[[Stage], bool]) -> tuple[str, ...]:
    """Returns the names of the stages `wanted` holds for, in the order declared."""
    return tuple(stage.name for stage in _declared.values() if wanted(stage))


def of(prompt: str) -> Stage | None:
    """Returns the stage a contract or a message belongs to, or None for one of no stage."""
    return _declared.get(prompt.removeprefix(MESSAGES))


_REVIEW = Recipe.REVIEW

# The review. The order of the guarded stages is the order a corpus lists them in.
declare(
    Stage("review-commit", Recipe.GENERATION, reads=True),
    Stage("review-fuzzy", Recipe.GENERATION, verifies=True, reads=True),
    Stage(
        "review-curate", _REVIEW, decides=True, reads=True, guarded=True, private_by_default=True
    ),
    Stage(
        "review-challenge", _REVIEW, decides=True, reads=True, guarded=True, private_by_default=True
    ),
    Stage("review-verify", _REVIEW, decides=True, verifies=True, reads=True, guarded=True),
    Stage("review-rewrite", _REVIEW, decides=True),
    Stage("review-crosscheck", _REVIEW, decides=True),
    Stage("review-recheck", _REVIEW, decides=True),
    Stage("review-defer", _REVIEW, decides=True),
    Stage("review-entry", _REVIEW),
    Stage("reconcile", _REVIEW),
)
# The checks of a pull request's own words.
declare(
    Stage("comment-description", decides=True),
    Stage("comment-description-verify", decides=True),
    Stage("comment-description-crosscheck"),
    Stage("comment-decisions", decides=True),
    Stage("comment-decisions-verify", decides=True),
    Stage("comment-decisions-crosscheck"),
    Stage("comment-commits", decides=True),
    Stage("comment-commits-verify", decides=True),
    Stage("comment-commits-crosscheck"),
    Stage("comment-typos"),
    Stage("comment-docs"),
)
# Conversations, on pull requests and in issues and discussions.
declare(
    Stage("comment-converse", decides=True),
    Stage("comment-converse-verify", decides=True),
    Stage("comment-converse-blind", decides=True),
    Stage("comment-converse-crosscheck"),
    Stage("comment-replies"),
    Stage("comment-said"),
    Stage("comment-chat", decides=True),
    Stage("comment-chat-verify", decides=True),
)
# What becomes of a review's findings.
declare(
    Stage("followup-threads", reads=True),
    Stage("followup-recheck"),
    Stage("followup-outcome"),
    Stage("followup-outcome-crosscheck"),
    Stage("followup-landed-crosscheck"),
)
# Fixes.
declare(
    Stage("fix-detect"),
    Stage("fix-request"),
    Stage("fix-request-check"),
    Stage("fix-generate"),
    Stage("fix-judge"),
    Stage("fix-adversary"),
    Stage("fix-describe"),
)
