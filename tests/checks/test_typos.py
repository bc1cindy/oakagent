import json
import shutil
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import checking
import fakes
import stages
from checking import Bench, Forge
from oakagent import config
from oakagent.basis import clock, disk, errors, github, sandbox, store
from oakagent.checks import typos
from oakagent.config import Mode
from oakagent.review.context import Context

SETTINGS = config.parse(stages.MINIMAL)

PATCH = """diff --git a/notes.md b/notes.md
--- a/notes.md
+++ b/notes.md
@@ -1,2 +1,6 @@
 # Notes
+The goal of create some output.
+```
+let the the = 1;
+```
+Run `the the tool` twice.
diff --git a/src/lib.rs b/src/lib.rs
--- a/src/lib.rs
+++ b/src/lib.rs
@@ -1,1 +1,4 @@
 fn main() {}
+/// Sends the the message to the peer.
+// TODO
+let x = 1; // not a comment line
"""
NOTES = (
    "# Notes\nThe goal of create some output.\n```\nlet the the = 1;\n```\n"
    "Run `the the tool` twice.\n"
)
FOUND = {"file": "notes.md", "line": 2, "quote": "of create", "fix": "of creating"}
POSTED = (
    'Typos in what this pull request adds:\n\n`notes.md`\n- l.2 - "of create" → "of creating"\n\n'
    "<sub><code>oakagent · automated</code></sub>\n<!-- oakagent:typos -->"
)


class Agent:
    def __init__(self, replies: list[list[dict]]) -> None:
        self.replies, self.calls = list(replies), 0
        self.lines: list[dict] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls += 1
        self.lines = disk.read(inputs / "lines.json")
        return validate({"typos": self.replies.pop(0)}, inputs), inputs


def review(world: Bench, head: str = "a" * 40, number: int = 5) -> dict:
    def write(run: Path) -> None:
        (run / "head/notes.md").write_text(NOTES)
        (run / "diff.patch").write_text(PATCH)

    return checking.reviewed(world, head, number=number, write=write)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, Agent([]))


def check(world: Bench, agent: Agent, prs: list[dict], **settings: Any) -> list:
    section = {"run": "live", "repos": ["acme/widget"]} | settings
    pipeline = world.rebuild({"typos": section}, agent)
    return typos.run(pipeline, prs)


def stored(world: Bench, number: int = 5) -> dict:
    return world.document("typos")[f"acme/widget#{number}"]


def test_only_added_prose_outside_code_and_whole_comments_are_offered(tmp_path: Path) -> None:
    lines = typos.offered(PATCH, tmp_path, 350)
    assert [(x["file"], x["line"]) for x in lines] == [
        ("notes.md", 2),
        ("notes.md", 3),
        ("notes.md", 4),
        ("notes.md", 5),
        ("notes.md", 6),
        ("src/lib.rs", 2),
    ]
    (tmp_path / "notes.md").write_text(NOTES)
    assert [(x["file"], x["line"]) for x in typos.offered(PATCH, tmp_path, 350)] == [
        ("notes.md", 2),
        ("notes.md", 6),
        ("src/lib.rs", 2),
    ]


@pytest.mark.parametrize(
    ("path", "locked"),
    [
        ("Cargo.lock", True),
        ("sub/flake.lock", True),
        ("package-lock.json", True),
        ("pnpm-lock.yaml", True),
        ("src/clock.rs", False),
        ("docs/blocks.md", False),
        ("deadlock.md", False),
    ],
)
def test_only_lockfiles_are_left_out(path: str, locked: bool) -> None:
    assert typos.lockfile(path) is locked


def test_an_added_line_that_looks_like_a_header_stays_in_its_file() -> None:
    patch = (
        "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n"
        "@@ -1,1 +1,3 @@\n keep\n+++ b/evil.md\n+teh word\n"
    )
    assert list(typos.added(patch)) == [("a.md", 2, "++ b/evil.md"), ("a.md", 3, "teh word")]


