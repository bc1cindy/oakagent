import copy
import dataclasses
import random
from typing import Any

from oakagent.review import gate, verify
from oakagent.review.verify import Gate

SEEDS = range(500)
VERDICTS = ["confirm", "dismiss", "inconclusive", None, "other", 7]
AWAY = {"eq": 1, "lt": 0, "le": 1, "gt": 0, "ge": -1}
TOWARD = {"eq": 0, "lt": -1, "le": 0, "gt": 1, "ge": 0}


def _text(rng: random.Random) -> Any:
    return rng.choice(["because", "needs a test", "", "  ", None, 3, ["x"]])


def _as_written(rng: random.Random) -> Any:
    if rng.random() < 0.15:
        return rng.choice([None, "ok", [], {}])
    written: dict[str, Any] = {"supported": rng.choice([True, False, False, "no", None, 1])}
    if rng.random() < 0.9:
        written["reason"] = _text(rng)
    return written


def _relevance(rng: random.Random) -> Any:
    if rng.random() < 0.15:
        return rng.choice([None, "yes", [], {}])
    relevance: dict[str, Any] = {"reportable": rng.choice([True, True, False, "yes", None])}
    if rng.random() < 0.9:
        relevance["reason"] = _text(rng)
    return relevance


def _check(rng: random.Random, claim: dict[str, Any]) -> dict[str, Any]:
    relation = rng.choice([*gate.RELATIONS, None, None])
    claimed = int(claim["claimed"])
    held = rng.random() < 0.7
    offset = TOWARD[relation or "eq"] if held else AWAY[relation or "eq"]
    check: dict[str, Any] = {
        "id": claim["id"],
        "claimed": rng.choice([claim["claimed"], claimed, claimed + 1]),
        "observed": rng.choice([claimed + offset, str(claimed + offset)]),
    }
    if relation:
        check["relation"] = relation
    return check


def _verdict(rng: random.Random, candidate: dict[str, Any]) -> dict[str, Any]:
    v: dict[str, Any] = {"id": candidate["id"]}
    kind = rng.choice(VERDICTS)
    if kind is not None:
        v["verdict"] = kind
    if rng.random() < 0.6:
        v["reason"] = _text(rng)
    if rng.random() < 0.9:
        v["as_written"] = _as_written(rng)
    if rng.random() < 0.9:
        v["relevance"] = _relevance(rng)
    if rng.random() < 0.3:
        v["reference_refs"] = rng.choice(
            [[{"corpus": "docs", "ref": "a"}], ["docs"], "docs", {"corpus": "docs"}, 5]
        )
    claims = candidate.get("numeric_claims", [])
    checks = [_check(rng, c) for c in claims if rng.random() < 0.85]
    if checks or rng.random() < 0.5:
        v["numeric_checks"] = checks
    return v


