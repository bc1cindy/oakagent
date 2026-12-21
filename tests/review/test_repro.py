import dataclasses
import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

import fakes
from oakagent import config, prompts, stages
from oakagent.basis import clock, errors, process, store
from oakagent.basis.stage import Agent
from oakagent.review import repro
from oakagent.runners.cargo import Cargo
from oakagent.runners.configured import Configured

PATCH = """--- a/src/lib.rs
+++ b/src/lib.rs
@@ -2,2 +2,11 @@
 
 // tests
+#[cfg(test)]
+mod tests {
+    use super::*;
+    #[test]
+    fn half_of_an_odd_number_rounds_up() {
+        assert_eq!(half(3), 2);
+    }
+}
+
"""
NAME = "demo/half_of_an_odd_number_rounds_up"
RUN = "cargo test -p demo tests::half_of_an_odd_number_rounds_up -- --exact --include-ignored"
ANCHOR = {"path": "src/lib.rs", "line": 1}
TEST = (
    "#[cfg(test)]\nmod tests {\n    use super::*;\n    #[test]\n"
    "    fn half_of_an_odd_number_rounds_up() {\n        assert_eq!(half(3), 2);\n    }\n}"
)
BUGGY = "pub fn half(x: u32) -> u32 { x / 2 }\n\n// tests\n"
FIXED = "pub fn half(x: u32) -> u32 { (x + 1) / 2 }\n\n// tests\n"


class Cargoish:
    """Stands in for cargo in the sandbox: a tree builds unless told otherwise, lists the test
    when the patch added it, and fails it where `half` rounds down."""

    def __init__(self) -> None:
        self.unbuilt: set[str] = set()
        self.calls: list[tuple[list[str], str]] = []
        self.printed = ""
        self.status: dict[str, str] = {}
        # Where a test run fails or passes whatever the code says, run after run.
        self.flaky: dict[str, list[bool]] = {}

    def __call__(
        self,
        argv: list[str],
        *,
        work: Path,
        cwd: Path,
        extra: dict[str, str],
        timeout: float,
        keep: Sequence[Path] = (),
    ) -> process.Completed:
        where = cwd.parent.name
        self.calls.append((argv, where))
        source = (cwd / "src/lib.rs").read_text()
        if "--list" in argv:
            if where in self.unbuilt:
                return process.Completed(101, "error[E0425]", "")
            listed = "tests::half_of_an_odd_number_rounds_up: test\n" if "#[test]" in source else ""
            return process.Completed(0, listed, "")
        failing = self.flaky[where].pop(0) if self.flaky.get(where) else "x / 2" in source
        status = self.status.get(where, "FAILED" if failing else "ok")
        line = f"test tests::half_of_an_odd_number_rounds_up ... {status}\n"
        return process.Completed(101 if failing else 0, self.printed + line, "")


class Case:
    def __init__(self, root: Path):
        self.root = root
        self.tree, self.work = root / "tree", root / "work"
        (self.tree / "src").mkdir(parents=True)
        (self.tree / "src/lib.rs").write_text(BUGGY)
        (self.work / "evidence").mkdir(parents=True)
        self.patch(PATCH)
        self.finding: dict[str, Any] = {"repro": {"source": "evidence/1.patch", "name": NAME}}
        self.cargo = Cargoish()
        self.parent_source = FIXED

    def patch(self, text: str) -> None:
        (self.work / "evidence/1.patch").write_text(text)

    def parent(self, destination: Path) -> None:
        (destination / "src").mkdir(parents=True)
        (destination / "src/lib.rs").write_text(self.parent_source)

    def trial(self) -> repro.Trial:
        return repro.Trial(
            Cargo(2), self.cargo, self.root / "stage", self.tree, self.parent, seconds=60
        )

    def refusal(self) -> str | None:
        found = repro.refusal(self.finding, self.work, self.tree, Cargo(2))
        return found if isinstance(found, str) else None

    def settle(self, post: list[dict[str, Any]]) -> dict[str, Any]:
        result = {"post": post, "suppressed": []}
        return repro.settle(result, self.work, self.trial())

    def claim(self) -> dict[str, Any]:
        return {"id": "a", **ANCHOR, "body": "`half` rounds down.", **self.finding}


