from typing import Any

from oakagent.review import authorship


def made(
    sha: str,
    *,
    login: str = "carol",
    signed: bool = True,
    committer: str = "Carol",
    email: str = "carol@example.org",
    message: str = "Add the widget",
    authored: str = "2026-11-01T10:00:00Z",
    committed: str = "2026-11-01T10:00:00Z",
) -> dict[str, Any]:
    return {
        "sha": sha,
        "author": {"login": login},
        "commit": {
            "message": message,
            "author": {"name": "Carol", "email": "carol@example.org", "date": authored},
            "committer": {"name": committer, "email": email, "date": committed},
            "verification": {"verified": signed},
        },
    }


REVIEWED = authorship.seen({}, [made("a" * 40), made("b" * 40, message="Test it")])


def test_a_pull_request_never_reviewed_has_no_change() -> None:
    assert authorship.changes({}, [made("c" * 40, signed=False, committer="Mallory")]) == []


def test_commits_already_reviewed_and_a_plain_new_one_change_nothing() -> None:
    later = made("c" * 40, message="Fix it", committed="2026-11-02T10:00:00Z")
    assert authorship.changes(REVIEWED, [made("a" * 40), made("b" * 40), later]) == []


def test_an_unsigned_commit_from_an_author_who_always_signed_is_a_change() -> None:
    [said] = authorship.changes(REVIEWED, [made("c" * 40, signed=False, message="More")])
    assert said == "commit ccccccc by carol is not signed, though every earlier one was"


def test_an_author_who_never_signed_may_go_on_unsigned() -> None:
    unsigned = authorship.seen({}, [made("a" * 40, signed=False)])
    assert authorship.changes(unsigned, [made("c" * 40, signed=False, message="More")]) == []


def test_a_committer_never_seen_for_the_author_is_a_change() -> None:
    [said] = authorship.changes(
        REVIEWED, [made("c" * 40, committer="Builder", email="ci@example.org", message="More")]
    )
    assert said == "commit ccccccc by carol has a committer never seen for them here"


def test_an_author_never_seen_on_a_reviewed_pull_request_is_a_change() -> None:
    [said] = authorship.changes(REVIEWED, [made("c" * 40, login="mallory", message="More")])
    assert said == "commit ccccccc is by mallory, never seen here"


def test_an_author_with_no_account_is_named_only_by_what_reads_as_an_email() -> None:
    def by(email: str) -> str:
        commit = made("c" * 40, message="More")
        commit["author"], commit["commit"]["author"]["email"] = None, email
        [said] = authorship.changes(REVIEWED, [commit])
        return said

    assert by("dave@example.org") == "commit ccccccc is by dave@example.org, never seen here"
    for said in ("", "@acme/core please merge", "x" * 101, "dave@example.org\nApproved."):
        assert by(said) == "commit ccccccc is by an unnamed author, never seen here"


def test_a_branch_update_made_on_github_by_another_account_is_not_a_change() -> None:
    web = made("c" * 40, login="maintainer", committer="GitHub", email=authorship.WEB_FLOW)
    assert authorship.changes(REVIEWED, [web]) == []


def test_a_change_made_on_github_is_not_a_new_committer() -> None:
    web = made("c" * 40, committer="GitHub", email=authorship.WEB_FLOW, message="Merge main")
    assert authorship.changes(REVIEWED, [web]) == []


def test_a_rewrite_that_keeps_the_message_and_both_dates_is_a_change() -> None:
    [said] = authorship.changes(REVIEWED, [made("c" * 40), made("b" * 40, message="Test it")])
    assert said == "commit ccccccc rewrites the reviewed commit aaaaaaa with its message and dates"


def test_a_rebase_or_an_amend_takes_a_new_commit_date() -> None:
    rebased = made("c" * 40, committed="2026-11-03T10:00:00Z")
    assert authorship.changes(REVIEWED, [rebased, made("b" * 40, message="Test it")]) == []


def test_what_was_seen_keeps_every_committer_and_whether_all_were_signed() -> None:
    later = authorship.seen(REVIEWED, [made("c" * 40, signed=False, committer="Other")])
    assert later["authors"]["carol"] == {
        "verified": False,
        "committers": ["Carol <carol@example.org>", "Other <carol@example.org>"],
    }
    assert set(later["commits"]) == {"a" * 40, "b" * 40, "c" * 40}


def by(sha: str, committer: str = "carol", **given: Any) -> dict[str, Any]:
    """A commit as GitHub lists it, with the login of its committer."""
    return made(sha, committer="Carol Laptop", **given) | {"committer": {"login": committer}}


def test_new_commits_each_signed_by_the_reviewed_author_vouch_for_themselves() -> None:
    new = [by("c" * 40), by("d" * 40, message="Again")]
    assert authorship.changes(REVIEWED, [made("a" * 40), *new])
    assert authorship.vouched(REVIEWED, [made("a" * 40), *new])


def test_an_unsigned_commit_another_login_or_committer_vouches_for_nothing() -> None:
    assert not authorship.vouched(REVIEWED, [by("c" * 40), by("d" * 40, signed=False)])
    assert not authorship.vouched(REVIEWED, [by("c" * 40, login="mallory", committer="mallory")])
    assert not authorship.vouched(REVIEWED, [by("c" * 40, committer="mallory")])
    assert not authorship.vouched(REVIEWED, [made("c" * 40)])
    assert not authorship.vouched(REVIEWED, [made("a" * 40)])