def test_a_report_is_shown_only_with_its_words_on_that_line() -> None:
    lines = {
        ("notes.md", 2): "The goal of create some output.",
        ("notes.md", 6): "Run `the the tool` twice.",
    }

    def item(**k: Any) -> dict:
        return dict(FOUND) | k

    assert typos.refusal(item(), lines, {}) is None
    assert typos.refusal(item(line=9), lines, {}) == "not a line this pull request adds"
    assert typos.refusal(item(quote="of creation"), lines, {}) == "the quote is not on that line"
    assert typos.refusal(item(fix="of create"), lines, {}) == "the fix changes nothing"
    assert typos.refusal(item(line=6, quote="the the", fix="the"), lines, {}) == "inside code"
    spelled = {("notes.md", 2): {"create"}}
    assert typos.refusal(item(), lines, spelled) == "the repository's spelling check reports it"


def test_one_list_is_posted_and_never_edited_or_repeated(world: Bench) -> None:
    invented = {"file": "notes.md", "line": 2, "quote": "invented words", "fix": "x"}
    agent = Agent([[FOUND, invented]])
    check(world, agent, [review(world)])
    assert len(world.github.sent) == 1
    assert world.github.sent[0][1]["body"] == POSTED
    assert stored(world)["refused"][0]["reason"] == "the quote is not on that line"
    check(world, agent, [review(world)])
    check(world, agent, [review(world, "c" * 40)])
    assert (agent.calls, len(world.github.sent), world.github.edited) == (1, 1, [])


def test_the_list_is_a_review_with_a_body_and_no_inline_comment(world: Bench) -> None:
    check(world, Agent([[FOUND]]), [review(world)])
    path, sent = world.github.sent[0]
    assert (path, sent["event"], sent["commit_id"], "comments" in sent) == (
        "/repos/acme/widget/pulls/5/reviews",
        "COMMENT",
        "a" * 40,
        False,
    )
    assert stored(world)["review_id"] == 7


def test_an_item_mentions_no_one_and_links_nowhere() -> None:
    items = [{"file": "a.md", "line": 1, "quote": "@bob teh", "fix": "[the](https://t.example)"}]
    assert '- l.1 - "@\u200bbob teh" → "the"' in typos.body(items, config=SETTINGS)


def test_a_fence_or_backtick_in_an_item_breaks_out_of_nothing() -> None:
    fence = "```\n@org/security\n[click](https://evil.example)\n```"
    items = [
        {"file": "docs/a`@org/team`.md", "line": 1, "quote": "teh", "fix": "the"},
        {"file": "README.md", "line": 2, "quote": "teh", "fix": fence},
    ]
    posted = typos.body(items, config=SETTINGS)
    assert "\n``docs/a`@org/team`.md``\n" in posted
    assert '"teh" → "``` @org/security [click](https://evil.example) ```"' in posted
    with pytest.raises(errors.ContractError, match="one line"):
        typos.validate({"typos": items}, Path())


def test_every_item_is_listed_and_only_a_comments_size_cuts_the_list() -> None:
    items = [{"file": "a.md", "line": n, "quote": "teh", "fix": "the"} for n in range(1, 60)]
    assert typos.body(items, config=SETTINGS).count("\n- l.") == 59
    assert "more." not in typos.body(items, config=SETTINGS)
    big = [{"file": "a.md", "line": n, "quote": "x" * 400, "fix": "y" * 400} for n in range(1, 200)]
    long = typos.body(big, config=SETTINGS)
    assert len(long) < 61000
    assert "more." in long


def person(login: str, body: str, kind: str = "User") -> dict:
    return {"user": {"login": login, "type": kind}, "body": body}


def item(quote: str, line: int = 2) -> dict:
    return {"file": "notes.md", "line": line, "quote": quote, "fix": "x"}


