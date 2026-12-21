import contextlib
import operator
from collections.abc import Sequence
from typing import Any, TypeGuard

import pytest
from test_gate_properties import SEEDS, draws

from oakagent import findings
from oakagent.basis import errors
from oakagent.findings import Verdict
from oakagent.review import gate, verify
from oakagent.review.verify import Gate
from stages import confirm, finding

RELATIONS = {
    "eq": operator.eq,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}


def _reasoned(value: Any, flag: str) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(value, dict)
        and type(value.get(flag)) is bool
        and isinstance(value.get("reason"), str)
        and bool(value["reason"].strip())
    )


def _measured(claim: dict[str, Any], check: dict[str, Any]) -> bool:
    try:
        claimed = findings.numeric_value(claim["claimed"])
        relation = RELATIONS[check.get("relation", "eq")]
        return findings.numeric_value(check.get("claimed")) == claimed and relation(
            findings.numeric_value(check.get("observed")), claimed
        )
    except (errors.ContractError, KeyError):
        return False


def legacy_split(
    candidates: Sequence[dict[str, Any]],
    verdicts: Sequence[dict[str, Any]],
    *,
    gate: Gate = Gate.PRIMARY,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The findings kept and the suppressions for the rest, each with its reason."""
    by_id = {v["id"]: v for v in verdicts}
    keep: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for candidate in candidates:
        verdict = by_id.get(candidate["id"], {})
        kind = verdict.get("verdict")
        reason = verdict.get("reason", "unverified claim")
        dismiss = kind == Verdict.REFUTED.value
        # Set only while the wording is the one thing wrong with a confirmed defect.
        wording = None
        if gate is Gate.PRIMARY and kind != Verdict.CONFIRMED.value:
            dismiss = True
        if kind == Verdict.CONFIRMED.value:
            written = verdict.get("as_written")
            stated = written.get("reason") if isinstance(written, dict) else None
            stated = stated if isinstance(stated, str) else None
            if not (_reasoned(written, "supported") and written["supported"] is True):
                dismiss = True
                reason = "comment not supported as written: " + (
                    stated if stated is not None else "missing assessment"
                )
                if stated and stated.strip():
                    wording = stated
        if gate is Gate.PRIMARY and kind == Verdict.CONFIRMED.value:
            measured = {x.get("id"): x for x in verdict.get("numeric_checks", [])}
            for claim in candidate.get("numeric_claims", []):
                if not _measured(claim, measured.get(claim["id"], {})):
                    # One number that does not close drops this comment, not the whole review.
                    dismiss, wording = True, None
                    reason = "measurement does not support numerical claim: " + claim["id"]
            relevance = verdict.get("relevance", {})
            if not isinstance(relevance, dict) or relevance.get("reportable") is not True:
                dismiss, wording = True, None
                reason = (
                    relevance.get("reason") if isinstance(relevance, dict) else None
                ) or "review relevance not established"
        if not dismiss:
            keep.append(candidate)
            continue
        entry = {"id": candidate["id"], "finding": candidate["body"], "reason": reason}
        if verdict.get("reference_refs"):
            entry["reference_refs"] = verdict["reference_refs"]
        if wording:
            entry["wording"] = wording
        suppressed.append(entry)
    return keep, suppressed


def _grounded(verdicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same verdicts with the fields `split` ignores well formed, so most of them parse."""
    return [
        {
            **v,
            "reason": "checked actual code",
            "artifact": "evidence/proof.txt",
            "checked_against_code": True,
            "reference_refs": ["docs"] if v.get("reference_refs") else [],
        }
        for v in verdicts
    ]


def _assessed(verdicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Grounded, with a concrete reason on every assessment the draw made a dict, and the
    consequence or grounds its relevance needs."""
    out = _grounded(verdicts)
    for v in out:
        for key in ("as_written", "relevance"):
            if isinstance(v.get(key), dict):
                v[key] = {**v[key], "reason": "because"}
        if isinstance(relevance := v.get("relevance"), dict):
            if relevance.get("reportable") is True:
                relevance["consequence"] = "callers receive the wrong value"
            else:
                relevance["grounds"] = "cosmetic"
    return out


def _overclaim_unassessed(v: dict[str, Any]) -> bool:
    """The one legacy defect: a non-boolean `supported` with a stated reason offered wording."""
    written = v.get("as_written")
    return (
        v.get("verdict") == "confirm"
        and isinstance(written, dict)
        and type(written.get("supported")) is not bool
        and isinstance(written.get("reason"), str)
    )


def _without_defect(
    entries: list[dict[str, Any]], verdicts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    by_id = {v["id"]: v for v in verdicts}
    defective = {i for i, v in by_id.items() if _overclaim_unassessed(v)}
    return [
        {k: x for k, x in e.items() if k not in ("reason", "wording")}
        if e["id"] in defective
        else e
        for e in entries
    ]


def _old(v: dict[str, Any]) -> dict[str, Any]:
    relevance = {k: x for k, x in v["relevance"].items() if k not in ("grounds", "consequence")}
    return {**v, "relevance": relevance}


def test_old_verdicts_still_read() -> None:
    c = finding()
    old = _old(confirm(c))
    assert gate.read(old) == gate.Confirmed(
        reason="checked actual code",
        artifact="evidence/proof.txt",
        writing=gate.Supported("all assertions verified"),
        relevance=gate.Actionable(None),
        checks={},
        refs=(),
    )
    dropped = _old(confirm(c, reportable=False))
    assert gate.read(dropped).relevance == gate.NotActionable(None, "grammar only")
    for v in (old, dropped):
        with pytest.raises(errors.ContractError):
            gate.parse(v)


def test_new_fields_parse() -> None:
    v = confirm(finding(), reportable=False)
    assert gate.parse(v).relevance == gate.NotActionable(gate.Grounds.COSMETIC, "grammar only")
    v["relevance"]["grounds"] = "other"
    with pytest.raises(errors.ContractError):
        gate.parse(v)
    assert gate.read(v).relevance == gate.NotActionable(None, "grammar only")
    assert gate.parse(confirm(finding())).relevance == gate.Actionable(
        "callers receive the wrong value"
    )


def test_parse_raises_only_contract_errors() -> None:
    parsed = 0
    for seed in SEEDS:
        _, verdicts = draws(seed)
        for v in [*verdicts, *_grounded(verdicts), *_assessed(verdicts)]:
            with contextlib.suppress(errors.ContractError):
                gate.parse(v)
                parsed += 1
    assert parsed


def test_parse_rejects_a_non_boolean_assessment() -> None:
    v = confirm(finding())
    v["as_written"]["supported"] = 1
    with pytest.raises(errors.ContractError):
        gate.parse(v)


def test_decide_matches_the_old_split() -> None:
    confirmed = 0
    for seed in SEEDS:
        candidates, drawn = draws(seed)
        for verdicts in (drawn, _grounded(drawn), _assessed(drawn)):
            for g in Gate:
                keep, suppressed = verify.split(candidates, verdicts, gate=g)
                old_keep, old_suppressed = legacy_split(candidates, verdicts, gate=g)
                assert keep == old_keep, (seed, g)
                plain = {"cause", "grounds", "code"}
                suppressed = [
                    {
                        k: v
                        for k, v in e.items()
                        if k not in plain | ({"wording"} if e["cause"] == "unmeasured" else set())
                    }
                    for e in suppressed
                ]
                assert _without_defect(suppressed, verdicts) == _without_defect(
                    old_suppressed, verdicts
                ), (seed, g)
            for v in verdicts:
                with contextlib.suppress(errors.ContractError):
                    confirmed += isinstance(gate.parse(v), gate.Confirmed)
    assert confirmed


def test_an_unmeasured_claim_drops_whatever_its_id() -> None:
    c = dict(finding(), numeric_claims=[{"id": "", "claimed": "3"}])
    v = gate.parse(confirm(c))
    assert gate.decide(c, v, gate=Gate.PRIMARY) == gate.Drop(
        gate.Cause.UNMEASURED,
        "measurement does not support numerical claim: ",
        "the measurement does not support a number: 3 was not measured",
    )


def test_an_unmeasured_number_is_objected_to_with_the_one_measured() -> None:
    """The objection joins what is wrong with the words, and a rewording may state each number
    as it was measured, but none nobody measured."""
    claims = [{"id": i, "claimed": "4", "description": "d"} for i in ("wrong", "right", "unseen")]
    c = dict(finding(), numeric_claims=claims)
    verdict = confirm(c, supported=False) | {
        "numeric_checks": [
            {"id": "wrong", "claimed": "4", "observed": "8", "artifact": "a"},
            {"id": "right", "claimed": "4", "observed": "4", "artifact": "a"},
        ]
    }
    drop = gate.decide(c, gate.read(verdict), gate=Gate.PRIMARY)
    assert isinstance(drop, gate.Drop) and drop.cause is gate.Cause.UNMEASURED
    assert drop.wording == (
        "example requires correction; the measurement does not support a number: "
        "4 was measured as 8; 4 was not measured"
    )
    assert gate.corrected(c, verdict) == [claims[0] | {"claimed": "8"}, claims[1]]


def test_an_unmeasured_finding_that_is_not_worth_posting_drops_for_that() -> None:
    c = dict(finding(), numeric_claims=[{"id": "n", "claimed": "3"}])
    drop = gate.decide(c, gate.parse(confirm(c, reportable=False)), gate=Gate.PRIMARY)
    assert isinstance(drop, gate.Drop)
    assert drop.cause is gate.Cause.NOT_ACTIONABLE and drop.wording is None


def test_received_refs_reach_the_suppression() -> None:
    c = finding()
    v = [{"id": c["id"], "verdict": "dismiss", "reason": "r", "reference_refs": "docs"}]
    for g in Gate:
        assert verify.split([c], v, gate=g)[1][0]["reference_refs"] == "docs"


def test_validate_returns_typed_verdicts(tmp_path: Any) -> None:
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence/proof.txt").write_text("observed result")
    c = finding()
    typed = verify.validate({"verdicts": [confirm(c)]}, {c["id"]}, tmp_path)
    assert [type(v) for v in typed] == [gate.Confirmed]


def _team(*reactors: str, author: str | None = "opener") -> gate.Team:
    notes = {f"n{i}": {"reactor": r} for i, r in enumerate(reactors)}
    return gate.Team("team", notes, author)


def _silenced(team: gate.Team, *, kind: str = "grep") -> gate.Post | gate.Drop:
    c = finding()
    c["evidence"] = {**c["evidence"], "kind": kind}
    v = confirm(c, reportable=False)
    v["reference_refs"] = ["team"]
    v["relevance"]["team_notes"] = list(team.notes)
    return gate.decide(c, gate.parse(v), gate=Gate.PRIMARY, team=team)


def test_one_person_cannot_silence_a_finding() -> None:
    assert _silenced(_team(*["a"] * 5)) == gate.Post()


def test_the_authors_own_notes_do_not_count() -> None:
    assert _silenced(_team("a", "a", "opener", author="opener")) == gate.Post()
    assert _silenced(_team("a", "b", "c", author=None)) == gate.Post()


def test_a_reproduced_failure_ignores_team_notes() -> None:
    assert _silenced(_team("a", "a", "b"), kind="run") == gate.Post()


def test_enough_notes_from_enough_people_drop() -> None:
    assert _silenced(_team("a", "a", "b")) == gate.Drop(
        gate.Cause.NOT_ACTIONABLE, "grammar only", grounds=gate.Grounds.COSMETIC
    )


def test_notes_outside_the_index_do_not_count() -> None:
    c = dict(finding(), evidence={**finding()["evidence"], "kind": "grep"})
    v = confirm(c, reportable=False)
    v["reference_refs"] = ["team"]
    v["relevance"]["team_notes"] = ["n0", "n1", "ghost"]
    assert gate.decide(c, gate.parse(v), gate=Gate.PRIMARY, team=_team("a", "b")) == gate.Post()


def test_team_notes_without_the_corpus_cited_still_need_the_threshold() -> None:
    c = dict(finding(), evidence={**finding()["evidence"], "kind": "grep"})
    v = confirm(c, reportable=False)
    v["relevance"]["team_notes"] = ["n0", "n1"]
    assert gate.decide(c, gate.parse(v), gate=Gate.PRIMARY, team=_team("a", "a")) == gate.Post()
    del v["relevance"]["team_notes"]
    assert isinstance(gate.decide(c, gate.parse(v), gate=Gate.PRIMARY, team=_team("a")), gate.Drop)
