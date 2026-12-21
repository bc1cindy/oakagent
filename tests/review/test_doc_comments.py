import io
import json
import time
from pathlib import Path

import pytest

from oakagent import cli
from oakagent.basis import disk
from oakagent.review import doc_comments


def diff(*added: str, path: str = "src/framed.rs") -> str:
    body = "\n".join("+" + line for line in added)
    head = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    return f"{head}@@ -0,0 +1,{len(added)} @@\n{body}\n"


def rules(text: str) -> list[str]:
    return [f["rule"] for f in doc_comments.analyze(text)]


def test_riddle_and_noun_summary_on_a_function() -> None:
    found = rules(
        diff(
            "impl Channel {",
            "    /// What earlier reads brought and was not yet received.",
            "    pub fn queue(&mut self, limit: usize) {}",
            "}",
        )
    )
    assert {"summary-noun-phrase", "riddle-phrasing"} <= set(found)


def test_a_noun_summary_is_allowed_on_getters_lemmas_predicates_and_private_functions() -> None:
    found = rules(
        diff(
            "/// The global fields.",
            "pub fn global(&self) -> &Global {}",
            "/// A duplicate-free sequence has as many distinct elements as entries.",
            "pub proof fn lemma_unique_len(s: Seq<u8>) {}",
            "/// Every element of `a` is in `b`.",
            "pub fn subset(a: Seq<u8>, b: Seq<u8>) -> bool {}",
            "/// An output with every field set.",
            "fn populated_output() -> Output {}",
        )
    )
    assert found == []


def test_a_riddle_that_answers_itself_or_a_where_clause_is_not_one() -> None:
    found = rules(
        diff(
            "/// What the payments take out of the wallet: the value of the coins spent.",
            "pub struct Cost;",
            "/// Where possible, the cached value is returned.",
            "pub struct Cache;",
            "/// Whoever knows it can occupy the mailbox.",
            "pub struct Secret;",
        )
    )
    assert found == []


def test_a_where_riddle_and_a_riddle_in_a_test() -> None:
    assert rules(diff("/// Where the service is mounted.", 'pub const PREFIX: &str = "/p";')) == [
        "riddle-phrasing"
    ]
    found = rules(
        diff(
            "#[cfg(test)]",
            "mod tests {",
            "    /// What a sort mode does with a batch.",
            "    enum Outcome {}",
            "    /// Each row, then what the modes do with it.",
            "    fn rows() {}",
            "}",
        )
    )
    assert found == ["riddle-phrasing"]


def test_fused_relative_what() -> None:
    found = rules(
        diff(
            "    /// Queue what the first `len` bytes of `read` complete.",
            "    fn parse(&mut self, len: usize) {}",
        )
    )
    assert found == ["fused-what"]


def test_public_result_without_failure_contract() -> None:
    found = rules(
        diff(
            "/// Sends `message` as one record.",
            "pub async fn send(&mut self, message: Message) -> Result<(), SendError> {}",
        )
    )
    assert found == ["failure-undocumented"]


def test_a_failure_the_doc_or_the_verb_states_is_documented() -> None:
    found = rules(
        diff(
            "/// Collect keys into a set.",
            "///",
            "/// Returns [`DuplicateKey`] for the first key that repeats.",
            "pub fn try_from_keys(k: Vec<Key>) -> Result<Self, DuplicateKey> {}",
            "/// Parse a padded request.",
            "pub fn decode_request(p: &[u8]) -> Result<Request, Error> {}",
        )
    )
    assert found == []


def test_a_state_that_no_longer_holds_is_not_narration() -> None:
    assert (
        rules(diff("/// Mark the set as no longer modifiable.", "pub fn freeze(self) -> Self {}"))
        == []
    )


def test_change_narration() -> None:
    found = rules(
        diff("/// Returns the address, which is now cached.", "pub fn addr(&self) -> &Addr {}")
    )
    assert found == ["change-narration"]


def test_unbackticked_identifier() -> None:
    assert rules(diff("/// Parses bytes for read_record to return.", "fn read_record() {}")) == [
        "backtick-identifier"
    ]
    assert rules(diff("/// Reads a Batch with no items.", "pub struct Batch;")) == [
        "backtick-identifier"
    ]


