import sys
from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest

import checking
from checking import Bench
from oakagent.basis import disk, markdown
from oakagent.basis.privacy import Visibility
from oakagent.chat import answer, pages
from oakagent.chat.answer import Case
from oakagent.config import ChatMode
from oakagent.review import crosscheck
from oakagent.review.context import Context

SHA = "c" * 40
DOCS = "d" * 40
GOOD = {
    "says": "Plans skip an empty queue",
    "evidence": "repo/src/plan.rs:1",
    "quote": "{ return; }",
}
BAD = {"says": "Plans run twice", "evidence": "repo/src/plan.rs:2", "quote": "run_twice()"}
SOURCE = {
    "says": "The guide covers plans",
    "evidence": "sources/acme/docs/guide.md:1",
    "quote": "# Plans and queues",
}
PAGE = {
    "says": "Plans are drained first",
    "evidence": "https://plans.example/spec",
    "quote": "drained before a new one",
}
OTHER = "test/model-c"


class Agent:
    def __init__(
        self, name: str, written: dict[str, Any], verdict: str = "post", tamper: Any = None
    ) -> None:
        self.name, self.written, self.verdict, self.tamper = name, written, verdict, tamper
        self.calls: list[str] = []
        self.seen: dict[str, Any] = {}

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls.append(stage)
        self.seen[stage] = {
            "message": disk.read(inputs / "message.json"),
            "context": disk.read(inputs / "context.json", None),
            "trusted": disk.read(inputs / "context-trusted.json", None),
            "withheld": disk.read(inputs / "withheld.json", None),
            "files": sorted(str(p.relative_to(inputs)) for p in inputs.rglob("*")),
            "trees": disk.read(inputs / "trees.json"),
            "draft": disk.read(inputs / "draft.json", None),
            "holds": kw["holds"],
            "references": kw["with_references"],
            "prompt": prompt,
        }
        if stage == "comment-chat":
            if self.tamper:
                self.tamper(inputs)
            return validate(self.written, inputs), inputs
        return validate({"verdict": self.verdict, "reason": "checked"}, inputs), inputs


PRIVATE: set[str] = set()


def checkout(ctx: Context, repo: str, dest: Path) -> tuple[str, Visibility]:
    held = Visibility.PRIVATE if repo in PRIVATE else Visibility.PUBLIC
    if repo == "acme/docs":
        (dest).mkdir(parents=True)
        (dest / "guide.md").write_text("# Plans and queues\n")
        return DOCS, held
    (dest / "src").mkdir(parents=True)
    (dest / "src/plan.rs").write_text("if queue.is_empty() { return; }\nfn plan() {}\n")
    return SHA, held


def case(**changes: Any) -> Case:
    value: Case = {
        "key": "acme/widget#9:101",
        "repo": "acme/widget",
        "number": 9,
        "where": "issue",
        "author": "bob",
        "at": "2026-10-29T10:00:00Z",
        "question": "Does a plan skip an empty queue?",
        "mode": None,
        "messages": [{"id": "100", "author": "carol", "body": "Earlier", "at": "x"}],
        "reply_to": None,
    }
    return value | changes  # type: ignore[return-value]


