import copy
import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from oakagent import config, findings, prompts
from oakagent.basis import errors, schema
from oakagent.basis.errors import ContractError
from oakagent.basis.text import digest
from oakagent.review import pipeline
from oakagent.snapshot import Snapshot

SNAP = Snapshot("acme/widget", 1, "head", "base", "main")
MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}


def finding(claim: str = "bad result", **extra: Any) -> dict[str, Any]:
    return dict(
        id=digest(claim),
        path="a.rs",
        line=1,
        side="RIGHT",
        quote="new",
        body=claim,
        category="correctness",
        numeric_claims=[],
        evidence={"kind": "run", "claim": claim, "artifact": "evidence/proof.txt"},
        **extra,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "evidence").mkdir()
    (tmp_path / "evidence/proof.txt").write_text("observed result")
    return tmp_path


def check(root: Path, body: str, claims: Any = ()) -> dict[str, Any]:
    item = finding(body)
    item["numeric_claims"] = list(claims)
    return findings.validate({"post": [item], "suppressed": []}, root)


def test_reference_numbers_do_not_require_measurements(root: Path) -> None:
    check(
        root,
        "PEP-484, RFC9180, ISO 8601, sha256 and renderer 0.13.4 are cited on line 37; "
        "see sections 2.1\u20132.3.",
    )
    check(root, "At lines 37-39, the buffer needs 32 bytes.", [{"id": "length", "claimed": 32}])
    with pytest.raises(ContractError):
        check(root, "RFC-9180 requires 32 bytes, not merely a reference to line 37.")


def test_hexadecimal_quantities_are_measured(root: Path) -> None:
    with pytest.raises(ContractError):
        check(root, "The tag is `0xFC`.")
    check(root, "The tag is `0xFC`.", [{"id": "tag", "claimed": 252}])
    check(root, "The tag is 252.", [{"id": "tag", "claimed": "0xFC"}])


@pytest.mark.parametrize(
    "value",
    [
        "PEP-484",
        "RFC 9180",
        "sha256",
        "0.13.4",
        "32 bytes",
        True,
        None,
        {},
        "NaN",
        "Infinity",
        float("inf"),
    ],
)
def test_reference_names_and_nonfinite_values_cannot_be_measurements(value: Any) -> None:
    with pytest.raises(ContractError):
        findings.numeric_value(value)


@pytest.mark.parametrize(
    "body",
    [
        "Needs `32` bytes.",
        "Allocates 1e3 bytes.",
        "Drops 50% of requests.",
        "Returns -2.5 on failure.",
    ],
)
def test_real_quantities_need_claims_inside_code_spans(root: Path, body: str) -> None:
    with pytest.raises(ContractError):
        check(root, body)


def test_a_declared_exponent_quantity_passes(root: Path) -> None:
    check(root, "Allocates 1e3 bytes.", [{"id": "length", "claimed": 1000}])


def test_duplicate_numeric_ids_are_invalid(root: Path) -> None:
    with pytest.raises(ContractError):
        check(root, "Needs 32 bytes.", [{"id": "n", "claimed": 32}, {"id": "n", "claimed": 64}])


def test_body_states_values_not_claim_ids(root: Path) -> None:
    claims = [{"id": "python-min-ok", "claimed": "3.11"}]
    with pytest.raises(ContractError, match="'python-min-ok'"):
        check(root, "`fromisoformat` accepts `Z` only from `python-min-ok`.", claims)
    check(root, "`fromisoformat` accepts `Z` only from Python 3.11.", claims)


def test_separators_and_suffixes_are_measured_quantities() -> None:
    numbers = findings.body_numbers("The limit is `100_000` ms, not `50_000u64`.")
    assert [findings.numeric_value(x) for x in numbers] == [Decimal(100000), Decimal(50000)]
    assert findings.numeric_value("0x1F_FF") == Decimal(8191)
    assert findings.numeric_value("0x1f32") == Decimal(7986)
    assert findings.numeric_value("0x1Fu8") == Decimal(31)
    assert findings.body_numbers("see line 37 of utf8 in v1.2.3") == []


def test_every_undeclared_quantity_of_every_finding_is_named_in_one_error(root: Path) -> None:
    first, second = (
        finding("Fails above 83 entries and at 1 byte."),
        finding("Overflows past 4096 items."),
    )
    first["id"], second["id"] = "a", "b"
    second["line"] = first["line"] + 5
    with pytest.raises(ContractError) as caught:
        findings.validate({"post": [first, second], "suppressed": []}, root)
    for part in ("'83'", "'1'", "'4096'", "'a'", "'b'"):
        assert part in str(caught.value)


