import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

import fakes
from oakagent import config, prompts, runners, stages
from oakagent.basis import clock, errors, store
from oakagent.basis.stage import Agent
from oakagent.review import repro
from oakagent.runners import go
from oakagent.runners.cargo import Cargo
from oakagent.runners.go import Go
from oakagent.runners.javascript import JavaScript, assertions
from oakagent.runners.pytest import Pytest

MINIMAL = {
    "identity": {"login": "reviewer-bot"},
    "github": {"owner": "acme"},
    "models": {"review": "test/model-a", "verify": "test/model-b"},
}


def tree(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def test_cargo_applies_to_a_tree_with_a_manifest(tmp_path: Path) -> None:
    assert not Cargo(2).applies(tmp_path)
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    assert Cargo(2).applies(tmp_path)


def test_cargo_keeps_its_builds_in_the_work_directory(tmp_path: Path) -> None:
    runner = Cargo(3)
    assert runner.env(tmp_path) == {
        "CARGO_TARGET_DIR": str(tmp_path / "cargo-target"),
        "CARGO_BUILD_JOBS": "3",
    }
    assert Cargo(0).env(tmp_path)["CARGO_BUILD_JOBS"] == "1"


def test_cargo_runs_one_test_by_its_full_path_in_the_package_named(tmp_path: Path) -> None:
    plan = Cargo(1).plan(tmp_path, "demo/half_rounds_up")
    assert plan is not None and plan.fence == "rust" and plan.failed == {101}
    assert plan.listing == ("cargo", "test", "-p", "demo", "half_rounds_up", "--", "--list")
    listed = "tests::half_rounds_up: test\ntests::half_rounds_up_too: test\n"
    assert plan.pick(listed) == "tests::half_rounds_up"
    assert plan.pick(listed + "other::half_rounds_up: test\n") is None
    assert plan.run("tests::half_rounds_up") == [
        *("cargo", "test", "-p", "demo", "tests::half_rounds_up", "--", "--exact"),
        "--include-ignored",
    ]
    assert Cargo(1).plan(tmp_path, "tests::r#type") is not None
    for name in ("cargo test -p demo t", "demo/a b", "-p", "a/b/c", "", "-p/t"):
        assert Cargo(1).plan(tmp_path, name) is None, name


def test_cargo_runs_through_nextest_where_the_project_configures_it(tmp_path: Path) -> None:
    tree(tmp_path, {".config/nextest.toml": ""})
    plan = Cargo(1).plan(tmp_path, "tests::t")
    assert plan is not None and plan.failed == {100}
    assert plan.steps == (("cargo", "nextest", "--version"),)
    assert plan.run("tests::t")[:3] == ["cargo", "nextest", "run"]
    assert "--run-ignored" in plan.run("tests::t")


def test_cargo_reads_the_one_test_s_own_line(tmp_path: Path) -> None:
    result = Cargo(1).plan(tmp_path, "t").result  # type: ignore[union-attr]
    line = "test tests::t ... {}\n"
    assert result("tests::t", 101, line.format("FAILED"), tmp_path) is False
    assert result("tests::t", 0, "running 1 test\n" + line.format("ok"), tmp_path) is True
    assert result("tests::t", 0, line.format("ignored"), tmp_path) is None
    assert result("tests::t", 0, line.format("ok") + line.format("FAILED"), tmp_path) is None
    assert result("tests::t", 0, "test tests::tt ... ok\n", tmp_path) is None


def test_nextest_reads_every_status_of_the_one_test(tmp_path: Path) -> None:
    tree(tmp_path, {".config/nextest.toml": ""})
    result = Cargo(1).plan(tmp_path, "t").result  # type: ignore[union-attr]
    row = "{:>12} [   0.010s] (1/1) demo tests::t\n"
    assert result("tests::t", 0, row.format("PASS"), tmp_path) is True
    assert result("tests::t", 100, row.format("FAIL") + row.format("FAIL"), tmp_path) is False
    assert result("tests::t", 100, row.format("SIGSEGV"), tmp_path) is False
    assert result("tests::t", 100, row.format("TIMEOUT"), tmp_path) is None
    assert result("tests::t", 0, row.format("SKIP"), tmp_path) is None
    assert result("tests::t", 0, row.format("SLOW") + row.format("PASS"), tmp_path) is True
    assert result("tests::t", 0, row.format("FAIL") + row.format("PASS"), tmp_path) is None


def test_go_runs_one_test_function_of_one_package(tmp_path: Path) -> None:
    assert not Go().applies(tmp_path)
    tree(tmp_path, {"go.mod": "module example.com/demo\n"})
    assert Go().applies(tmp_path)
    plan = Go().plan(tmp_path, "internal/calc/TestHalf")
    assert plan is not None and plan.fence == "go"
    assert plan.listing == ("go", "test", "-list", "^TestHalf$", "./internal/calc")
    assert plan.pick("TestHalf\nok  \texample.com/demo/internal/calc\t0.1s\n") == "TestHalf"
    assert plan.pick("TestHalfway\nok\n") is None
    assert plan.run("TestHalf") == [
        *("go", "test", "-json", "-count=1", "-timeout=0", "-run", "^TestHalf$", "./internal/calc")
    ]
    event = '{{"Action": "{}", "Test": "{}"}}\n'
    assert plan.result("TestHalf", 1, event.format("fail", "TestHalf"), tmp_path) is False
    assert plan.result("TestHalf", 0, event.format("pass", "TestHalf"), tmp_path) is True
    assert plan.result("TestHalf", 0, event.format("skip", "TestHalf"), tmp_path) is None
    assert plan.result("TestHalf", 0, event.format("pass", "TestHalf/sub"), tmp_path) is None
    assert plan.result("TestHalf", 0, "--- PASS: TestHalf\n", tmp_path) is None
    assert Go().plan(tmp_path, "TestHalf").run("TestHalf")[-1] == "."  # type: ignore[union-attr]
    for name in ("Half", "../x/TestHalf", "x/TestHalf/sub", "TestHalf/sub-case"):
        assert Go().plan(tmp_path, name) is None, name


def test_pytest_applies_where_the_project_configures_it(tmp_path: Path) -> None:
    assert not Pytest().applies(tree(tmp_path / "a", {"pyproject.toml": "[project]\n"}))
    assert Pytest().applies(tree(tmp_path / "b", {"pyproject.toml": "[tool.pytest.ini_options]"}))
    assert Pytest().applies(tree(tmp_path / "c", {"tests/conftest.py": ""}))
    assert Pytest().applies(tree(tmp_path / "d", {"setup.cfg": "[tool:pytest]\n"}))
    assert not Pytest().applies(tree(tmp_path / "e", {"setup.cfg": "[metadata]\n"}))


def test_pytest_runs_one_node_in_the_locked_environment_where_there_is_one(tmp_path: Path) -> None:
    plan = Pytest().plan(tmp_path, "tests/test_calc.py::test_half")
    assert plan is not None and plan.fence == "python" and plan.steps == ()
    assert plan.run(plan.test)[:3] == ["python3", "-m", "pytest"]
    assert "--verbosity=-1" in plan.run(plan.test) and "-q" not in plan.run(plan.test)
    assert plan.pick("tests/test_calc.py::test_half\n\n1 test collected\n") == plan.test
    assert plan.pick("tests/test_calc.py::test_half[1]\ntests/test_calc.py::test_half[2]\n") is None
    assert plan.pick("tests/test_calc.py::test_halfway\n") is None
    assert plan.unlisted == {4, 5}
    report = tmp_path / "r.xml"
    assert plan.reported(report) == [f"--junitxml={report}"]

    def junit(*children: str, cases: int = 1) -> bool | None:
        body = "".join(f"<{c}/>" for c in children)
        report.write_text(
            f"<testsuites><testsuite>{'<testcase>' + body + '</testcase>' * 1}"
            + "<testcase/>" * (cases - 1)
            + "</testsuite></testsuites>"
        )
        return plan.result(plan.test, 0, "", report)

    assert junit() is True
    assert junit("failure") is False
    assert junit("skipped") is None
    assert junit("error") is None
    assert junit(cases=2) is None
    report.write_text("<oops")
    assert plan.result(plan.test, 0, "", report) is None
    tree(tmp_path, {"uv.lock": ""})
    locked = Pytest().plan(tmp_path, "tests/test_calc.py::Calc::test_half")
    assert locked is not None and locked.steps == (("uv", "sync", "--frozen"),)
    assert locked.run(locked.test)[:5] == ["uv", "run", "--frozen", "--no-sync", "python"]
    for name in ("tests/test_calc.py", "test_half", "../x.py::t", "a.py::t[1]", "a.py::-k"):
        assert Pytest().plan(tmp_path, name) is None, name


@pytest.mark.parametrize(
    ("lock", "install", "run"),
    [
        ("package-lock.json", ("npm", "ci"), ("npx", "--no-install", "vitest")),
        ("", ("npm", "install"), ("npx", "--no-install", "vitest")),
        ("pnpm-lock.yaml", ("pnpm", "install", "--frozen-lockfile"), ("pnpm", "exec", "vitest")),
        ("yarn.lock", ("yarn", "install", "--frozen-lockfile"), ("yarn", "run", "vitest")),
    ],
)
def test_javascript_installs_by_its_lockfile_with_no_scripts(
    tmp_path: Path, lock: str, install: tuple[str, ...], run: tuple[str, ...]
) -> None:
    tree(tmp_path, {"package.json": '{"devDependencies": {"vitest": "1.6.0"}}'})
    if lock:
        tree(tmp_path, {lock: ""})
    plan = JavaScript().plan(tmp_path, "src/half.test.ts::half rounds up")
    assert plan is not None and plan.fence == "typescript"
    [steps] = plan.steps
    assert steps[: len(install)] == install
    assert "--ignore-scripts" in steps or "--mode=skip-build" in steps
    argv = plan.run(plan.test)
    assert tuple(argv[: len(run)]) == run
    assert argv[argv.index("-t") + 1] == "(^| )half rounds up$"


def test_javascript_picks_jest_or_vitest_from_the_declared_dependencies(tmp_path: Path) -> None:
    assert not JavaScript().applies(tree(tmp_path / "a", {"package.json": '{"name": "x"}'}))
    assert not JavaScript().applies(tree(tmp_path / "b", {"package.json": "[1]"}))
    jest = tree(tmp_path / "c", {"package.json": '{"dependencies": {"jest": "29"}}'})
    plan = JavaScript().plan(jest, "half.test.js::half (odd) rounds up")
    assert plan is not None and plan.fence == "javascript"
    argv = plan.run(plan.test)
    assert argv[2:6] == ["jest", "--ci", "--json", "--runTestsByPath"]
    assert argv[-1] == r"(^| )half \(odd\) rounds up$"
    for name in ("half.test.js", "half.test.js::", "../x.test.js::t", "x.test.js::`t`"):
        assert JavaScript().plan(jest, name) is None, name


def test_a_javascript_run_counts_only_when_its_report_shows_one_test_run(tmp_path: Path) -> None:
    path = tmp_path / "report"

    def result(*statuses: str) -> bool | None:
        suites = [{"assertionResults": [{"status": s} for s in statuses]}]
        path.write_text(json.dumps({"numTotalTests": 2, "testResults": suites}))
        return assertions("t", 0, "", path)

    assert result("failed", "skipped") is False
    assert result("passed", "pending") is True
    assert result("skipped", "pending") is None
    assert result("failed", "passed") is None
    path.write_text('{"num": oops')
    assert assertions("t", 0, "", path) is None
    path.unlink()
    printed = json.dumps({"testResults": [{"assertionResults": [{"status": "passed"}]}]})
    assert assertions("t", 0, printed, path) is None


def test_a_configured_command_wins_over_what_the_tree_holds(tmp_path: Path) -> None:
    tree(tmp_path, {"Cargo.toml": ""})
    settings = config.parse(
        {
            **MINIMAL,
            "runners": {
                "repos": {
                    "acme/legacy-*": {
                        "test": "make test-one T={test}",
                        "ran": "^PASS|FAIL: {test}$",
                        "build": "make deps",
                    },
                    "acme/*": {
                        "test": "./run {test}",
                        "ran": "{test}",
                        "failed": [2],
                        "fence": "c",
                    },
                }
            },
        }
    ).runners
    chosen = runners.select(tmp_path, jobs=1, repo="acme/legacy-a", repos=settings.repos)
    assert isinstance(chosen, runners.Configured)
    plan = chosen.plan(tmp_path, "suite/case one")
    assert plan is not None and plan.run(plan.test) == ["make", "test-one", "T=suite/case one"]
    assert plan.steps == (("make", "deps"),) and plan.failed == {1}
    assert plan.result(plan.test, 0, "PASS: suite/case one\n", tmp_path) is True
    assert plan.result(plan.test, 1, "FAIL: suite/case one\n", tmp_path) is False
    assert plan.result(plan.test, 0, "no tests ran\n", tmp_path) is None
    assert plan.result(plan.test, 2, "FAIL: suite/case one\n", tmp_path) is None
    other = runners.select(tmp_path, jobs=1, repo="acme/b", repos=settings.repos)
    assert isinstance(other, runners.Configured) and other.plan(tmp_path, "-x") is None
    assert other.plan(tmp_path, "t").fence == "c"  # type: ignore[union-attr]
    unmatched = runners.select(tmp_path, jobs=1, repo="other/c", repos=settings.repos)
    assert unmatched is not None and unmatched.name == "cargo"


@pytest.mark.parametrize(
    "given",
    [
        {"test": "make test", "ran": "{test}"},
        {"test": "./run {test}"},
        {"test": "./run {test}", "ran": "ok"},
        {"test": "./run {test}", "ran": "({test}"},
        {"test": "./run {test}", "ran": "{test}", "failed": [0]},
        {"test": "./run {test}", "ran": "{test}", "failed": []},
        {"test": "./run {test}", "ran": "{test}", "failed": [256]},
        {"test": "{test}", "ran": "{test}", "fence": "a`"},
        {"test": "sh -c './run {test}'", "ran": "{test}"},
        {"test": "/bin/bash -c 'x {test}'", "ran": "{test}"},
    ],
)
def test_a_configured_command_must_be_one_the_harness_can_judge(given: dict[str, Any]) -> None:
    with pytest.raises(errors.ConfigError):
        config.parse({**MINIMAL, "runners": {"repos": {"acme/*": given}}})


@pytest.mark.parametrize(
    ("runner", "path", "expected"),
    [
        (Go(), "calc/half_test.go", True),
        (Go(), "calc/half.go", False),
        (Pytest(), "tests/test_calc.py", True),
        (Pytest(), "calc/calc_test.py", True),
        (Pytest(), "tests/helpers.py", True),
        (Pytest(), "tests/__init__.py", False),
        (Pytest(), "calc/__init__.py", False),
        (Pytest(), "calc/calc.py", False),
        (JavaScript(), "src/half.test.ts", True),
        (JavaScript(), "src/half.spec.jsx", True),
        (JavaScript(), "src/__tests__/half.js", True),
        (JavaScript(), "src/half.ts", False),
        (JavaScript(), "src/half.test.json", False),
        (Cargo(1), "tests/half.rs", True),
        (Cargo(1), "crates/x/benches/b.rs", True),
        (Cargo(1), "src/lib.rs", False),
        (Cargo(1), "tests/data.txt", False),
    ],
)
def test_lines_go_only_into_files_the_runner_runs_as_tests(
    runner: runners.Runner, path: str, expected: bool
) -> None:
    assert runner.tests(path, [["// added"]]) is expected


MODULE = ["#[cfg(test)]", "mod proof {", "    #[test]", "    fn t() { assert!(false); }", "}"]


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (MODULE, True),
        (["", *MODULE, ""], True),
        (MODULE[1:], False),
        ([*MODULE, "pub fn evil() {}"], False),
        (["#[cfg(test)]", "mod a {}", "fn evil() {}"], False),
        (["#[cfg(test)]", 'mod a { const S: &str = "{"; }', 'fn evil() { let _ = "}"; }'], False),
        (["#[cfg(test)]", "mod a { // }", "}", "fn evil() {}"], False),
        (["#[cfg(test)]", "mod a { /* } */ }"], True),
        (["#[cfg(test)]", "mod a { const C: char = '}'; }"], True),
        (["#[cfg(test)]", "mod a { fn f<'a>(x: &'a str) {} }"], True),
        (["#[cfg(test)]", 'mod a { const S: &str = r#"}"#; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &str = "unclosed }'], False),
        # The second re-review's case: a raw C string the scanner once read as a plain one.
        (
            [
                "#[cfg(test)]",
                'mod t { const S: &core::ffi::CStr = cr#"a"b"#; }',
                'pub const LEAK: u8 = 1; // " }',
            ],
            False,
        ),
        (["#[cfg(test)]", 'mod a { const S: &str = r"}"; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &str = r#"a"}"#; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &[u8] = br##"a"#}"##; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &[u8] = b"}\\"{"; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &core::ffi::CStr = c"}"; }'], True),
        (["#[cfg(test)]", 'mod a { const S: &core::ffi::CStr = cr#"}"#; }'], True),
        (["#[cfg(test)]", "mod a { const B: u8 = b'}'; }"], True),
        (["#[cfg(test)]", "mod a { const C: char = '\\''; const D: char = '\\u{7D}'; }"], True),
        (["#[cfg(test)]", "mod a { struct S<'a>(&'a str); const N: f64 = 1.5e3; }"], True),
        (["#[cfg(test)]", "mod a { /* one /* } nested */ } */ }"], True),
        (
            [
                "#[cfg(test)]",
                "mod a {",
                "    //! } an inner one",
                "    /// } a doc comment",
                "    fn f() {}",
                "}",
            ],
            True,
        ),
        (["#[cfg(test)]", "mod a { /** } */ fn r#type() {} }"], True),
        # What the scanner cannot classify it refuses.
        (["#[cfg(test)]", 'mod a { const S: &str = x"}"; }'], False),
        (["#[cfg(test)]", 'mod a { const S: &str = #"}"; }'], False),
        (["#[cfg(test)]", 'mod a { const S: &str = r#"never closed; }'], False),
        (["#[cfg(test)]", "mod a { /* never closed }"], False),
        (["#[cfg(test)]", "mod a { const É: u8 = 1; }"], False),
        (["#[cfg(test)]", "mod a { const C: char = 'ab'; }"], False),
    ],
)
def test_a_rust_source_file_takes_only_a_whole_test_module(run: list[str], expected: bool) -> None:
    assert Cargo(1).tests("src/lib.rs", [run]) is expected
    assert Cargo(1).tests("src/lib.rs", [MODULE, run]) is expected


