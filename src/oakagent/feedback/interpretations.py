"""The outcome GitHub's signals show for a comment, as a pure function of those signals."""

from dataclasses import dataclass

from oakagent.feedback.labels import Outcome, Signals

# The rules' version is recorded with each reading, so a later change of rules is told apart.
DEFAULT = "words-first-v2"


@dataclass(frozen=True)
class Reading:
    """The outcome the signals show and the reason. `needs_reading` marks an outcome the signals
    leave open, so a model reads the comment instead of a guess standing."""

    outcome: Outcome
    reason: str
    needs_reading: bool = False


def _quiet(signals: Signals) -> Reading:
    if signals["file_changed_after"]:
        return Reading(
            Outcome.NO_SIGNAL,
            "the file changed after the comment; the commented line is still there",
            True,
        )
    if signals["merged"]:
        return Reading(Outcome.IGNORED, "merged unchanged, with no reply", False)
    return Reading(Outcome.NO_SIGNAL, "unchanged so far, with no reply", False)


def read(signals: Signals) -> Reading:
    """Returns the reading of `signals`. A word of agreement or objection decides before a changed
    line, and an open case is marked `needs_reading` instead of guessed."""
    if signals["final"] and not signals["merged"]:
        return Reading(Outcome.NO_SIGNAL, "closed without merging", False)
    if signals["objected"] and signals["agreed"]:
        return Reading(Outcome.NO_SIGNAL, "both objected to and agreed with", True)
    if signals["objected"]:
        return Reading(Outcome.PUSHBACK, "objected to; unchanged", False)
    if signals["agreed"]:
        return Reading(Outcome.ACK, "agreed with; unchanged", False)
    if signals["replied"]:
        return Reading(Outcome.NO_SIGNAL, "answered in words; unchanged", True)
    # Resolving is how a maintainer settles a thread they have no more to say on; one resolved by
    # anyone else, or by the bot, still waits for a reading.
    if signals.get("resolved_by_heard"):
        return Reading(
            Outcome.RESOLVED, "resolved by its author or a maintainer, without a word", False
        )
    if signals["line_changed"]:
        return Reading(Outcome.NO_SIGNAL, "the commented line is no longer in the file", True)
    if signals["thread_resolved"]:
        return Reading(Outcome.NO_SIGNAL, "thread resolved with no reply", True)
    return _quiet(signals)