def test_standard_identifiers_are_not_measurements(root: Path) -> None:
    item = finding("PEP 484 conflicts with RFC 9180; checked with renderer 0.13.4.")
    result = {"commit_sha": "sha", "post": [item], "suppressed": []}
    findings.validate(result, root, commit="sha")
    item["body"] = "PEP-484 and RFC9180 require 32 bytes here."
    with pytest.raises(ContractError):
        findings.validate(result, root, commit="sha")
    item["numeric_claims"] = [{"id": "length", "claimed": 32, "description": "encoded length"}]
    findings.validate(result, root, commit="sha")


def test_commit_and_pull_request_references_are_not_quantities_but_numbers_are() -> None:
    assert findings.body_numbers("carries `90935ed` from #47 (`contributing-docs`); see #75.") == []
    assert findings.body_numbers("the timeout is `3600000` ms") == ["3600000"]
    assert findings.body_numbers("it retries #3 times") == ["3"]


def test_hex_colors_are_not_quantities() -> None:
    text = "the dots use `color='#888888'`, the bars #123e45 and #0072B2ff."
    assert findings.body_numbers(text) == []
    assert findings.body_numbers("the grey #888888 marks 20 quantiles") == ["20"]
    assert findings.body_numbers("it retries #888 times") == ["888"]


def test_number_omitted_from_metadata_cannot_pass(root: Path) -> None:
    item = finding("The transaction weighs 420 units.")
    result = {"commit_sha": "sha", "post": [item], "suppressed": []}
    with pytest.raises(ContractError):
        findings.validate(result, root, commit="sha")
    item["numeric_claims"] = [{"id": "weight", "claimed": 420, "description": "transaction weight"}]
    findings.validate(result, root, commit="sha")


def test_modified_captured_artifact_is_rejected(root: Path) -> None:
    item = finding()
    item["evidence"]["sha256"] = hashlib.sha256(b"different").hexdigest()
    with pytest.raises(ContractError, match="evidence changed after capture"):
        findings.validate(
            {"commit_sha": "sha", "post": [item], "suppressed": []}, root, commit="sha"
        )


def test_commit_and_evidence_path_are_checked(root: Path) -> None:
    result = {"commit_sha": "abc", "post": [finding()], "suppressed": []}
    findings.validate(result, root, commit="abc")
    with pytest.raises(ContractError, match="candidate commit mismatch"):
        findings.validate(result, root, commit="other")
    result["post"][0]["evidence"]["artifact"] = "../outside"
    with pytest.raises(ContractError, match="missing or external evidence artifact"):
        findings.validate(result, root, commit="abc")


@pytest.mark.parametrize("quote", [None, " ", "x" * (findings.MAX_QUOTE + 1), 7])
def test_a_sampled_inline_finding_quotes_its_line(root: Path, quote: Any) -> None:
    item = finding()
    if quote is None:
        del item["quote"]
    else:
        item["quote"] = quote
    with pytest.raises(ContractError, match="quotes"):
        sampled = {"commit_sha": "abc", "post": [item], "suppressed": []}
        findings.validate(sampled, root, commit="abc")
    if quote is None:
        findings.validate({"post": [item], "suppressed": []}, root)


def test_pr_scope_needs_no_inline_anchor_and_checks_the_snapshot(root: Path) -> None:
    item = finding(scope="pr")
    for key in ("path", "line", "side"):
        item.pop(key)
    result = {
        "pr": {"repo": "acme/widget", "number": 1, "head_sha": "head"},
        "post": [item],
        "suppressed": [],
    }
    findings.validate(result, root, snapshot=SNAP)
    with pytest.raises(ContractError, match="commit samples must use inline anchors"):
        findings.validate(dict(result, commit_sha="head"), root, commit="head")
    with pytest.raises(ContractError, match="review snapshot mismatch"):
        findings.validate(result, root, snapshot=Snapshot("acme/docs", 1, "head", "base", "main"))


@pytest.mark.parametrize("title", ["", "two\nlines", "x" * 73])
def test_a_title_stays_one_short_line(root: Path, title: str) -> None:
    result = {"commit_sha": "c", "post": [finding("a defect", title=title)], "suppressed": []}
    with pytest.raises(ContractError, match="title"):
        findings.validate(result, root, commit="c")


