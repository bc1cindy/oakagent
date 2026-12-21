import copy
from typing import Any

from oakagent import prompts
from oakagent.basis import schema

REVIEW = prompts.schema("review-curate")


def review(*claims: Any) -> dict[str, Any]:
    finding = {
        "id": "f1",
        "body": "Retries 3 times.",
        "category": "correctness",
        "numeric_claims": list(claims),
        "evidence": {"kind": "run", "claim": "retries", "artifact": "evidence/a.txt"},
    }
    return {
        "pr": {"repo": "acme/widget", "number": 1, "head_sha": "h"},
        "post": [copy.deepcopy(finding) for _ in range(3)],
        "suppressed": [],
    }


def test_each_error_names_its_path_what_it_needs_and_what_it_has():
    value = review({"description": "retries"})
    value["post"][1] = dict(value["post"][1], line="10", category="bug")
    del value["suppressed"]
    found = schema.errors(value, REVIEW)
    assert 'top level: needs "suppressed"; got "pr", "post"' in found
    assert 'post[2].numeric_claims[0]: needs "id" and "claimed"; got "description"' in found
    assert "post[1].line: expected an integer; got a string '10'" in found
    assert any(e.startswith('post[1].category: expected one of "correctness"') for e in found)
    assert schema.check(review(), REVIEW) is None


def test_the_production_numeric_claims_are_normalized_and_conform():
    for given, expected in (
        (
            [{"value": 11, "description": "entries"}],
            [{"claimed": 11, "description": "entries", "id": "N1"}],
        ),
        (
            [{"claim": "lcov2xml", "value": "2"}],
            [{"claim": "lcov2xml", "claimed": "2", "id": "N1"}],
        ),
    ):
        fixed, changes = schema.normalize(review(*given), REVIEW)
        assert fixed["post"][0]["numeric_claims"] == expected
        assert schema.check(fixed, REVIEW) is None
        assert 'post[0].numeric_claims[0]: renamed "value" to "claimed"' in changes
        assert 'post[0].numeric_claims[0]: added "id": "N1"' in changes


def test_normalization_invents_nothing_and_leaves_what_is_ambiguous():
    value = review({"id": "N1", "claimed": 3}, {"value": 4, "claimed": 5}, {"number": 6})
    fixed, changes = schema.normalize(value, REVIEW)
    assert fixed["post"][0]["numeric_claims"] == [
        {"id": "N1", "claimed": 3},
        {"value": 4, "claimed": 5, "id": "N2"},
        {"number": 6, "id": "N3"},
    ]
    assert not any("renamed" in change for change in changes)
    assert value["post"][0]["numeric_claims"][2] == {"number": 6}
    assert schema.check(fixed, REVIEW) == (
        'post[0].numeric_claims[2]: needs "claimed"; got "number", "id"; '
        'post[1].numeric_claims[2]: needs "claimed"; got "number", "id"; '
        'post[2].numeric_claims[2]: needs "claimed"; got "number", "id"'
    )


def test_a_conforming_output_is_left_as_it_is():
    value = review({"id": "length", "claimed": 3})
    assert schema.normalize(value, REVIEW) == (value, [])


def test_closed_objects_name_what_they_do_not_allow():
    found = schema.errors(
        {"rewrites": [{"id": "a", "body": "b", "why": "c"}]}, prompts.schema("review-rewrite")
    )
    assert found[0].startswith('rewrites[0]: unexpected "why"; allowed "id", "body"')


def test_too_many_errors_are_counted_not_listed():
    message = schema.check({"typos": [{}] * 10}, prompts.schema("comment-typos"))
    assert message is not None and message.endswith("; and 2 more")


def test_an_agent_reads_the_schema_without_the_normalization_keywords():
    shown = str(schema.shown(REVIEW))
    assert "x-aliases" not in shown and "x-ids" not in shown and "numeric_claims" in shown