def test_a_configured_command_takes_lines_only_in_the_files_it_names() -> None:
    given = runners.Configured(test="./t {test}", ran="{test}", files=("test/*.c",))
    assert given.tests("test/half.c", [["x"]]) and not given.tests("src/half.c", [["x"]])
    assert not runners.Configured(test="./t {test}", ran="{test}").tests("test/half.c", [])


def test_select_picks_the_runner_that_applies(tmp_path: Path) -> None:
    assert runners.select(tmp_path, jobs=2) is None
    (tmp_path / "go.mod").write_text("module x\n")
    assert runners.select(tmp_path, jobs=2).name == "go"  # type: ignore[union-attr]
    (tmp_path / "Cargo.toml").write_text("[package]\n")
    chosen = runners.select(tmp_path, jobs=4)
    assert chosen is not None and chosen.name == "cargo"
    assert chosen.env(tmp_path)["CARGO_BUILD_JOBS"] == "4"


# The real toolchains, run through the harness.


def confined(root: Path, *tools: str) -> Agent:
    found = [shutil.which(tool) for tool in tools]
    if None in found:
        pytest.skip(f"needs {' and '.join(tools)}")
    # The interpreter of this suite, with its pytest, comes first for the Python projects.
    parents = [str(Path(f).parent) for f in found if f]
    # A tool may be a link out of its folder, as on CI runners, into a toolchain whose root holds
    # what the tool reads as it runs, such as Go's standard library.
    roots = [str(Path(f).resolve().parents[1]) for f in found if f]
    folders = list(
        dict.fromkeys(
            [str(Path(sys.executable).parent), *parents, *roots, sys.prefix, sys.base_prefix]
        )
    )
    settings = config.parse({**MINIMAL, "agents": {"tool_paths": folders}})
    home = store.Disk(root / "home" / "state")
    return Agent(
        config.stage_settings(settings),
        home,
        fakes.FakeRuntime({}),
        fakes.Unconfined(),
        clock.Deadline(600),
        home=home.root.parent,
        hooks=stages.hooks(settings, home),
        prompts=prompts.loader,
    )