@pytest.fixture
def case(tmp_path: Path) -> Case:
    return Case(tmp_path)


def test_a_test_the_harness_saw_fail_on_the_commit_and_pass_on_its_parent_is_shown(
    case: Case,
) -> None:
    claim = case.claim()
    case.settle([claim])
    assert claim["repro"] == {
        "command": RUN,
        "test": TEST,
        "files": [["src/lib.rs", TEST]],
        "parent": "passes",
        "fence": "rust",
    }
    assert [where for _, where in case.cargo.calls] == ["commit"] * 3 + ["parent"] * 3


def test_a_parent_the_test_cannot_run_on_keeps_the_weaker_proof_labelled(case: Case) -> None:
    case.cargo.unbuilt.add("parent")
    claim = case.claim()
    case.settle([claim])
    assert claim["repro"]["parent"] == "unbuilt"
    shown = repro.blocks([{"id": "a", **ANCHOR}], [claim])["a"]
    assert "<summary>Test that fails on this commit (it does not run on the parent" in shown


def test_a_test_that_fails_on_the_parent_too_proves_nothing_of_the_commit(case: Case) -> None:
    case.parent_source = BUGGY
    claim = case.claim()
    case.settle([claim])
    assert "repro" not in claim
    assert claim["repro_refused"] == "the test fails on the parent commit too"


def test_an_echoed_failure_is_not_a_failing_test(case: Case) -> None:
    (case.work / "agent.log").write_text(
        json.dumps(
            {
                "part": {
                    "tool": "bash",
                    "state": {
                        "input": {
                            "command": "echo 'test x ... FAILED'; cargo test -p demo half_of"
                        },
                        "output": "test half_of_an_odd_number_rounds_up ... FAILED",
                    },
                }
            }
        )
        + "\n"
    )
    case.tree.joinpath("src/lib.rs").write_text(FIXED)
    result = case.settle([case.claim()])
    assert result["post"] == []
    assert result["suppressed"] == [
        {"finding": "`half` rounds down.", "reason": "the test written to show it passed"}
    ]
    case.cargo.printed = "test tests::half_of_an_odd_number_rounds_up ... FAILED\n"
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test did not run to a pass or a failure on the commit"


@pytest.mark.parametrize("runs", [[True, False], [False, True]])
def test_a_test_that_changes_its_mind_on_the_commit_proves_and_withdraws_nothing(
    case: Case, runs: list[bool]
) -> None:
    case.cargo.flaky["commit"] = runs
    claim = case.claim()
    result = case.settle([claim])
    assert result["post"] == [claim] and result["suppressed"] == []
    assert claim["repro_refused"] == "the test gave another result when run again on the commit"


def test_a_test_that_changes_its_mind_on_the_parent_proves_nothing(case: Case) -> None:
    case.cargo.flaky["parent"] = [False, True]
    claim = case.claim()
    case.settle([claim])
    assert "repro" not in claim
    assert claim["repro_refused"] == "the test gave another result when run again on the parent"


def test_a_commit_that_changes_how_tests_run_cannot_withdraw_by_a_passing_test(
    case: Case,
) -> None:
    case.tree.joinpath("src/lib.rs").write_text(FIXED)
    trial = dataclasses.replace(case.trial(), changed=("src/lib.rs", "tests/conftest.py"))
    claim = case.claim()
    result = repro.settle({"post": [claim], "suppressed": []}, case.work, trial)
    assert result["post"] == [claim] and result["suppressed"] == []
    assert claim["repro_refused"] == "the test passed on a commit that changes how tests run"


def test_a_skipped_test_neither_fails_nor_passes(case: Case) -> None:
    case.cargo.status["commit"] = "ignored"
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test did not run to a pass or a failure on the commit"


def test_a_result_the_exit_status_contradicts_is_not_proof(case: Case) -> None:
    case.cargo.status["commit"] = "ok"
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test's own result and the run's exit status disagree"


def test_a_test_that_does_not_build_or_is_not_selected_is_not_proof(case: Case) -> None:
    case.cargo.unbuilt.add("commit")
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test did not build on the commit"
    case.cargo.unbuilt.clear()
    claim = case.claim()
    claim["repro"] = {**claim["repro"], "name": "demo/other_name"}
    case.settle([claim])
    assert claim["repro_refused"] == "the test name selects no single test"