def test_unknown_finding_ids_are_refused(root: Path) -> None:
    result = {"post": [finding()], "suppressed": []}
    with pytest.raises(ContractError, match="unknown finding"):
        findings.validate(result, root, allowed={"other"})
    findings.validate(result, root, allowed={result["post"][0]["id"]})


def test_shape_errors_keep_their_messages(root: Path) -> None:
    with pytest.raises(ContractError, match="review requires post and suppressed arrays"):
        findings.validate({"post": []}, root)
    many = [finding(f"bad result {chr(97 + i)}") for i in range(findings.MAX_FINDINGS + 1)]
    with pytest.raises(ContractError, match="more than 10 findings"):
        findings.validate({"post": many, "suppressed": []}, root)
    sample = {"post": many[: findings.SAMPLE_FINDINGS + 1], "suppressed": []}
    with pytest.raises(ContractError, match="more than 5 findings"):
        findings.validate(sample, root, most=findings.SAMPLE_FINDINGS)
    bad = finding()
    bad["category"] = "style"
    with pytest.raises(ContractError, match="missing or invalid category"):
        findings.validate({"post": [bad], "suppressed": []}, root)
    bad = finding()
    bad["path"] = "/etc/passwd"
    with pytest.raises(ContractError, match="invalid anchor path"):
        findings.validate({"post": [bad], "suppressed": []}, root)


def test_claims_not_anchors_are_merged() -> None:
    a, b = finding(), finding("different defect")
    merged = findings.merge(
        [{"post": [a, b], "suppressed": []}, {"post": [copy.deepcopy(a)], "suppressed": []}]
    )
    assert len(merged["post"]) == 2
    assert merged["post"][0]["samples"] == [1, 2]
    assert merged["samples_run"] == 2


def test_a_rephrased_claim_at_one_anchor_is_one_finding_from_both_samples() -> None:
    a = finding("`Store::save` drops the lock before `flush` returns, so a writer can interleave")
    b = finding(
        "`Store::save` releases its lock before `flush` returns "
        "and a concurrent writer can interleave"
    )
    other = finding("`parse_header` accepts an empty `version` field")
    b["line"] = other["line"] = 2
    merged = findings.merge(
        [{"post": [a], "suppressed": []}, {"post": [b, other], "suppressed": []}]
    )
    assert [m["samples"] for m in merged["post"]] == [[1, 2], [2]]
    assert len({m["id"] for m in merged["post"]}) == 2


def test_one_claim_in_two_commits_keeps_two_ids() -> None:
    ids = {
        findings.merge([{"post": [x], "suppressed": []}])["post"][0]["id"]
        for x in (finding(source_commit="c1"), finding(source_commit="c2"))
    }
    assert len(ids) == 2


def test_verdicts_cover_every_candidate_once() -> None:
    good = {"verdicts": [{"id": "a", "verdict": "confirm", "reason": "seen"}]}
    assert findings.verdicts(good, {"a"}) == good["verdicts"]
    assert [kind.value for kind in findings.Verdict] == ["confirm", "dismiss", "inconclusive"]
    cases = [
        ({}, "verifier requires verdicts array"),
        ({"verdicts": [{"id": 1}]}, "verdict requires an immutable string ID"),
        ({"verdicts": [{"id": "b", "verdict": "confirm", "reason": "x"}]}, "unknown or repeated"),
        (
            {"verdicts": [{"id": "a", "verdict": "refuted", "reason": "x"}]},
            "invalid verifier verdict",
        ),
        (
            {"verdicts": [{"id": "a", "verdict": "confirm", "reason": ""}]},
            "invalid verifier verdict",
        ),
        ({"verdicts": []}, "verifier omitted candidates"),
    ]
    for value, message in cases:
        with pytest.raises(ContractError, match=message):
            findings.verdicts(value, {"a"})
    for odd in (["confirm"], {"a": 1}):
        with pytest.raises(ContractError, match="invalid verifier verdict"):
            findings.verdicts({"verdicts": [{"id": "a", "verdict": odd, "reason": "x"}]}, {"a"})
    twice = {"verdicts": [good["verdicts"][0], good["verdicts"][0]]}
    with pytest.raises(ContractError, match="unknown or repeated"):
        findings.verdicts(twice, {"a"})


def test_merge_names_the_missing_field_of_a_finding_without_an_anchor() -> None:
    item = finding(scope="pr")
    item.pop("path")
    with pytest.raises(ContractError, match="sample 1 finding lacks path"):
        findings.merge([{"post": [item], "suppressed": []}])