def prove(
    root: Path,
    agent: Agent,
    runner: runners.Runner,
    files: dict[str, str],
    fixed: dict[str, str],
    patch: str,
    name: str,
) -> dict[str, Any]:
    commit = tree(root / "commit", files)
    stage = agent.home / "runs/r1/stages/commit-s1"
    work = tree(stage / "attempt-1", {"evidence/1.patch": patch})

    def parent(destination: Path) -> None:
        shutil.copytree(commit, destination)
        tree(destination, fixed)

    trial = repro.Trial(
        runner,
        agent.execute,
        root=stage / "proof",
        tree=commit,
        parent=parent,
        seconds=300,
    )
    finding: dict[str, Any] = {"id": "a", "repro": {"source": "evidence/1.patch", "name": name}}
    repro.settle({"post": [finding], "suppressed": []}, work, trial)
    finding["logs"] = [log.read_text() for log in sorted((stage / "proof").rglob("*.log"))]
    return finding


PY_TEST = """--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,2 +1,6 @@
 from calc import half

+
+def test_half_rounds_up():
+    assert half(3) == 2
+
"""


def test_pytest_proves_a_failing_test_in_the_sandbox(tmp_path: Path) -> None:
    files = {
        "pytest.ini": "[pytest]\npythonpath = .\n",
        "calc.py": "def half(x):\n    return x // 2\n",
        "tests/test_calc.py": "from calc import half\n\n",
    }
    agent = confined(tmp_path, "python3")
    finding = prove(
        tmp_path,
        agent,
        Pytest(),
        files,
        {"calc.py": "def half(x):\n    return (x + 1) // 2\n"},
        PY_TEST,
        "tests/test_calc.py::test_half_rounds_up",
    )
    assert finding.get("repro", {}).get("parent") == "passes", finding
    assert finding["repro"]["fence"] == "python"
    assert finding["repro"]["command"].endswith("tests/test_calc.py::test_half_rounds_up")