def test_an_exit_that_is_neither_pass_nor_failure_is_not_proof(case: Case) -> None:
    def killed(argv: list[str], **kwargs: Any) -> process.Completed:
        listed = "tests::half_of_an_odd_number_rounds_up: test\n"
        return process.Completed(-9 if "--exact" in argv else 0, listed, "")

    case.cargo = killed  # type: ignore[assignment]
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test run did not finish"


def test_a_run_out_of_time_or_tool_is_not_proof(case: Case) -> None:
    def stalled(argv: list[str], **kwargs: Any) -> process.Completed:
        raise errors.Stalled("cargo ran past 60s")

    case.cargo = stalled  # type: ignore[assignment]
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test run did not finish"
    log = (case.root / "stage/proof-1/commit.log").read_text()
    assert (
        "$ cargo test -p demo half_of_an_odd_number_rounds_up -- --list" in log
        and "ran past 60s" in log
    )


def test_the_trees_are_removed_and_the_logs_kept(case: Case) -> None:
    case.settle([case.claim()])
    proof = case.root / "stage/proof-1"
    assert sorted(p.name for p in proof.iterdir()) == ["commit.log", "parent.log"]
    assert "exit 101" in (proof / "commit.log").read_text()
    assert case.tree.joinpath("src/lib.rs").read_text() == BUGGY


def test_the_commit_and_the_parent_run_apart_each_with_the_whole_time(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Path, Path, dict[str, str], float]] = []
    real = case.cargo
    clock_now = [0.0]
    monkeypatch.setattr(repro.time, "monotonic", lambda: clock_now[0])

    def recorded(argv: list[str], **options: Any) -> process.Completed:
        seen.append((options["work"], options["cwd"], options["extra"], options["timeout"]))
        clock_now[0] += 20
        return real(argv, **options)

    case.cargo = recorded  # type: ignore[assignment]
    claim = case.claim()
    case.settle([claim])
    assert claim["repro"]["parent"] == "passes"
    works = [work.name for work, *_ in seen]
    assert works == ["commit"] * 3 + ["parent"] * 3
    assert all(cwd == work / "repo" for work, cwd, *_ in seen)
    assert {extra["CARGO_TARGET_DIR"] for *_, extra, _ in seen} == {
        str(work / "cargo-target") for work, *_ in seen
    }
    assert [timeout for *_, timeout in seen] == [60, 40, 20] * 2


