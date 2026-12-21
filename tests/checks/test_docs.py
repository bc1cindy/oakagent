from pathlib import Path
from typing import Any

import pytest

import checking
import stages
from checking import Bench
from oakagent import config
from oakagent.basis import disk, errors
from oakagent.checks import docs
from oakagent.config import Mode

SETTINGS = config.parse(stages.MINIMAL)

PATCH = """diff --git a/src/lib.rs b/src/lib.rs
--- a/src/lib.rs
+++ b/src/lib.rs
@@ -1,1 +1,9 @@
 fn main() {}
+/// What every handler returns.
+pub type Answer<T> = Result<T, Error>;
+
+/// Store `message` in the next mailbox.
+pub fn write(&mut self, message: &[u8]) -> Result<(), Error> {
+    self.next()?;
+    self.put(message)
+}
"""
LIB = "\n".join(line[1:] for line in PATCH.splitlines()[5:])
FOUND = {
    "file": "src/lib.rs",
    "line": 2,
    "quote": "What every handler returns.",
    "problem": "The sentence names the type only by a riddle.",
    "rewrite": "The result type of every handler.",
}
POSTED = (
    "Doc comments in what this pull request adds:\n\n`src/lib.rs`\n"
    '- l.2: "What every handler returns.". The sentence names the type only by a riddle.\n'
    "  Suggested: The result type of every handler.\n\n"
    "<sub><code>oakagent · automated</code></sub>\n<!-- oakagent:docs -->"
)


class Agent:
    def __init__(self, replies: list[list[dict]]) -> None:
        self.replies, self.calls = list(replies), 0
        self.blocks: list[dict] = []

    def run(self, inputs: Path, stage: str, prompt: str, validate: Any, **kw: Any):
        self.calls += 1
        self.blocks = disk.read(inputs / "blocks.json")
        return validate({"docs": self.replies.pop(0)}, inputs), inputs


def review(world: Bench, head: str = "a" * 40, number: int = 5) -> dict:
    def write(run: Path) -> None:
        (run / "head/src").mkdir(parents=True, exist_ok=True)
        (run / "head/src/lib.rs").write_text("fn main() {}\n" + LIB + "\n")
        (run / "diff.patch").write_text(PATCH)

    return checking.reviewed(world, head, number=number, write=write)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return checking.bench(tmp_path, monkeypatch, {}, Agent([]))


def check(world: Bench, agent: Agent, prs: list[dict], mode: Mode = Mode.LIVE, **kw: Any) -> list:
    section = {"run": "live", "repos": ["acme/widget"]} | kw
    return docs.run(world.rebuild({"docs": section}, agent, mode), prs)


def stored(world: Bench, number: int = 5) -> dict:
    return world.document("docs")[f"acme/widget#{number}"]


def test_each_added_doc_block_is_offered_with_the_code_it_documents(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("fn main() {}\n" + LIB + "\n")
    found = docs.blocks(PATCH, tmp_path, 60)
    assert [(b["line"], b["doc"]) for b in found] == [
        (2, "/// What every handler returns."),
        (5, "/// Store `message` in the next mailbox."),
    ]
    assert found[0]["code"].startswith("pub type Answer<T>")
    assert found[0]["hints"] == ["riddle-phrasing"]
    assert found[1]["hints"] == ["failure-undocumented"]
    assert docs.blocks(PATCH, tmp_path, 1) == found[:1]


def test_a_report_is_shown_only_when_it_quotes_its_block_and_changes_it() -> None:
    by = {("src/lib.rs", 2): {"doc": "/// What every handler\n/// returns."}}

    def item(**k: Any) -> dict:
        return dict(FOUND) | k

    assert docs.refusal(item(), by) is None
    assert docs.refusal(item(line=3), by) == (
        "not the first line of a doc block this pull request adds"
    )
    assert docs.refusal(item(quote="invented"), by) == "the quote is not in that doc block"
    assert docs.refusal(item(rewrite=" What every  handler returns. "), by) == (
        "the rewrite changes nothing"
    )
    with pytest.raises(errors.ContractError, match="problem and rewrite"):
        docs.validate({"docs": [item(problem="")]}, Path())


def test_one_list_is_posted_and_never_edited_or_repeated(world: Bench) -> None:
    agent = Agent([[FOUND, dict(FOUND, quote="invented")]])
    check(world, agent, [review(world)])
    assert [s[1]["body"] for s in world.github.sent] == [POSTED]
    assert stored(world)["refused"][0]["reason"] == "the quote is not in that doc block"
    assert len(agent.blocks) == 2
    check(world, agent, [review(world)])
    check(world, agent, [review(world, "c" * 40)])
    assert (agent.calls, len(world.github.sent), world.github.edited) == (1, 1, [])


def test_a_block_shown_on_one_pull_request_of_a_stack_is_not_offered_on_the_next(
    world: Bench,
) -> None:
    agent = Agent([[FOUND], []])
    check(world, agent, [review(world, number=5)])
    check(world, agent, [review(world, number=6)])
    assert [b["line"] for b in agent.blocks] == [5]
    assert stored(world, 6)["repeated"] == 1


def test_a_pull_request_is_shown_at_most_max_items(world: Bench) -> None:
    second = dict(FOUND, line=5, quote="Store `message` in the next mailbox.", rewrite="x")
    check(world, Agent([[FOUND, second]]), [review(world)], max_items=1)
    assert stored(world)["refused"][0]["reason"] == "past the most a pull request is shown"
    assert len(stored(world)["items"]) == 1


def test_nothing_is_sent_by_a_dry_run_or_with_nothing_to_report(world: Bench) -> None:
    check(world, Agent([[FOUND]]), [review(world)], Mode.DRY)
    check(world, Agent([[]]), [review(world, number=6)])
    assert world.github.sent == []
    assert stored(world)["body"] == POSTED and stored(world, 6)["body"] is None


def test_off_by_default() -> None:
    assert SETTINGS.docs.run is config.Running.OFF


def test_no_list_goes_to_a_pull_request_that_moved(world: Bench) -> None:
    pr = review(world)
    world.github.head = "f" * 40
    check(world, Agent([[FOUND]]), [pr])
    assert world.github.sent == [] and "sending" not in stored(world)
