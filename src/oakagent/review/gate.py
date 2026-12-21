"""The decision to post a finding, made from its verifier's typed verdict."""

import dataclasses
import enum
import operator
from collections.abc import Mapping, Sequence
from typing import Any, assert_never

from oakagent import findings
from oakagent.basis import errors

RELATIONS = {
    "eq": operator.eq,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}
OVERCLAIM = "comment not supported as written: "
MIN_NOTES = 3
MIN_PEOPLE = 2


class Gate(enum.Enum):
    """The gate a verdict passes. The primary verifier keeps only the findings it confirms; a
    crosscheck drops only the findings it refutes."""

    PRIMARY = "primary"
    CROSSCHECK = "crosscheck"


class Grounds(enum.Enum):
    """The reason a verifier gives for a confirmed defect not being worth a comment."""

    INTENDED = "intended"
    UNREACHED = "unreached"
    PREEXISTING = "preexisting"
    CONVENTION = "convention"
    DEFERRED = "deferred"
    COSMETIC = "cosmetic"


class Cause(enum.Enum):
    """Why a finding was not posted. `decide` returns the first five, and the publication cap and
    the quote check set `OVER_BUDGET` and `UNQUOTED`."""

    REFUTED = "refuted"
    UNVERIFIED = "unverified"
    OVERCLAIMED = "overclaimed"
    NOT_ACTIONABLE = "not_actionable"
    UNMEASURED = "unmeasured"
    OVER_BUDGET = "over_budget"
    UNQUOTED = "unquoted"


@dataclasses.dataclass(frozen=True)
class Actionable:
    """A confirmed defect worth a comment. `consequence` names the harm the diff introduces and who
    reaches it. It is None only in a verdict recorded before the field existed."""

    consequence: str | None


@dataclasses.dataclass(frozen=True)
class NotActionable:
    """A confirmed defect not worth a comment. `grounds` is None only in a verdict recorded before
    the field existed, and `team_notes` names the team notes the verifier relied on."""

    grounds: Grounds | None
    reason: str
    team_notes: tuple[str, ...] = ()


Relevance = Actionable | NotActionable


@dataclasses.dataclass(frozen=True)
class Supported:
    """The finding's wording holds as written."""

    reason: str


@dataclasses.dataclass(frozen=True)
class Overclaimed:
    """The finding's defect is real but its wording claims more. `objection` names the excess, and
    the dropped finding may be reworded."""

    objection: str


Writing = Supported | Overclaimed


@dataclasses.dataclass(frozen=True)
class Confirmed:
    """A verdict that the defect exists, with the evidence artifact and the numeric checks that
    support it."""

    reason: str
    artifact: str
    # None only when a reply never assessed its wording; `parse` never returns it.
    writing: Writing | None
    relevance: Relevance
    checks: Mapping[str, dict[str, Any]]
    refs: tuple[str, ...]
    # Why the title reads unclearly; None when it is clear or was never judged.
    title: str | None = None


def _title(value: Any) -> str | None:
    """Returns the objection to a title the verifier found unclear. The objection is a judgment
    apart from the verdict."""
    if (
        isinstance(value, dict)
        and value.get("clear") is False
        and isinstance(value.get("reason"), str)
        and value["reason"].strip()
    ):
        return value["reason"].strip()
    return None


@dataclasses.dataclass(frozen=True)
class Refuted:
    """A verdict that the defect does not exist. Either gate drops the finding."""

    reason: str
    refs: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class Inconclusive:
    """A verdict the verifier could not reach. The primary gate drops the finding, and a crosscheck
    lets it through."""

    reason: str
    refs: tuple[str, ...]


Verdict = Confirmed | Refuted | Inconclusive


@dataclasses.dataclass(frozen=True)
class Team:
    """The team corpus a verifier may cite, its notes by id, and who opened the pull request;
    an unknown opener could have written any note."""

    corpus: str
    notes: Mapping[str, Mapping[str, Any]]
    author: str | None

    def silences(self, candidate: Mapping[str, Any], named: Sequence[str]) -> bool:
        """Returns whether the `named` notes silence `candidate`: `MIN_NOTES` notes from
        `MIN_PEOPLE` people, none of them the opener, about a failure nobody reproduced."""
        evidence = [candidate.get("evidence"), *candidate.get("support", [])]
        if self.author is None or any(
            isinstance(e, Mapping) and e.get("kind") == "run" for e in evidence
        ):
            return False
        reactors = {
            note: reactor
            for note in named
            if isinstance(entry := self.notes.get(note), Mapping)
            and isinstance(reactor := entry.get("reactor"), str)
            and reactor.strip()
            and reactor != self.author
        }
        return len(reactors) >= MIN_NOTES and len(set(reactors.values())) >= MIN_PEOPLE


@dataclasses.dataclass(frozen=True)
class Post:
    """The decision to post the finding."""

    pass