def test_a_review_past_the_cap_is_cut_instead_of_failing(root: Path) -> None:
    over = [finding(f"bad result {chr(97 + i)}") for i in range(findings.MAX_FINDINGS + 2)]
    cut = pipeline.within({"post": over, "suppressed": []})
    findings.validate(dict(cut), root)
    most = findings.MAX_FINDINGS
    assert [c["id"] for c in cut["post"]] == [c["id"] for c in over[:most]]
    assert [(c["id"], c["cause"]) for c in cut["suppressed"]] == [
        (c["id"], "over_budget") for c in over[most:]
    ]
    whole = {"post": over[:most], "suppressed": []}
    assert pipeline.within(whole) is whole


def test_the_cap_is_the_validated_maximum(root: Path) -> None:
    over = [finding(f"bad result {chr(97 + i)}") for i in range(findings.MAX_FINDINGS + 1)]
    with pytest.raises(ContractError, match="more than 10 findings"):
        findings.validate({"post": over, "suppressed": []}, root)
    findings.validate({"post": over[:-1], "suppressed": []}, root)
    review = {"max_findings_per_review": findings.MAX_FINDINGS + 1}
    with pytest.raises(errors.ConfigError, match="max_findings_per_review"):
        config.parse({**MINIMAL, "review": review})


def test_a_curated_review_keeps_every_finding_without_a_cap(tmp_path) -> None:
    (tmp_path / "e.txt").write_text("x")
    item = {
        "path": "a.rs",
        "line": 1,
        "side": "RIGHT",
        "title": "t",
        "body": "b",
        "category": "correctness",
        "numeric_claims": [],
        "evidence": {"kind": "run", "claim": "c", "artifact": "e.txt"},
    }
    count = findings.MAX_FINDINGS + 1
    over = {"post": [item | {"id": str(i)} for i in range(count)], "suppressed": []}
    with pytest.raises(ContractError, match="more than 10 findings"):
        findings.validate(over, tmp_path)
    assert findings.validate(over, tmp_path, most=None)


@pytest.mark.parametrize(
    ("body", "claims"),
    [
        ("Fails above 11 entries.", [{"value": 11, "description": "entries before failure"}]),
        ("lcov2xml retries 2 times.", [{"claim": "lcov2xml", "value": "2"}]),
    ],
)
def test_the_production_numeric_claims_pass_once_normalized(
    root: Path, body: str, claims: list[dict[str, Any]]
) -> None:
    item = finding(body)
    item["numeric_claims"] = claims
    result = {"commit_sha": "sha", "post": [item], "suppressed": []}
    with pytest.raises(ContractError, match=r"post\[0\] \(id .*\): numeric_claims\[0\]: needs"):
        findings.validate(result, root, commit="sha")
    fixed, _ = schema.normalize(result, prompts.schema("review-commit"))
    findings.validate(fixed, root, commit="sha")


def test_a_rejected_finding_is_named_by_its_place_and_id(root: Path) -> None:
    first, second = finding("one"), finding("two") | {"category": "bug"}
    with pytest.raises(ContractError) as caught:
        findings.validate({"post": [first, second], "suppressed": []}, root)
    assert str(caught.value).startswith(f"post[1] (id {second['id']!r}): missing or invalid")
    second["category"] = "correctness"
    second["numeric_claims"] = [{"number": 6}]
    with pytest.raises(ContractError, match=r"numeric_claims\[0\]: needs a nonempty \"id\" and "):
        findings.validate({"post": [first, second], "suppressed": []}, root)


def test_a_verifier_is_told_which_candidates_it_left_out() -> None:
    with pytest.raises(ContractError, match="omitted candidates: b, c"):
        findings.verdicts(
            {"verdicts": [{"id": "a", "verdict": "confirm", "reason": "x"}]}, {"a", "b", "c"}
        )


def test_a_hard_link_is_no_evidence(tmp_path: Path) -> None:
    root, outside = tmp_path / "work", tmp_path / "secret"
    root.mkdir()
    outside.write_text("host secret\n")
    (root / "linked").hardlink_to(outside)
    with pytest.raises(ContractError, match="missing or external evidence artifact"):
        findings.evidence_path(root, "linked")
    (root / "own").write_text("seen\n")
    assert findings.evidence_path(root, "own") == (root / "own").resolve()
