import time
from pathlib import Path
from typing import Any, cast

import pytest

import checking
from checking import Bench
from oakagent.threads import mentions, references

COMMENT = {
    "id": 1,
    "user": {"login": "alice"},
    "created_at": "2026-10-01T00:00:00Z",
    "html_url": "u1",
    "issue_url": "https://api.github.com/repos/acme/widget/issues/7",
    "body": "@reviewer-bot CI already runs the tests",
}


class API:
    def __init__(self, **answers: list[dict[str, Any]]) -> None:
        self.answers, self.asked = answers, []

    def pages(self, path: str, field: str | None = None) -> list[Any]:
        if path.startswith("/orgs/"):
            return [{"full_name": "acme/widget"}]
        self.asked.append(path)
        return next((value for part, value in self.answers.items() if part in path), [])


def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api: API) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, None, github=cast(Any, api))


def test_a_mention_is_recorded_once_with_where_it_was_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = dict(COMMENT, id=2, user={"login": "reviewer-bot"})
    other = dict(COMMENT, id=3, body="see @reviewer-bot-fan and email reviewer-bot")
    api = API(**{"issues/comments": [COMMENT, own, other]})
    world = bench(tmp_path, monkeypatch, api)
    new = mentions.collect(world.pipeline)
    assert [(m["author"], m["number"], m["kind"], m["url"]) for m in new.values()] == [
        ("alice", 7, "comment", "u1")
    ]
    assert mentions.collect(world.pipeline) == {}
    assert "since=" in api.asked[-3]


def test_a_look_reads_github_without_the_lock_and_never_moves_the_cursor_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tick and `oakagent fix` both collect, so a slow look must not hold the record's lock
    while it reads, and a look that started earlier must not undo a later one's cursor."""
    api = API(**{"issues/comments": [COMMENT]})
    world = bench(tmp_path, monkeypatch, api)
    pages = api.pages

    def unlocked(path: str, field: str | None = None) -> list[Any]:
        with world.ctx.store.lock(mentions.DOCUMENT):
            return pages(path, field)

    monkeypatch.setattr(api, "pages", unlocked)
    later = "2999-01-01T00:00:00Z"
    with world.ctx.store.document(mentions.DOCUMENT).mutate(mentions.empty()) as record:
        record["since"] = later
    assert list(mentions.collect(world.pipeline)) == ["acme/widget:comment:1"]
    assert mentions.ledger(world.ctx.store)["since"] == later


def test_descriptions_and_review_bodies_are_read_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = {
        "id": 5,
        "number": 9,
        "user": {"login": "bob"},
        "created_at": "2026-10-02T00:00:00Z",
        "html_url": "u5",
        "repository_url": "https://api.github.com/repos/acme/widget",
        "body": "plain",
        "pull_request": {},
    }
    review = {
        "id": 6,
        "user": {"login": "bob"},
        "submitted_at": "2026-10-02T00:00:00Z",
        "html_url": "u6",
        "body": "@reviewer-bot look here",
    }
    api = API(**{"search/issues": [issue], "pulls/9/reviews": [review]})
    new = mentions.collect(bench(tmp_path, monkeypatch, api).pipeline)
    assert [(m["kind"], m["number"], m["at"]) for m in new.values()] == [
        ("review", 9, "2026-10-02T00:00:00Z")
    ]
    assert any("mentions:reviewer-bot+" in path for path in api.asked)


def test_a_comment_quoting_the_bot_is_recorded_as_spoken_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "None of this pull request's code was run: it changes `build.rs`."
    bot = dict(COMMENT, id=2, user={"login": "reviewer-bot"}, body=said)
    quoting = dict(COMMENT, id=3, body="> it changes build.rs.\n\nwhy?")
    short = dict(COMMENT, id=4, body="> it\n\nwhat?")
    other = dict(COMMENT, id=5, body="> a sentence nobody here wrote\n\nwhat?")
    api = API(**{"issues/comments?": [quoting, short, other], "issues/7/comments": [bot]})
    new = mentions.collect(bench(tmp_path, monkeypatch, api).pipeline)
    assert {k: m.get("quoted") for k, m in new.items()} == {"acme/widget:comment:3": True}