def draws(seed: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Seeded candidates and verdicts, well and badly formed."""
    rng = random.Random(seed)
    candidates = []
    for index in range(rng.randint(0, 6)):
        candidate: dict[str, Any] = {"id": f"f{index}", "body": f"body {index}"}
        if rng.random() < 0.5:
            candidate["numeric_claims"] = [
                {"id": f"n{n}", "claimed": str(rng.randint(0, 9))} for n in range(rng.randint(1, 3))
            ]
        candidates.append(candidate)
    verdicts = [_verdict(rng, c) for c in candidates if rng.random() < 0.9]
    verdicts += [{"id": "stray", "verdict": "confirm"}] * rng.randint(0, 1)
    rng.shuffle(verdicts)
    return candidates, verdicts


def _ids(items: list[dict[str, Any]]) -> list[str]:
    return [item["id"] for item in items]


def _worsened(v: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    if isinstance(v.get("as_written"), dict):
        w = copy.deepcopy(v)
        w["as_written"]["supported"] = False
        out.append(w)
    if isinstance(v.get("relevance"), dict):
        w = copy.deepcopy(v)
        w["relevance"]["reportable"] = False
        out.append(w)
    if v.get("verdict") == "confirm":
        out.append({**v, "verdict": "inconclusive"})
    for index, check in enumerate(v.get("numeric_checks", [])):
        w = copy.deepcopy(v)
        w["numeric_checks"][index]["observed"] = (
            int(check["claimed"]) + AWAY[check.get("relation", "eq")]
        )
        out.append(w)
    return out


def test_kept_and_dropped_partition_the_input() -> None:
    for seed in SEEDS:
        candidates, verdicts = draws(seed)
        for g in Gate:
            keep, suppressed = verify.split(candidates, verdicts, gate=g)
            assert sorted(_ids(keep) + _ids(suppressed)) == sorted(_ids(candidates)), seed
            order = {c["id"]: i for i, c in enumerate(candidates)}
            assert _ids(keep) == sorted(_ids(keep), key=order.get), seed  # type: ignore[arg-type]
            assert _ids(suppressed) == sorted(_ids(suppressed), key=order.get), seed  # type: ignore[arg-type]


def test_primary_keeps_a_subset_of_crosscheck() -> None:
    for seed in SEEDS:
        candidates, verdicts = draws(seed)
        primary = verify.split(candidates, verdicts, gate=Gate.PRIMARY)[0]
        crosscheck = verify.split(candidates, verdicts, gate=Gate.CROSSCHECK)[0]
        assert set(_ids(primary)) <= set(_ids(crosscheck)), seed


def test_worsening_a_verdict_never_posts_it() -> None:
    worsened = 0
    for seed in SEEDS:
        candidates, verdicts = draws(seed)
        dropped = set(_ids(verify.split(candidates, verdicts)[1]))
        for index, v in enumerate(verdicts):
            for worse in _worsened(v):
                changed = [*verdicts[:index], worse, *verdicts[index + 1 :]]
                again = set(_ids(verify.split(candidates, changed)[1]))
                assert v["id"] not in dropped or v["id"] in again, (seed, v["id"])
                worsened += 1
    assert worsened


def _only_misstated(candidate: dict[str, Any], v: dict[str, Any]) -> bool:
    written, relevance = v.get("as_written"), v.get("relevance")
    checks = {c["id"]: c for c in v.get("numeric_checks", [])}
    return (
        v.get("verdict") == "confirm"
        and isinstance(relevance, dict)
        and relevance.get("reportable") is True
        and (
            not all(
                gate.measured(c, checks.get(c["id"], {}))
                for c in candidate.get("numeric_claims", [])
            )
            or (
                isinstance(written, dict)
                and written.get("supported") is False
                and isinstance(written.get("reason"), str)
                and bool(written["reason"].strip())
            )
        )
    )


def test_wording_only_when_the_words_or_a_number_are_the_only_fault() -> None:
    seen = set()
    for seed in SEEDS:
        candidates, verdicts = draws(seed)
        by_id = {v["id"]: v for v in verdicts}
        _, suppressed = verify.split(candidates, verdicts)
        for entry in suppressed:
            candidate = next(c for c in candidates if c["id"] == entry["id"])
            expected = _only_misstated(candidate, by_id.get(entry["id"], {}))
            assert ("wording" in entry) is expected, (seed, entry["id"])
            seen.add(expected)
    assert seen == {True, False}


def _cited(rng: random.Random, verdict: gate.Verdict, notes: list[str]) -> gate.Verdict:
    """The verdict citing the team corpus, with some of its notes and some it does not hold."""
    refs = (*verdict.refs, "team")
    if isinstance(verdict, gate.Confirmed) and isinstance(verdict.relevance, gate.NotActionable):
        named = tuple(rng.sample([*notes, "ghost"], rng.randint(0, len(notes) + 1)))
        relevance = dataclasses.replace(verdict.relevance, team_notes=named)
        return dataclasses.replace(verdict, refs=refs, relevance=relevance)
    return dataclasses.replace(verdict, refs=refs)


def test_team_notes_only_demote() -> None:
    """With any team index, a verdict that does not cite the team corpus is decided exactly as
    without one; one that cites it either keeps that decision or, when that decision was a
    not-actionable drop, is decided as if it were actionable. So the team never drops what
    would post, and never decides a verdict that did not cite it."""
    changed = 0
    for seed in SEEDS:
        rng = random.Random(seed)
        candidates, verdicts = draws(seed)
        by_id = {v["id"]: v for v in verdicts}
        notes = [f"n{i}" for i in range(rng.randint(0, 5))]
        index = {n: {"reactor": rng.choice(["a", "b", "c", "opener"])} for n in notes}
        team = gate.Team("team", index, rng.choice(["opener", None]))
        for candidate in candidates:
            if rng.random() < 0.5:
                candidate["evidence"] = {"kind": rng.choice(["run", "grep"])}
            received = by_id.get(candidate["id"])
            verdict = None if received is None else gate.read(received)
            for g in Gate:
                without = gate.decide(candidate, verdict, gate=g)
                assert gate.decide(candidate, verdict, gate=g, team=team) == without, seed
                if verdict is None:
                    continue
                cited = _cited(rng, verdict, notes)
                before = gate.decide(candidate, cited, gate=g)
                after = gate.decide(candidate, cited, gate=g, team=team)
                if after != before:
                    assert isinstance(cited, gate.Confirmed), seed
                    assert before == gate.Drop(
                        gate.Cause.NOT_ACTIONABLE,
                        cited.relevance.reason,  # type: ignore[union-attr]
                        grounds=cited.relevance.grounds,  # type: ignore[union-attr]
                    ), seed
                    actionable = dataclasses.replace(cited, relevance=gate.Actionable(None))
                    assert after == gate.decide(candidate, actionable, gate=g), seed
                    changed += 1
    assert changed