@dataclasses.dataclass(frozen=True)
class Drop:
    """The decision to drop the finding. `wording` carries what the verifier objected to, in the
    words or a number, when a rewrite could save it."""

    cause: Cause
    reason: str
    wording: str | None = None
    grounds: Grounds | None = None


def _assessed(value: Any, flag: str, error: str) -> tuple[bool, str]:
    if (
        not isinstance(value, dict)
        or type(value.get(flag)) is not bool
        or not isinstance(value.get("reason"), str)
        or not value["reason"].strip()
    ):
        raise errors.ContractError(error)
    return value[flag], value["reason"]


def _relevance(value: Any, *, recorded: bool) -> Relevance:
    reportable, reason = _assessed(
        value,
        "reportable",
        "confirmation requires relevance.reportable (boolean) and a concrete relevance.reason",
    )
    notes = value.get("team_notes", [])
    if not isinstance(notes, list) or not all(isinstance(n, str) and n.strip() for n in notes):
        raise errors.ContractError("relevance.team_notes must name team notes")
    if reportable:
        consequence = value.get("consequence")
        if consequence is None and recorded:
            return Actionable(None)
        if not isinstance(consequence, str) or not consequence.strip():
            raise errors.ContractError(
                "reportable requires relevance.consequence: what this diff introduces "
                "and who reaches it"
            )
        return Actionable(consequence)
    if value.get("grounds") is None and recorded:
        return NotActionable(None, reason, tuple(notes))
    try:
        grounds = Grounds(value.get("grounds"))
    except ValueError as error:
        raise errors.ContractError(
            f"not reportable requires known relevance.grounds, not {value.get('grounds')!r}"
        ) from error
    return NotActionable(grounds, reason, tuple(notes))


def _checks(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, list):
        raise errors.ContractError("invalid numerical checks")
    checks: dict[str, dict[str, Any]] = {}
    for check in value:
        if (
            not isinstance(check, dict)
            or not isinstance(check.get("id"), str)
            or check["id"] in checks
        ):
            raise errors.ContractError("numerical checks require unique claim IDs")
        relation = check.get("relation", "eq")
        if not isinstance(relation, str) or relation not in RELATIONS:
            raise errors.ContractError("invalid numerical relation")
        try:
            findings.numeric_value(check["observed"])
            findings.numeric_value(check["claimed"])
        except KeyError as error:
            raise errors.ContractError("invalid numerical measurement") from error
        checks[check["id"]] = check
    return checks


def parse(value: Mapping[str, Any]) -> Verdict:
    """Returns a fresh verifier's verdict, typed. Its relevance names a consequence or grounds."""
    return _parse(value, recorded=False)


def _parse(value: Mapping[str, Any], *, recorded: bool) -> Verdict:
    reason, refs = value.get("reason"), value.get("reference_refs", [])
    if not isinstance(reason, str) or not reason:
        raise errors.ContractError("invalid verifier verdict")
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        raise errors.ContractError("reference_refs must name references")
    match value.get("verdict"):
        case findings.Verdict.REFUTED.value:
            return Refuted(reason, tuple(refs))
        case findings.Verdict.INCONCLUSIVE.value:
            return Inconclusive(reason, tuple(refs))
        case findings.Verdict.CONFIRMED.value:
            pass
        case _:
            raise errors.ContractError("invalid verifier verdict")
    supported, stated = _assessed(
        value.get("as_written"),
        "supported",
        "confirmation requires as_written.supported and a concrete reason",
    )
    artifact = value.get("artifact")
    if not isinstance(artifact, str):
        raise errors.ContractError("confirmation requires an evidence artifact")
    if value.get("checked_against_code") is not True:
        raise errors.ContractError("confirmation requires a code check")
    return Confirmed(
        reason,
        artifact,
        Supported(stated) if supported else Overclaimed(stated),
        _relevance(value.get("relevance"), recorded=recorded),
        _checks(value.get("numeric_checks", [])),
        tuple(refs),
        _title(value.get("title")),
    )


def _salvaged(value: Mapping[str, Any]) -> Verdict:
    reason = value.get("reason", "unverified claim")
    refs = value.get("reference_refs")
    refs = tuple(refs) if isinstance(refs, list) else ()
    match value.get("verdict"):
        case findings.Verdict.REFUTED.value:
            return Refuted(reason, refs)
        case findings.Verdict.CONFIRMED.value:
            pass
        case _:
            return Inconclusive(reason, refs)
    written = value.get("as_written")
    stated = written.get("reason") if isinstance(written, dict) else None
    writing = None
    if (
        isinstance(written, dict)
        and type(written.get("supported")) is bool
        and isinstance(stated, str)
    ):
        writing = (
            Supported(stated) if written["supported"] and stated.strip() else Overclaimed(stated)
        )
    relevance = value.get("relevance", {})
    if isinstance(relevance, dict) and relevance.get("reportable") is True:
        relevant: Relevance = Actionable(None)
    else:
        why = relevance.get("reason") if isinstance(relevance, dict) else None
        relevant = NotActionable(None, why or "review relevance not established")
    given = value.get("numeric_checks", [])
    checks: dict[str, dict[str, Any]] = (
        {c["id"]: c for c in given if isinstance(c, dict) and isinstance(c.get("id"), str)}
        if isinstance(given, list)
        else {}
    )
    artifact = value.get("artifact", "")
    return Confirmed(reason, artifact, writing, relevant, checks, refs, _title(value.get("title")))