def test_a_bot_quoting_the_name_is_not_a_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = dict(
        COMMENT,
        id=4,
        user={"login": "github-actions[bot]", "type": "Bot"},
        body="range-diff: Mention `@reviewer-bot` to give feedback",
    )
    api = API(**{"issues/comments": [bot]})
    assert mentions.collect(bench(tmp_path, monkeypatch, api).pipeline) == {}


def test_read_mentions_leave_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = bench(tmp_path, monkeypatch, API(**{"issues/comments": [COMMENT]}))
    mentions.collect(world.pipeline)
    store = world.ctx.store
    assert (mentions.mark_read(store), mentions.mark_read(store)) == (1, 0)


def test_mention_uses_configured_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default = dict(COMMENT, id=8, body="@oakagent please look")
    api = API(**{"issues/comments": [COMMENT, default]})
    new = mentions.collect(bench(tmp_path, monkeypatch, api).pipeline)
    assert [m["body"] for m in new.values()] == [COMMENT["body"]]
    assert mentions.named("reviewer-bot").search("thanks @Reviewer-Bot!")
    assert not mentions.named("reviewer-bot").search("@oakagent")


def test_named_repositories_are_searched_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = API()
    world = checking.bench(
        tmp_path,
        monkeypatch,
        {"github": {"owner": "acme", "repos": ["acme/widget"]}},
        None,
        github=cast(Any, api),
    )
    mentions.collect(world.pipeline)
    [search] = [path for path in api.asked if path.startswith("/search/")]
    assert search.startswith("/search/issues?q=repo:acme/widget+mentions:reviewer-bot+")


def test_the_fix_command_shown_as_code_is_not_said() -> None:
    assert mentions.commands_fix("@oak fix the overflow", "oak")
    assert mentions.commands_fix("`a.rs` overflows\n\n@oak fix it, as `b.rs` does", "oak")
    assert not mentions.commands_fix("write `@oak fix` to ask for a change", "oak")
    assert not mentions.commands_fix("as in:\n```\n@oak fix the overflow\n```\nthanks", "oak")
    assert not mentions.commands_fix("~~~text\n@oak fix it", "oak")
    # A stray backtick does not hide what a later paragraph says.
    assert mentions.commands_fix("a ` here\n\n@oak fix it\n\nand ` there", "oak")


@pytest.mark.parametrize("word", ["`", "`a", "`a``b", "~~~\n", "\n", "a-", "a/", "@bot "])
def test_the_longest_comment_is_read_at_once(word: str) -> None:
    body = "x " + word * (65_000 // len(word))
    began = time.process_time()
    mentions.commands_fix(body, "bot")
    references.found([body], "acme/widget", 1)
    assert time.process_time() - began < 5


def test_a_code_span_closes_at_a_run_of_as_many_backticks() -> None:
    assert not mentions.commands_fix("``a ` @bot fix``", "bot")
    assert mentions.commands_fix("`a` @bot fix `b`", "bot")


def test_a_review_a_bot_wrote_is_no_mention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pull = {
        "id": 5,
        "number": 9,
        "user": {"login": "bob"},
        "repository_url": "https://api.github.com/repos/acme/widget",
        "pull_request": {},
    }
    said = {"submitted_at": "2026-10-02T00:00:00Z", "body": "@reviewer-bot fix this"}
    reviews = [
        said | {"id": 6, "user": {"login": "ci-helper", "type": "Bot"}},
        said | {"id": 7, "user": {"login": "linter[bot]"}},
        said | {"id": 8, "user": {"login": "bob", "type": "User"}},
    ]
    api = API(**{"search/issues": [pull], "pulls/9/reviews": reviews})
    new = mentions.collect(bench(tmp_path, monkeypatch, api).pipeline)
    assert list(new) == ["acme/widget:review:8"]
