from oakagent.checks.commit_messages import subject

GUIDE = (
    "CONTRIBUTING.md",
    "# Contributing\n\n## Commits\n\n- Avoid `feat(crap)` boilerplate. Subject should be <= 50 "
    "chars and\n  descriptive. Prefixing with `nix:` is not discouraged.\n",
)


def test_a_subject_within_the_guide_has_nothing_to_say() -> None:
    assert subject("nix: Pin the toolchain\n\nWhy it changed.", GUIDE) == []


def test_a_long_subject_is_left_to_the_people_reviewing() -> None:
    long = "Generate SUMMARY.md from an OKF index.md file in book.py\n\nBody."
    assert subject(long, GUIDE) == []


def test_a_type_prefix_cites_the_line_that_asks_to_avoid_it() -> None:
    [issue] = subject("feat(book): add index", GUIDE)
    assert (issue["quote"], issue["evidence"]) == ("feat(book): add index", "CONTRIBUTING.md:5")
    assert issue["problem"] == (
        "`feat(book):` is a type prefix, which CONTRIBUTING.md asks to avoid; "
        "a component prefix is fine."
    )


def test_a_guide_that_asks_for_the_form_is_not_read_as_avoiding_it() -> None:
    guide = ("CONTRIBUTING.md", "Use Conventional Commits, e.g. `feat(parser): add x`.\n")
    assert subject("feat(parser): add x", guide) == []


def test_a_component_prefix_is_not_a_type() -> None:
    assert subject("ci: post a range-diff on force pushes", GUIDE) == []
    assert len(subject("ci(cache): post a range-diff", GUIDE)) == 1


def test_without_a_guide_or_its_rules_nothing_is_counted() -> None:
    long = "x" * 80
    assert subject(long, None) == []
    assert subject("fix: " + long, ("CONTRIBUTING.md", "Subject should be <= 50 chars.\n")) == []