def read(value: Mapping[str, Any]) -> Verdict:
    """Returns a verdict as received. A well-formed verdict is parsed, and one recorded before
    grounds and consequence existed reads as having neither. Any other is taken field by field,
    so a malformed reply is decided as it always was."""
    try:
        return _parse(value, recorded=True)
    except errors.ContractError:
        return _salvaged(value)


def measured(claim: Mapping[str, Any], check: Mapping[str, Any]) -> bool:
    """Returns whether `check` measured `claim`: the same claimed value, and an observed value in
    the claimed relation to it. A malformed check measures nothing."""
    try:
        claimed = findings.numeric_value(claim["claimed"])
        relation = RELATIONS[check.get("relation", "eq")]
        return findings.numeric_value(check.get("claimed")) == claimed and relation(
            findings.numeric_value(check.get("observed")), claimed
        )
    except (errors.ContractError, KeyError):
        return False


def _observed(check: Mapping[str, Any]) -> Any:
    """Returns the value `check` observed, or None when it holds no number."""
    try:
        findings.numeric_value(check.get("observed"))
    except errors.ContractError:
        return None
    return check["observed"]


def _unmeasured(
    candidate: Mapping[str, Any], checks: Mapping[str, dict[str, Any]]
) -> list[Mapping[str, Any]]:
    return [
        claim
        for claim in candidate.get("numeric_claims", [])
        if not measured(claim, checks.get(claim["id"], {}))
    ]


def _miscounted(missed: Sequence[Mapping[str, Any]], checks: Mapping[str, dict[str, Any]]) -> str:
    """Returns the objection to a comment whose claims `missed` did not measure as stated."""
    said = []
    for claim in missed:
        seen = _observed(checks.get(claim["id"], {}))
        found = "not measured" if seen is None else f"measured as {seen}"
        said.append(f"{claim.get('claimed')} was {found}")
    return "the measurement does not support a number: " + "; ".join(said)


def corrected(candidate: Mapping[str, Any], verdict: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Returns the numeric claims a rewording of `candidate` may state after `verdict`: a claim
    its check supports as it was, any other with the observed value, and none for a claim nobody
    measured."""
    found = read(verdict)
    checks = found.checks if isinstance(found, Confirmed) else {}
    claims = []
    for claim in candidate.get("numeric_claims", []):
        check = checks.get(claim["id"], {})
        if measured(claim, check):
            claims.append(claim)
        elif (seen := _observed(check)) is not None:
            claims.append({**claim, "claimed": seen})
    return claims


def decide(
    candidate: Mapping[str, Any],
    verdict: Verdict | None,
    *,
    gate: Gate,
    team: Team | None = None,
    weighed: bool = False,
) -> Post | Drop:
    """Decides whether `candidate` is posted; the first case that holds decides. Citing the team's
    notes or its corpus, a verifier silences a finding only as far as those notes reach. A finding
    whose relevance was already weighed, a rewording of a confirmed defect, is not dropped for its
    relevance again."""
    primary = gate is Gate.PRIMARY
    match verdict:
        case Refuted():
            return Drop(Cause.REFUTED, verdict.reason)
        case None | Inconclusive() if not primary:
            return Post()
        case None:
            return Drop(Cause.UNVERIFIED, "unverified claim")
        case Inconclusive():
            return Drop(Cause.UNVERIFIED, verdict.reason)
        case Confirmed(relevance=NotActionable(grounds=grounds, reason=reason) as relevance) if (
            primary
            and not weighed
            and (
                team is None
                or not (relevance.team_notes or team.corpus in verdict.refs)
                or team.silences(candidate, relevance.team_notes)
            )
        ):
            return Drop(Cause.NOT_ACTIONABLE, reason, grounds=grounds)
        case Confirmed(writing=writing) if primary and (
            missed := _unmeasured(candidate, verdict.checks)
        ):
            # One number that does not close drops this comment, not the whole review, and a
            # rewording with the measured one may save it.
            wording = _miscounted(missed, verdict.checks)
            if isinstance(writing, Overclaimed) and writing.objection.strip():
                wording = f"{writing.objection}; {wording}"
            return Drop(
                Cause.UNMEASURED,
                "measurement does not support numerical claim: " + missed[-1]["id"],
                wording,
            )
        case Confirmed(writing=Overclaimed(objection=objection)):
            return Drop(
                Cause.OVERCLAIMED, OVERCLAIM + objection, objection if objection.strip() else None
            )
        case Confirmed(writing=None):
            return Drop(Cause.OVERCLAIMED, OVERCLAIM + "missing assessment")
        case Confirmed():
            return Post()
        case _:
            assert_never(verdict)