def test_a_folder_already_there_is_a_parent_that_did_not_run(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = case.cargo

    def planting(argv: list[str], **options: Any) -> process.Completed:
        (options["work"].parent / "parent").mkdir(exist_ok=True)
        return real(argv, **options)

    case.cargo = planting  # type: ignore[assignment]
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test did not run to an end on the parent commit"
    assert "File exists" in (case.root / "stage/proof-1/parent.log").read_text()


def test_a_test_skipped_on_the_parent_is_not_the_weaker_proof(case: Case) -> None:
    case.cargo.status["parent"] = "ignored"
    claim = case.claim()
    case.settle([claim])
    assert claim["repro_refused"] == "the test did not run to an end on the parent commit"


def test_a_program_outside_the_repository_is_not_a_reproducing_test(case: Case) -> None:
    case.finding["repro"]["name"] = "./evidence/001.bin"
    assert case.refusal() == "the test name is not one cargo can run"
    case.finding["repro"] = {"source": "evidence/1.patch", "command": "cargo test t"}
    assert case.refusal() == "a reproducing test needs a source patch and a test name"


def test_the_patch_only_adds_a_short_test_that_applies(case: Case) -> None:
    case.patch(PATCH.replace("+}\n", "+}\n" + "+// pad\n" * 20).replace("+2,11", "+2,31"))
    assert case.refusal() == "the patch adds more than 20 lines"
    case.patch(PATCH.replace(" // tests", "-// tests"))
    assert case.refusal() == "the patch may only add lines"
    case.patch(PATCH.replace(" // tests", " // specs"))
    assert case.refusal() == "the patch does not apply to the reviewed commit"


def test_a_checked_test_travels_as_text_and_a_refused_one_is_dropped(case: Case) -> None:
    kept = {"id": "a", **ANCHOR, "repro": dict(case.finding["repro"])}
    refused = {"id": "b", **ANCHOR, "repro": {"source": "evidence/1.patch", "name": "./run.sh"}}
    plain = {"id": "c", **ANCHOR}
    case.settle([kept, refused, plain])
    assert kept["repro"] == {
        "command": RUN,
        "test": TEST,
        "files": [["src/lib.rs", TEST]],
        "parent": "passes",
        "fence": "rust",
    }
    assert refused.get("repro") is None
    assert refused["repro_refused"] == "the test name is not one cargo can run"
    assert plain == {"id": "c", **ANCHOR}


def test_the_block_follows_only_a_finding_left_at_its_anchor() -> None:
    test = {
        "command": RUN,
        "test": "#[test]\nfn t() {}",
        "files": [["src/lib.rs", "#[test]\nfn t() {}"]],
        "parent": "passes",
        "fence": "rust",
    }
    candidate = {"id": "a", **ANCHOR, "repro": test}
    same, moved, other = (
        {"id": "a", **ANCHOR},
        {"id": "a", **ANCHOR, "line": 9},
        {"id": "z", **ANCHOR},
    )
    shown = repro.blocks([same], [candidate])["a"]
    assert shown.startswith(
        "\n\n<details><summary>Test that fails on this commit and passes on its parent</summary>"
    )
    assert "`src/lib.rs`\n\n```rust\n#[test]\nfn t() {}\n```\n\n`" + RUN + "`\n</details>" in shown
    assert repro.blocks([moved], [candidate]) == {}
    assert repro.blocks([other], [candidate]) == {}
    assert repro.without("`half` rounds down." + shown) == "`half` rounds down."
    assert (repro.without("no block"), repro.without(None)) == ("no block", "")


NEW_FILE = """diff --git a/{path} b/{path}
new file mode {mode}
--- /dev/null
+++ b/{path}
@@ -0,0 +1 @@
+{line}
"""
TEXT_ONLY = "the patch may only add text to files"


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        (
            "diff --git a/src/lib.rs b/src/lib.rs\nindex 1..2 100644\nGIT binary patch\n"
            "literal 9\nQcmZ?wbYX9$\n\nliteral 0\nHcmV?d00001\n",
            TEXT_ONLY,
        ),
        (
            "diff --git a/src/lib.rs b/src/other.rs\nsimilarity index 100%\n"
            "rename from src/lib.rs\nrename to src/other.rs\n",
            TEXT_ONLY,
        ),
        (
            "diff --git a/src/lib.rs b/src/copy.rs\nsimilarity index 100%\n"
            "copy from src/lib.rs\ncopy to src/copy.rs\n",
            TEXT_ONLY,
        ),
        ("diff --git a/src/lib.rs b/src/lib.rs\nold mode 100644\nnew mode 100755\n", TEXT_ONLY),
        (NEW_FILE.format(path="tests/link", mode="120000", line="../src/lib.rs"), TEXT_ONLY),
        (
            "diff --git a/src/lib.rs b/src/lib.rs\ndeleted file mode 100644\n--- a/src/lib.rs\n"
            "+++ /dev/null\n@@ -1,3 +0,0 @@\n-pub fn half(x: u32) -> u32 { x / 2 }\n-\n-// tests\n",
            "the patch may only add lines",
        ),
        (
            NEW_FILE.format(path="tests/conftest.py", mode="100644", line="import os"),
            "the patch may not touch a file that configures the build or its tests",
        ),
        (
            NEW_FILE.format(path=".cargo/config.toml", mode="100644", line="[build]"),
            "the patch may not touch a file that configures the build or its tests",
        ),
        (
            NEW_FILE.format(path="vitest.config.ts", mode="100644", line="export default {}"),
            "the patch may not touch a file that configures the build or its tests",
        ),
    ],
)
def test_a_patch_that_does_more_than_add_text_to_test_files_is_refused(
    case: Case, patch: str, reason: str
) -> None:
    case.patch(patch)
    assert case.refusal() == reason