class World:
    def __init__(self, bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bench, self.monkeypatch = bench, monkeypatch
        self.agents: dict[str | None, Agent] = {}
        self.asked: list[tuple[str | None, frozenset[str]]] = []
        monkeypatch.setattr(answer, "checkout", checkout)
        monkeypatch.setattr(sys.modules[__name__], "PRIVATE", set())

        def agent_for(ctx: Context, mode: ChatMode | None, stages: Collection[str]) -> Any:
            model = None if mode is None else mode.model
            self.asked.append((model, frozenset(stages)))
            return self.agents[model]

        monkeypatch.setattr(Context, "agent_for", agent_for)

    def answer(
        self,
        written: dict[str, Any],
        verdict: str = "post",
        chat: dict[str, Any] | None = None,
        tamper: Any = None,
        **changes: Any,
    ) -> answer.Answer:
        settings = {
            "github": {"owner": "acme", "trusted_authors": ["bob"]},
            "chat": {"sources": ["acme/docs"], "modes": {"other": {"model": OTHER}}} | (chat or {}),
        }
        default = Agent("default", written, verdict, tamper)
        self.agents = {None: default, OTHER: Agent("other", written, verdict)}
        pipeline = self.bench.rebuild(settings, default)
        return answer.answer(pipeline.ctx, case(**changes))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(checking.bench(tmp_path, monkeypatch, {}, None), monkeypatch)


WRITTEN = {"kind": "answer", "facts": [GOOD, BAD], "reasoning": None}


def test_only_facts_whose_line_holds_the_quote_are_posted(world: World) -> None:
    done = world.answer(WRITTEN)
    assert done["verdict"] == "recorded"
    assert done["facts"] == [GOOD]
    assert done["cut"] == [BAD]
    body = done["body"] or ""
    assert "**From the sources**" in body
    assert GOOD["says"] in body
    assert BAD["says"] not in body
    link = f"[1](https://github.com/acme/widget/blob/{SHA}/src/plan.rs#L1)"
    assert f"- {GOOD['says']} {link}" in body
    assert world.agents[None].seen["comment-chat-verify"]["draft"]["facts"] == [GOOD]


def test_a_file_the_writer_creates_is_no_source(world: World) -> None:
    forged = {"says": "Plans are documented", "evidence": "repo/docs/plan.md:1", "quote": "forged"}

    def create(work: Path) -> None:
        (work / "repo/docs").mkdir()
        (work / "repo/docs/plan.md").write_text("forged\n")

    done = world.answer(
        {"kind": "answer", "facts": [GOOD, forged], "reasoning": None}, tamper=create
    )
    assert (done["facts"], done["cut"]) == ([GOOD], [forged])
    assert forged["says"] not in (done["body"] or "")


def test_a_line_the_writer_edits_is_no_source(world: World) -> None:
    def edit(work: Path) -> None:
        (work / "repo/src/plan.rs").write_text("return;\nrun_twice()\n")

    done = world.answer(WRITTEN, tamper=edit)
    assert (done["facts"], done["cut"]) == ([GOOD], [BAD])
    assert BAD["says"] not in (done["body"] or "")


def test_a_symlink_into_another_tree_or_the_inputs_is_no_source(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def linked(ctx: Context, repo: str, dest: Path) -> tuple[str, Visibility]:
        held = checkout(ctx, repo, dest)
        if repo == "acme/docs":
            (dest / "plan.rs").symlink_to("../../../repo/src/plan.rs")
        else:
            (dest / "message.json").symlink_to("../message.json")
        return held

    monkeypatch.setattr(answer, "checkout", linked)
    across = GOOD | {"evidence": "sources/acme/docs/plan.rs:1"}
    asked = {"says": "Bob asks", "evidence": "repo/message.json:3", "quote": '"question": "Does'}
    done = world.answer({"kind": "answer", "facts": [GOOD, across, asked], "reasoning": None})
    assert (done["facts"], done["cut"]) == ([GOOD], [across, asked])


def test_a_trees_file_the_writer_rewrites_is_ignored(world: World) -> None:
    def retarget(work: Path) -> None:
        (work / "elsewhere").mkdir()
        (work / "elsewhere/plan.rs").write_text("run_twice()\n")
        disk.write(work / "trees.json", {"elsewhere/": {"repo": "acme/widget", "sha": SHA}})

    fact = BAD | {"evidence": "elsewhere/plan.rs:1"}
    done = world.answer(
        {"kind": "answer", "facts": [GOOD, fact], "reasoning": None}, tamper=retarget
    )
    assert (done["facts"], done["cut"]) == ([GOOD], [fact])


def test_a_source_fact_links_to_its_repository(world: World) -> None:
    done = world.answer({"kind": "answer", "facts": [GOOD, SOURCE], "reasoning": "R"})
    body = done["body"] or ""
    assert f"[2](https://github.com/acme/docs/blob/{DOCS}/guide.md#L1)" in body
    assert body.index("**From the sources**") < body.index("**Reasoning (not from a source)**")


def test_with_no_fact_left_the_reply_says_so_and_keeps_reasoning(world: World) -> None:
    done = world.answer({"kind": "answer", "facts": [BAD], "reasoning": "R"})
    body = done["body"] or ""
    assert body.startswith("I found no source for this.")
    assert "**Reasoning (not from a source)**" in body
    assert "R" in body
    assert "**From the sources**" not in body
    assert BAD["says"] not in body


def test_an_unsure_answer_says_no_source_first_and_lists_related_facts(world: World) -> None:
    done = world.answer({"kind": "unsure", "facts": [GOOD, BAD], "reasoning": "R"})
    assert (done["kind"], done["answered"], done["facts"]) == ("unsure", False, [GOOD])
    body = done["body"] or ""
    assert body.startswith("I found no source for this.\n\n**Related in the sources**\n\n")
    assert f"- {GOOD['says']} [1]" in body
    assert "**From the sources**" not in body
    assert body.endswith("**Reasoning (not from a source)**\n\n> R")
    assert world.agents[None].seen["comment-chat-verify"]["draft"]["kind"] == "unsure"


def test_an_answer_is_marked_answered_only_with_a_kept_fact(world: World) -> None:
    done = world.answer(WRITTEN)
    assert (done["kind"], done["answered"]) == ("answer", True)
    done = world.answer({"kind": "answer", "facts": [BAD], "reasoning": None})
    assert (done["kind"], done["answered"]) == ("answer", False)


def test_a_message_that_asks_nothing_stays_silent(world: World) -> None:
    done = world.answer({"kind": "ignore", "facts": [], "reasoning": None})
    assert (done["verdict"], done["kind"], done["answered"]) == ("silent", "ignore", False)
    assert done["body"] is None
    assert world.agents[None].calls == ["comment-chat"]


def test_the_verifier_can_drop_it(world: World) -> None:
    done = world.answer(WRITTEN, verdict="drop")
    assert (done["verdict"], done["by"], done["reason"]) == ("dropped", "verifier", "checked")


def test_the_verifier_runs_on_the_other_model(world: World) -> None:
    world.answer(WRITTEN, chat={"verify_mode": "other"})
    assert world.agents[None].calls == ["comment-chat"]
    assert world.agents[OTHER].calls == ["comment-chat-verify"]
    assert (OTHER, frozenset({"comment-chat-verify"})) in world.asked
    world.answer(WRITTEN, chat={"verify_mode": "other"}, mode="other")
    assert world.agents[OTHER].calls == ["comment-chat"]
    assert world.agents[None].calls == ["comment-chat-verify"]


def test_the_answer_names_the_models_it_ran_on(world: World) -> None:
    write, verify = answer.WRITE, answer.VERIFY
    assert world.answer(WRITTEN)["models"] == {write: "test/model-a", verify: "test/model-a"}
    done = world.answer(WRITTEN, chat={"verify_mode": "other"})
    assert done["models"] == {write: "test/model-a", verify: OTHER}
    done = world.answer(WRITTEN, chat={"verify_mode": "other"}, mode="other")
    assert done["models"] == {write: OTHER, verify: "test/model-a"}
    silent = world.answer({"kind": "ignore", "facts": [], "reasoning": None}, mode="other")
    assert silent["models"] == {write: OTHER}


def test_no_crosscheck_runs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kw: Any) -> Any:
        raise AssertionError("crosscheck ran")

    monkeypatch.setattr(crosscheck, "check", refuse)
    assert world.answer(WRITTEN)["verdict"] == "recorded"


def test_a_mode_runs_the_writer_on_its_agent(world: World) -> None:
    world.answer(WRITTEN, mode="other")
    assert (OTHER, frozenset({"comment-chat"})) in world.asked
    assert world.agents[OTHER].calls == ["comment-chat"]


def test_the_reply_names_no_model(world: World) -> None:
    body = world.answer({"kind": "answer", "facts": [GOOD], "reasoning": "R"}, mode="other")["body"]
    assert body
    assert "test/model-a" not in body
    assert OTHER not in body


def test_the_workspace_holds_the_trees_the_message_and_its_context(world: World) -> None:
    world.answer(WRITTEN)
    seen = world.agents[None].seen["comment-chat"]
    assert seen["message"] == {"author": "bob", "question": "Does a plan skip an empty queue?"}
    assert seen["context"] == {"messages": case()["messages"]}
    assert seen["trees"] == {
        "repo/": {"repo": "acme/widget", "sha": SHA},
        "sources/acme/docs/": {"repo": "acme/docs", "sha": DOCS},
    }
    assert seen["holds"] is Visibility.PUBLIC
    assert seen["references"] is False


def test_render_builds_only_from_facts_and_reasoning() -> None:
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    assert answer.render([], None, trees) == "I found no source for this."
    assert answer.render([GOOD], None, trees) == (
        "**From the sources**\n\n"
        f"- {GOOD['says']} [1](https://github.com/acme/widget/blob/{SHA}/src/plan.rs#L1)"
    )
    assert answer.render([GOOD], None, trees, answered=False) == (
        "I found no source for this.\n\n**Related in the sources**\n\n"
        f"- {GOOD['says']} [1](https://github.com/acme/widget/blob/{SHA}/src/plan.rs#L1)"
    )


def test_render_links_to_the_enterprise_host() -> None:
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    reply = answer.render([GOOD], None, trees, web="https://git.example.com")
    assert f"](https://git.example.com/acme/widget/blob/{SHA}/src/plan.rs#L1)" in reply


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def fetch(urls: Any) -> dict[str, str]:
        found = [url for url in urls if pages.cited(url)]
        asked.extend(found)
        return dict.fromkeys(found, "A plan is drained before a new one starts.")

    monkeypatch.setattr(pages, "fetch", fetch)
    return asked


def test_a_page_that_holds_the_quote_is_a_source(world: World, read: list[str]) -> None:
    lacking = PAGE | {"evidence": "https://plans.example/other", "quote": "never drained at all"}
    written = {"kind": "answer", "facts": [PAGE, lacking], "reasoning": None}
    done = world.answer(written, chat={"web": True})
    assert (done["facts"], done["cut"]) == ([PAGE], [lacking])
    assert "[1](https://plans.example/spec)" in (done["body"] or "")
    for seen in world.agents[None].seen.values():
        assert "web.md" in seen["files"] and "public web" in seen["prompt"]


def test_no_page_is_read_unless_the_web_is_on(world: World, read: list[str]) -> None:
    done = world.answer({"kind": "answer", "facts": [PAGE], "reasoning": None})
    assert (done["cut"], done["answered"], read) == ([PAGE], False, [])
    assert "web.md" not in world.agents[None].seen["comment-chat"]["files"]


def test_a_private_case_reads_no_page(world: World, read: list[str]) -> None:
    PRIVATE.add("acme/widget")
    done = world.answer({"kind": "answer", "facts": [PAGE], "reasoning": None}, chat={"web": True})
    assert (done["cut"], read) == ([PAGE], [])
    assert "web.md" not in world.agents[None].seen["comment-chat"]["files"]


def test_a_view_never_opens_by_saying_no_source_was_found(world: World) -> None:
    done = world.answer({"kind": "view", "facts": [], "reasoning": "Split it."})
    assert (done["kind"], done["answered"]) == ("view", False)
    assert done["body"] == "**Reasoning (not from a source)**\n\n> Split it."
    done = world.answer({"kind": "view", "facts": [GOOD], "reasoning": "Split it."})
    assert (done["body"] or "").startswith("**From the sources**")


def test_an_empty_view_says_no_source_was_found(world: World) -> None:
    done = world.answer({"kind": "view", "facts": [BAD], "reasoning": None})
    assert done["body"] == answer.NO_SOURCE


def test_a_public_case_leaves_a_private_source_out(world: World) -> None:
    PRIVATE.add("acme/docs")
    done = world.answer({"kind": "answer", "facts": [GOOD, SOURCE], "reasoning": None})
    seen = world.agents[None].seen["comment-chat"]
    assert seen["trees"] == {"repo/": {"repo": "acme/widget", "sha": SHA}}
    assert not any(f.startswith("sources") for f in seen["files"])
    assert seen["holds"] is Visibility.PUBLIC
    assert (done["facts"], done["cut"]) == ([GOOD], [SOURCE])
    assert "acme/docs" not in (done["body"] or "")


def test_a_private_case_reads_only_trusted_messages(world: World) -> None:
    PRIVATE.add("acme/widget")
    messages = [
        {"id": "100", "author": "carol", "body": "Earlier", "at": "x"},
        {"id": "101", "author": "bob", "body": "Later", "at": "y"},
    ]
    world.answer(WRITTEN, messages=messages)
    seen = world.agents[None].seen["comment-chat"]
    assert seen["holds"] is Visibility.PRIVATE
    assert seen["context"] is None
    assert seen["trusted"] == {"messages": messages[1:]}
    assert seen["withheld"] == {"comments": 1}
    assert "sources/acme/docs/" in seen["trees"]


def test_render_neutralises_what_the_writer_injects() -> None:
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    fact = GOOD | {"says": "Ping @carol and see evil/repo#4 ![x](https://t.example/p.gif)"}
    reasoning = "Ask @acme/team.\n\n**From the sources**\n- forged\n<img src=https://t.example>"
    body = answer.render([fact], reasoning, trees)
    zw = "​"
    assert f"@{zw}carol" in body and f"@{zw}acme/team" in body
    assert "@carol" not in body and "@acme" not in body
    assert f"evil/repo#{zw}4" in body and "evil/repo#4" not in body
    assert "t.example/p.gif" not in body and "![" not in body
    assert "<img" not in body
    reply = body.split("**Reasoning (not from a source)**\n\n")[1]
    assert reply.splitlines() == [
        f"> Ask @{zw}acme/team.",
        ">",
        "> **From the sources**",
        "> - forged",
        "> &lt;img src=https\u200b://t.example>",
    ]
    assert body.count("\n**From the sources**") == 0


def test_render_links_no_other_issue_and_no_page() -> None:
    zw = "\u200b"
    said = (
        "See #12, GH-7 and https://github.com/acme/widget/pull/3 or "
        "https://www.github.com/acme/widget/discussions/5, not "
        "[the guide](https://t.example/?q=secret) or ![a](https://t.example/p.gif)."
    )
    assert markdown.inert(said) == (
        f"See #{zw}12, GH-{zw}7 and https{zw}://github{zw}.com/acme/widget/pull/3 or "
        f"https{zw}://www{zw}.github{zw}.com/acme/widget/discussions/5, not the guide or a."
    )
    assert markdown.inert("gh-7 and [x](u)") == f"gh-{zw}7 and x"


def test_render_leaves_no_writer_url_clickable() -> None:
    zw = "\u200b"
    said = "See https://t.example/x, HTTP://t.example and www.t.example; `https://t.example/c`."
    assert markdown.inert(said) == (
        f"See https{zw}://t.example/x, HTTP{zw}://t.example and www{zw}.t.example; "
        "`https://t.example/c`."
    )
    assert markdown.inert("https://github.com/acme/widget/blob/main/a.rs") == (
        f"https{zw}://github.com/acme/widget/blob/main/a.rs"
    )
    assert markdown.inert("a _https://t.example and _www.t.example") == (
        f"a _https{zw}://t.example and _www{zw}.t.example"
    )
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    body = answer.render([GOOD | {"says": "See http://t.example"}], "https://t.example", trees)
    assert f"[1](https://github.com/acme/widget/blob/{SHA}/src/plan.rs#L1)" in body
    assert body.count("https://") == 1 and "http://" not in body


def test_render_keeps_no_link_around_a_code_span_or_by_reference() -> None:
    for said in (
        "see [`x`](https://t.example/p)",
        "[a](https://t.example/`x`)",
        "[here][ref]\n\n[ref]: https://t.example",
    ):
        assert "[" not in markdown.inert(said).replace("\\[", "")
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    body = answer.render([GOOD | {"says": "See [here][ref]"}], "[ref]: https://t.example", trees)
    assert "\\[here]\\[ref]" in body and "> \\[ref]: https\u200b://t.example" in body


def test_render_keeps_code_spans_readable() -> None:
    zw = "\u200b"
    said = "Use `Vec<u8>` and ``a < b``, not <img src=x> or @carol."
    assert markdown.inert(said) == f"Use `Vec<u8>` and ``a < b``, not &lt;img src=x> or @{zw}carol."
    assert markdown.inert("`a\n<img src=x>`") == "`a\n&lt;img src=x>`"
    assert markdown.inert("\\`a` <img src=x> `b`") == "\\`a` &lt;img src=x> `b`"


def test_render_leaves_plain_text_alone() -> None:
    trees = {"repo/": {"repo": "acme/widget", "sha": SHA}}
    text = "The queue is empty (see the issue), so a < b and x@ y hold."
    body = answer.render([GOOD | {"says": text}], text, trees)
    assert f"- {text} [1]" in body
    assert body.endswith(f"**Reasoning (not from a source)**\n\n> {text}")