def test_a_type_named_in_prose_needs_no_backticks() -> None:
    found = rules(
        diff(
            "//! The Sorter role: orders the inputs and outputs.",
            "pub struct Sorter;",
            "/// An Oblivious Gateway Resource with one key configuration.",
            "pub struct Gateway;",
        )
    )
    assert found == []


def test_a_maintainer_s_rewrites_pass() -> None:
    assert (
        rules(
            diff(
                "    /// Parses the first `len` bytes of `read` into `received`.",
                "    fn parse(&mut self, len: usize) {}",
                "",
                "    /// Cancel safe. The read is the only await, and its bytes are parsed",
                "    /// before the next read. So dropping the future, as `select!` does, loses",
                "    /// no bytes.",
                "    async fn recv(&mut self) -> Result<T, Self::RecvError> {}",
                "",
                "/// Why `recv` failed. Every later `recv` fails with [`RecvError::Closed`].",
                "pub enum RecvError {",
                "    /// Reading from the stream failed.",
                "    Io(io::Error),",
                "}",
            )
        )
        == []
    )


def test_noun_summary_on_types_and_fields_is_allowed() -> None:
    assert (
        rules(diff("/// A message's type and payload.", "pub type Message = (u64, Vec<u8>);")) == []
    )


def test_only_added_lines_count() -> None:
    text = (
        "diff --git a/src/a.rs b/src/a.rs\n--- a/src/a.rs\n+++ b/src/a.rs\n@@ -1,2 +1,3 @@\n"
        "     /// What earlier reads brought.\n     fn queue() {}\n+fn other() {}\n"
    )
    assert rules(text) == []


def test_files_in_a_language_without_rules_are_ignored() -> None:
    assert rules(diff("/// What it does.", "fn f() {}", path="notes.md")) == []


def test_tests_may_use_noun_summaries() -> None:
    found = rules(
        diff(
            "#[cfg(test)]",
            "mod tests {",
            "    /// A channel, and the stream end the test writes to.",
            "    fn reading() {}",
            "}",
        )
    )
    assert found == []


def test_record_writes_the_findings_beside_the_run(tmp_path: Path) -> None:
    found = doc_comments.record(tmp_path, diff("/// What it brings.", "fn bring() {}"))
    assert disk.read(tmp_path / doc_comments.DOCUMENT) == found
    assert "riddle-phrasing" in [f["rule"] for f in found]


def test_a_broken_check_is_recorded_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(patch: str) -> list[dict[str, str]]:
        raise ValueError("bad")

    monkeypatch.setattr(doc_comments, "analyze", broken)
    assert doc_comments.record(tmp_path, "")[0]["rule"] == "check-error"
    assert disk.read(tmp_path / doc_comments.DOCUMENT)[0]["detail"] == "ValueError('bad')"


def test_the_command_exits_1_on_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    patch = tmp_path / "change.patch"
    patch.write_text(diff("/// What it brings.", "pub fn bring(x: u8) {}"))
    monkeypatch.setenv("HOME", str(tmp_path / "nowhere"))
    assert cli.main(["doc-comments", str(patch)]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("summary-noun-phrase") and out[-1] == "-- 2 findings"
    assert cli.main(["doc-comments", str(patch), "--json"]) == 1
    assert [f["rule"] for f in json.loads(capsys.readouterr().out)] == [
        "summary-noun-phrase",
        "riddle-phrasing",
    ]


def test_the_command_reads_stdin_and_exits_0_when_clean(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(diff("/// Brings it.", "fn bring() {}")))
    assert cli.main(["doc-comments", "-"]) == 0
    assert capsys.readouterr().out == "-- 0 findings\n"


@pytest.mark.parametrize("word", ["[", "[a](", "`", "a_b ", "a."])
def test_a_long_doc_line_is_read_in_time_linear_in_its_length(word: str) -> None:
    began = time.process_time()
    doc_comments.analyze(diff("/// " + word * (150_000 // len(word)), "pub fn a_c() {}"))
    assert time.process_time() - began < 10


def test_many_documented_items_are_read_at_once() -> None:
    lines = [line for n in range(8_000) for line in ("/// Returns it.", f"fn f_{n}() {{}}")]
    began = time.process_time()
    assert doc_comments.analyze(diff(*lines)) == []
    assert time.process_time() - began < 20