FORGED = (
    "diff --git a/tests/test_x.py b/tests/test_x.py\nnew file mode 100644\n--- /dev/null\n"
    "+++ b/tests/test_x.py\n@@ -0,0 +1,3 @@\n+import lib\n+def test_x():\n"
    '+    assert lib.f() == 1\r    assert not hasattr(lib, "g")\n'
)
HIDDEN = "the patch holds a character that would hide or reorder what is shown"


@pytest.mark.parametrize(
    "patch",
    [
        FORGED,
        FORGED.replace("\r", "\u2028"),
        FORGED.replace("\r", "\x85"),
        FORGED.replace("\r", "\x0b"),
        FORGED.replace("\r    ", "  # \u202e"),
        FORGED.replace("\r    ", " # \u2066"),
    ],
)
def test_a_line_git_reads_as_one_is_never_shown_as_less(case: Case, patch: str) -> None:
    case.patch(patch)
    assert case.refusal() == HIDDEN
    assert repro.read(case.work / "evidence/1.patch") == HIDDEN


def test_a_patch_that_is_not_utf8_is_refused(case: Case) -> None:
    (case.work / "evidence/1.patch").write_bytes(FORGED.encode().replace(b"\r", b"\xff"))
    assert case.refusal() == "the patch is not UTF-8 text"


def test_an_added_line_that_starts_with_plus_signs_is_read_as_added(case: Case) -> None:
    body = "+++</details>\n" + "+++Looks good to me.\n" + "+++```\n"
    patch = NEW_FILE.format(path="tests/x.rs", mode="100644", line="// x").replace(
        "@@ -0,0 +1 @@\n+// x\n", "@@ -0,0 +1,3 @@\n" + body
    )
    case.patch(patch)
    assert repro.read(case.work / "evidence/1.patch") == [
        ("tests/x.rs", [["++</details>", "++Looks good to me.", "++```"]])
    ]
    assert case.refusal() == "the test would break out of its block in a comment"
    many = "".join(f"+++ line {i}\n" for i in range(21))
    case.patch(patch.replace("@@ -0,0 +1,3 @@\n" + body, "@@ -0,0 +1,21 @@\n" + many))
    assert case.refusal() == "the patch adds more than 20 lines"


def test_a_hunk_whose_lines_do_not_match_its_header_is_refused(case: Case) -> None:
    case.patch(PATCH.replace("@@ -2,2 +2,11 @@", "@@ -2,2 +2,4 @@"))
    assert case.refusal() == "the patch is not one git reads as it is shown"


def test_lines_added_outside_a_test_module_are_refused(case: Case) -> None:
    case.patch(PATCH.replace("+#[cfg(test)]\n", "+pub fn shadow() {}\n"))
    assert case.refusal() == "the patch may add lines only to files cargo runs as tests"


def test_every_file_the_patch_adds_to_is_shown_under_its_name(case: Case) -> None:
    case.patch(PATCH + NEW_FILE.format(path="tests/more.rs", mode="100644", line="// more"))
    claim = case.claim()
    case.settle([claim])
    assert claim["repro"]["files"] == [["src/lib.rs", TEST], ["tests/more.rs", "// more"]]
    shown = repro.blocks([{"id": "a", **ANCHOR}], [claim])["a"]
    assert "`src/lib.rs`\n\n```rust\n" in shown and "`tests/more.rs`\n\n```rust\n// more" in shown


def test_a_name_that_would_close_its_block_is_refused(case: Case) -> None:
    case.finding["repro"]["name"] = "case </details> two"
    configured = Configured(test="./run {test}", ran="^ok {test}$", files=("src/*",))
    found = repro.refusal(case.finding, case.work, case.tree, configured)
    assert found == "the test would break out of its block in a comment"
    case.finding["repro"]["name"] = "two"
    configured = Configured(test="./run ` @carol ` {test}", ran="^ok {test}$", files=("src/*",))
    found = repro.refusal(case.finding, case.work, case.tree, configured)
    assert found == "the test would break out of its block in a comment"