def test_what_a_person_already_pointed_out_is_not_said_again(world: Bench) -> None:
    human = person(
        "dave",
        'some typos:\n- l.2 - "the goal of create some output" → "of creating"\n'
        '- l.9 - "the cost function … are indeed decreasing" → "is indeed"\n- "targetted"',
    )
    bot = person("reviewer-bot", '- l.2 - "Metrics makes it" → "Metrics make it"')
    suggestion = {
        "user": {"login": "bob", "type": "User"},
        "path": "notes.md",
        "line": 7,
        "body": "```suggestion\nfixed\n```",
    }
    already = typos.said(Forge([human, bot], [suggestion]), "acme/widget", 5, "reviewer-bot")
    assert typos.pointed(item("of create"), already) == "dave"
    assert typos.pointed(item("execution are indeed decreasing"), already) == "dave"
    assert typos.pointed(item("targetted"), already) == "dave"
    assert typos.pointed(item("anything at all", 7), already) == "bob"
    # The harness's own list, a quoted fix, and one shared word point at nothing.
    assert typos.pointed(item("Metrics makes it"), already) is None
    assert typos.pointed(item("sort of creating"), already) is None
    assert typos.pointed(item("sort the goal twice"), already) is None
    pairs = person(
        "dave",
        'L59: "are assumed quantify" → "assumed to quantify"; '
        '"that liquidity is must be" → "must be"',
    )
    several = typos.said(Forge([pairs]), "acme/widget", 5, "reviewer-bot")
    assert typos.pointed(item("that liquidity is must be effectively locked up"), several) == "dave"
    assert typos.pointed(item("is assumed to quantify the"), several) is None
    assert typos.pointed(item("then the cost function grows"), already) == "dave"
    near = person("dave", '- l.2 - "goal of create" → "goal of creating"')
    agent = Agent([[FOUND, {**FOUND, "quote": "some output", "fix": "some outputs"}]])
    check(world, agent, [review(world)], run="live")
    assert world.github.sent[0][1]["body"].count("\n- l.") == 2
    world.github.sent.clear()
    world.github.comments = [near]
    world.rebuild({}, None)
    disk.write(world.ctx.store.root / "typos.json", {})
    agent = Agent([[FOUND, {**FOUND, "quote": "some output", "fix": "some outputs"}]])
    check(world, agent, [review(world)])
    assert world.github.sent[0][1]["body"].count("\n- l.") == 1
    assert stored(world)["refused"][0]["reason"] == "already pointed out by dave"


def test_an_unquoted_list_of_mistakes_counts_as_pointed_out() -> None:
    listed = person(
        "dave",
        "- L59: were not delivered.. → were not delivered.\r\n"
        "- L129: attemptsby → attempts by\r\n"
        "- L171: (which itself a privacy concern) → (which is itself a privacy concern)\r\n"
        "- L195: peers which proposing → peers proposing\r\n- L171: reliabiliy → reliability",
    )
    already = typos.said(Forge([listed]), "acme/widget", 5, "reviewer-bot")
    # One misspelled word inside a longer quote is the same mistake on the line the list names.
    assert typos.pointed(item("degrading reliabiliy", 171), already) == "dave"
    assert typos.pointed(item("degrading reliabiliy", 40), already) is None
    for quote in (
        "were not delivered..",
        "attemptsby",
        "which itself a privacy concern",
        "peers which proposing coalition formation proposals",
    ):
        assert typos.pointed(item(quote), already) == "dave", quote
    # The fix on the right of the arrow points at nothing.
    assert typos.pointed(item("attempts by simply"), already) is None
    assert typos.pointed(item("and setting $n = 1$"), already) is None


def test_a_pull_request_with_nothing_to_report_gets_no_comment(world: Bench) -> None:
    check(world, Agent([[]]), [review(world)])
    assert (world.github.sent, stored(world)["body"]) == ([], None)


def test_repositories_are_named_by_pattern(world: Bench) -> None:
    pr = review(world)
    assert check(world, Agent([[FOUND]]), [pr], repos=["other/*"], run="dry") == []
    assert len(check(world, Agent([[FOUND]]), [pr], repos=["acme/*"], run="dry")) == 1


def test_a_list_recorded_unpublished_is_sent_later_without_reading_again(world: Bench) -> None:
    agent, pr = Agent([[FOUND]]), review(world)
    check(world, agent, [pr], run="dry")
    assert (world.github.sent, stored(world).get("published")) == ([], None)
    check(world, agent, [pr])
    assert (agent.calls, len(world.github.sent)) == (1, 1)
    assert check(world, agent, [pr], repos=[]) == []


class Lost(Forge):
    """Takes the first post but loses its answer, or refuses posts to `refused`."""

    def __init__(self, refused: str = "") -> None:
        super().__init__()
        self.refused, self.lost = refused, True

    def post(self, path: str, data: Any) -> Any:
        if self.refused and self.refused in path:
            raise github.APIError("locked", status=422)
        self.sent.append((path, data))
        if self.lost:
            self.lost = False
            self.reviews.append({"id": 9, "user": {"login": self.user}, "body": data["body"]})
            raise github.APIError("timed out", delivery=github.Delivery.UNKNOWN)
        return {"id": 7, "html_url": "u"}