GO_TEST = """--- /dev/null
+++ b/calc/half_proof_test.go
@@ -0,0 +1,9 @@
+package calc
+
+import "testing"
+
+func TestHalfRoundsUp(t *testing.T) {
+	if got := Half(3); got != 2 {
+		t.Fatalf("Half(3) = %d, want 2", got)
+	}
+}
"""


def test_go_proves_a_failing_test_in_the_sandbox(tmp_path: Path) -> None:
    files = {
        "go.mod": "module example.com/demo\n\ngo 1.21\n",
        "calc/calc.go": "package calc\n\nfunc Half(x int) int { return x / 2 }\n",
    }
    agent = confined(tmp_path, "go")
    finding = prove(
        tmp_path,
        agent,
        Go(),
        files,
        {"calc/calc.go": "package calc\n\nfunc Half(x int) int { return (x + 1) / 2 }\n"},
        GO_TEST,
        "calc/TestHalfRoundsUp",
    )
    assert finding.get("repro", {}).get("parent") == "passes", finding
    assert finding["repro"]["command"] == (
        "go test -json -count=1 -timeout=0 -run '^TestHalfRoundsUp$' ./calc"
    )


RUST_TEST = """--- a/src/lib.rs
+++ b/src/lib.rs
@@ -2,1 +2,9 @@
 // tests
+#[cfg(test)]
+mod tests {
+    use super::*;
+    #[test]
+    fn half_rounds_up() {
+        assert_eq!(half(3), 2);
+    }
+}
"""