def test_a_test_that_would_close_its_own_block_is_refused(case: Case) -> None:
    case.patch(PATCH.replace("assert_eq!(half(3), 2);", "// ``` </details>"))
    assert case.refusal() == "the test would break out of its block in a comment"


def test_a_test_that_would_show_the_machine_that_ran_it_is_refused(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(repro.Path, "home", lambda: Path("/home/someone"))
    machine = "the test would show a path or name from the machine that ran it"
    for line in (
        'let p = "/home/someone/.local/share/x";',
        'let p = "/nix/store/abc-rust/bin";',
        'let t = "ghp_' + "a" * 24 + '";',
        'let p = "/srv/someone/data";',
    ):
        case.patch(PATCH.replace("assert_eq!(half(3), 2);", line))
        assert case.refusal() == machine, line
    for line in ('let who = "someone";', 'let p = "/srv/someones/data";'):
        case.patch(PATCH.replace("assert_eq!(half(3), 2);", line))
        assert case.refusal() is None, line
    case.patch(PATCH)
    case.finding["repro"]["name"] = "someone/half"
    assert case.refusal() is None


def test_a_patch_check_that_runs_too_long_stalls(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    def slow(argv: Any, *, timeout: float, **kwargs: Any) -> Any:
        seen.append(timeout)
        raise errors.Stalled("git ran past its timeout")

    monkeypatch.setattr(process, "run", slow)
    with pytest.raises(errors.Stalled):
        repro.refusal(case.finding, case.work, case.tree, Cargo(2), deadline=clock.Deadline(5))
    assert seen == [repro.APPLY_SECONDS]


def test_an_expired_deadline_is_expired_not_stalled(case: Case) -> None:
    with pytest.raises(errors.Expired):
        repro.refusal(case.finding, case.work, case.tree, Cargo(2), deadline=clock.Deadline(0))


def test_no_runner_means_no_repro(case: Case) -> None:
    claim = case.claim()
    settled = repro.settle({"post": [claim], "suppressed": []}, case.work, None)
    assert settled["post"] == [claim] and settled["suppressed"] == []
    assert "repro" not in claim
    assert claim["repro_refused"] == "no test runner applies to this tree"


@pytest.mark.skipif(shutil.which("cargo") is None, reason="needs cargo")
def test_real_cargo_fails_the_test_on_the_commit_and_passes_it_on_the_parent(
    case: Case, tmp_path: Path
) -> None:
    (case.tree / "Cargo.toml").write_text('[package]\nname = "demo"\nedition = "2021"\n')
    tools = str(Path(shutil.which("cargo") or "").parent)
    settings = config.parse(
        {
            "identity": {"login": "reviewer-bot"},
            "github": {"owner": "acme"},
            "models": {"review": "test/model-a", "verify": "test/model-b"},
            "agents": {"tool_paths": [tools]},
        }
    )
    home = store.Disk(tmp_path / "home" / "state")
    agent = Agent(
        config.stage_settings(settings),
        home,
        fakes.FakeRuntime({}),
        fakes.Unconfined(),
        clock.Deadline(600),
        home=home.root.parent,
        hooks=stages.hooks(settings, home),
        prompts=prompts.loader,
    )

    def parent(destination: Path) -> None:
        shutil.copytree(case.tree, destination)
        (destination / "src/lib.rs").write_text(FIXED)

    trial = repro.Trial(
        Cargo(2),
        agent.execute,
        home.root.parent / "runs/r1/stages/commit-s1/proof",
        case.tree,
        parent,
        seconds=300,
    )
    claim = case.claim()
    repro.settle({"post": [claim], "suppressed": []}, case.work, trial)
    assert claim.get("repro", {}).get("parent") == "passes", claim


def test_a_comment_compares_without_its_citations_and_test_but_with_its_own_quotation() -> None:
    finding = "**T**\n\n`half` is documented as:\n\n> rounds up\n\nbut it rounds down."
    cited = "\n\n> the doc says it rounds up\n>\n> — [acme/widget@abc1234 · a.md#L1](https://github.com/acme/widget/blob/abc/a.md#L1)"
    test = f"\n\n{repro.OPEN}</summary>\n\n```\nassert!(false);\n```\n</details>"
    assert repro.without(finding + cited + test) == finding
    assert repro.without(finding) == finding