def test_a_list_github_took_though_its_answer_was_lost_is_never_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = checking.bench(tmp_path, monkeypatch, {}, Agent([]), github=Lost())
    agent = Agent([[FOUND]])
    check(world, agent, [review(world)])
    assert "sending" in stored(world)
    check(world, agent, [review(world, "c" * 40)])
    assert (agent.calls, len(world.github.sent)) == (1, 1)
    assert (stored(world)["review_id"], "sending" in stored(world)) == (9, False)


class Late(Lost):
    """Takes the first post and loses its answer, and lists the post only once `held` is moved
    into `reviews`, as GitHub may list a post it took a while later."""

    def __init__(self) -> None:
        super().__init__()
        self.held: list[dict[str, Any]] = []

    def post(self, path: str, data: Any) -> Any:
        try:
            return super().post(path, data)
        except github.APIError:
            self.held.append(self.reviews.pop())
            raise


def test_a_list_github_lists_late_is_not_sent_again_on_one_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = Late()
    world = checking.bench(tmp_path, monkeypatch, {}, Agent([]), github=forge)
    agent = Agent([[FOUND]])
    check(world, agent, [review(world)])
    check(world, agent, [review(world, "c" * 40)])
    assert (len(forge.sent), "sending" in stored(world)) == (1, True)
    forge.reviews += forge.held
    check(world, agent, [review(world, "c" * 40)])
    assert (len(forge.sent), stored(world)["review_id"]) == (1, 9)


def test_a_refused_list_is_kept_and_leaves_the_next_pull_request_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forge = Lost(refused="/pulls/5/")
    forge.lost = False
    world = checking.bench(tmp_path, monkeypatch, {}, Agent([]), github=forge)
    agent = Agent([[FOUND], [FOUND]])
    prs = [review(world, number=5), review(world, number=6)]
    check(world, agent, prs)
    assert (stored(world, 5)["unsent"], stored(world, 6)["review_id"]) == (True, 7)
    check(world, agent, prs)
    assert (agent.calls, len(forge.sent)) == (2, 1)


def test_nothing_is_sent_by_a_dry_run(world: Bench) -> None:
    pipeline = world.rebuild({"typos": {"run": "live", "repos": ["*"]}}, Agent([[FOUND]]), Mode.DRY)
    typos.run(pipeline, [review(world)])
    assert (world.github.sent, stored(world)["body"] is not None) == ([], True)


class Jail(fakes.Unconfined):
    def __init__(self) -> None:
        self.given: dict[str, Any] = {}

    def wrap(self, argv: Any, **given: Any) -> list[str]:
        self.given = given
        return super().wrap(argv, **given)


def spelling(root: Path, jail: Jail | None = None) -> Context:
    """What the spelling check uses of a run's context."""
    agent = SimpleNamespace(sandbox=jail or Jail(), hidden=lambda: [root / "home"])
    held = store.Disk(root / "home/state")
    deadline = clock.Deadline(60)
    return cast(Any, SimpleNamespace(agent=agent, store=held, config=SETTINGS, deadline=deadline))


def test_the_spelling_check_reads_only_the_head_and_reaches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head, jail = tmp_path / "head", Jail()
    head.mkdir()
    (head / "typos.toml").write_text("")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/bin/echo")
    typos.misspelled(spelling(tmp_path, jail), head, ["notes.md"])
    given = jail.given
    assert given["network"] is sandbox.Network.NONE and given["hidden"] == [tmp_path / "home"]
    assert given["readonly"] == [Path("/bin/echo").resolve(), head]
    assert not given.get("writable") and not given["work"].exists()