def test_cargo_proves_a_failing_test_in_the_sandbox(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn half(x: u32) -> u32 { x / 2 }\n// tests\n",
    }
    agent = confined(tmp_path, "cargo")
    finding = prove(
        tmp_path,
        agent,
        Cargo(2),
        files,
        {"src/lib.rs": "pub fn half(x: u32) -> u32 { (x + 1) / 2 }\n// tests\n"},
        RUST_TEST,
        "demo/half_rounds_up",
    )
    assert finding.get("repro", {}).get("parent") == "passes", finding
    assert finding["repro"]["command"] == (
        "cargo test -p demo tests::half_rounds_up -- --exact --include-ignored"
    )


def test_a_report_in_place_of_which_a_link_or_a_pipe_was_left_is_none(tmp_path: Path) -> None:
    from oakagent.runners.plan import report

    (tmp_path / "secret").write_text("host file")
    (tmp_path / "link").symlink_to(tmp_path / "secret")
    os.mkfifo(tmp_path / "pipe")
    assert report(tmp_path / "link") is None
    assert report(tmp_path / "pipe") is None
    assert report(tmp_path / "missing") is None
    assert report(tmp_path / "secret") == "host file"


@pytest.mark.parametrize(
    "command",
    [
        "python3 -c 'x({test})'",
        "node -e 't({test})'",
        "perl -e 1 {test}",
        "busybox sh {test}",
        "eval {test}",
    ],
)
def test_an_interpreter_given_code_inline_is_not_a_test_command(command: str) -> None:
    with pytest.raises(errors.ConfigError):
        runners.Configured(test=command, ran="{test}")
    runners.Configured(test="python3 -m pytest {test}", ran="{test}")


def test_a_go_event_nested_past_the_recursion_limit_is_skipped(tmp_path: Path) -> None:
    deep = '{"a":' * 100_000
    passed = json.dumps({"Test": "T", "Action": "pass"})
    assert go.events("T", 0, f"{deep}\n{passed}\n", tmp_path / "report") is True