def test_the_spelling_check_runs_only_where_the_repository_has_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = tmp_path / "head"
    head.mkdir()
    tool = tmp_path / "bin/typos"
    tool.parent.mkdir()
    row = json.dumps({"type": "typo", "path": "./notes.md", "line_num": 2, "typo": "create"})
    tool.write_text(f"#!/bin/sh\necho '{row}'\necho 'not json'\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(tool))
    assert typos.misspelled(spelling(tmp_path), head, ["notes.md"]) == {}
    (head / "typos.toml").write_text("")
    assert typos.misspelled(spelling(tmp_path), head, ["notes.md"]) == {("notes.md", 2): {"create"}}


def test_a_file_named_like_an_option_reaches_typos_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = tmp_path / "head"
    head.mkdir()
    (head / "typos.toml").write_text("")
    seen = tmp_path / "argv.txt"
    tool = tmp_path / "bin/typos"
    tool.parent.mkdir()
    tool.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {seen}\n')
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(tool))
    typos.misspelled(spelling(tmp_path), head, ["--write-changes", "notes.md"])
    assert seen.read_text().splitlines() == [
        "--format",
        "json",
        "--",
        "--write-changes",
        "notes.md",
    ]


def test_the_spelling_check_gets_none_of_the_service_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = tmp_path / "head"
    head.mkdir()
    (head / "typos.toml").write_text("")
    seen = tmp_path / "env.txt"
    tool = tmp_path / "bin/typos"
    tool.parent.mkdir()
    tool.write_text(f"#!/bin/sh\nenv > {seen}\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: str(tool))
    monkeypatch.setenv("OAKAGENT_GITHUB_TOKEN", "ghp_service_token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-model-key")
    typos.misspelled(spelling(tmp_path), head, ["notes.md"])
    names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
    assert not {name for name in names if name.startswith("OAKAGENT_")}
    assert "ANTHROPIC_API_KEY" not in names
    assert "ghp_service_token" not in seen.read_text()


def test_a_missing_typos_binary_skips_the_spelling_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".typos.toml").write_text("")
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None)
    assert typos.misspelled(spelling(tmp_path), tmp_path, ["notes.md"]) == {}
    assert "typos is not on PATH" in capsys.readouterr().err


def test_a_token_that_is_not_the_bot_posts_nothing(world: Bench) -> None:
    world.github.user = "dave"
    with pytest.raises(errors.Error):
        check(world, Agent([[FOUND]]), [review(world)])
    assert world.github.sent == []


def test_a_failed_read_waits_and_skips_that_pull_request_and_the_deadline_is_not_absorbed(
    world: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            self.calls += 1
            if self.calls == 1:
                raise errors.ContractError("bad reply")
            return super().run(inputs, stage, prompt, validate, **kw)

    prs = [review(world, "a" * 40, number=5), review(world, "b" * 40, number=6)]
    failing = Failing([[FOUND], [FOUND]])
    done = check(world, failing, prs)
    assert [key for key, _ in done] == ["acme/widget#6"]
    calls = failing.calls
    check(world, failing, prs)
    assert failing.calls == calls
    checking.later(monkeypatch, hours=1)
    assert [key for key, _ in check(world, failing, prs)] == ["acme/widget#5"]

    # A failed attempt takes its place in the limit, so a failing provider is not asked again.
    later = Failing([[FOUND]])
    prs = [review(world, "d" * 40, number=8), review(world, "e" * 40, number=9)]
    assert check(world, later, prs, per_tick=1) == [] and later.calls == 1

    class Late(Agent):
        def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
            raise errors.Expired("time is up")

    with pytest.raises(errors.Expired):
        check(world, Late([]), [review(world, "c" * 40, number=7)])


@pytest.mark.parametrize("change", [{"state": "closed"}, {"head": "f" * 40}])
def test_no_list_goes_to_a_pull_request_that_closed_or_moved(
    world: Bench, change: dict[str, str]
) -> None:
    agent = Agent([[FOUND], [FOUND]])
    pr = review(world)
    for name, value in change.items():
        setattr(world.github, name, value)
    check(world, agent, [pr])
    assert world.github.sent == [] and "sending" not in stored(world)
    # The next head gets the one list.
    world.github.state = "open"
    check(world, agent, [review(world, "c" * 40)])
    [(_, sent)] = world.github.sent
    assert sent["commit_id"] == "c" * 40


@pytest.mark.parametrize("word", ["“aaa", " ", '"a" ', "`a` -> ", "; "])
def test_the_longest_comment_is_read_for_typos_at_once(word: str) -> None:
    comment = {"user": {"login": "dave", "type": "User"}, "body": word * (65_000 // len(word))}
    began = time.process_time()
    typos.said(Forge([comment]), "acme/widget", 5, "reviewer-bot")
    assert time.process_time() - began < 5
