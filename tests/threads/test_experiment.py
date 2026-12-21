from pathlib import Path
from typing import Any

import pytest

from oakagent.basis import disk, errors, process, store
from oakagent.review import repro
from oakagent.threads import experiment

ADD = """--- /dev/null
+++ b/probe.py
@@ -0,0 +1 @@
+print("answer:", open("value").read().strip())
"""
SPEC = {
    "id": "run1",
    "patch": ADD,
    "steps": [{"argv": ["python3", "probe.py"]}],
    "expects": "the answer is 42",
}


def head(root: Path) -> Path:
    tree = root / "head"
    tree.mkdir()
    (tree / "value").write_text("42\n")
    return tree


class Executor:
    """Runs the command on this host, as a test of what the lab does around it, or raises."""

    def __init__(self, raised: errors.Error | None = None) -> None:
        self.raised = raised
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **options: Any) -> process.Completed:
        self.calls.append({"argv": argv, **options})
        if self.raised:
            raise self.raised
        return process.run(argv, cwd=options["cwd"], timeout=options["timeout"])


def lab(tmp_path: Path, execute: Any) -> experiment.Lab:
    return experiment.Lab(execute, store.Disk(tmp_path / "state"), 30)


def test_an_experiment_runs_over_the_patched_head_and_is_logged(tmp_path: Path) -> None:
    execute = Executor()
    done = lab(tmp_path, execute).run(head(tmp_path), SPEC, tmp_path / "out")
    assert (done.code, done.reason) == (0, None)
    assert done.output == "$ python3 probe.py\nanswer: 42\nexit 0\n"
    [call] = execute.calls
    assert call["cwd"].name == "repo" and call["work"] == call["cwd"].parent
    assert 0 < call["timeout"] <= 30
    assert (tmp_path / "out/run1.log").read_text() == done.output
    # The copy it ran in is gone, and the head is as it was.
    assert not call["work"].exists() and not (tmp_path / "head/probe.py").exists()


def py(code: str, *, may_fail: bool = False) -> dict[str, Any]:
    return {"argv": ["python3", "-c", code], "may_fail": may_fail}


def test_steps_share_the_tree_and_stop_at_the_first_failure(tmp_path: Path) -> None:
    steps = [
        py("open('made', 'w').write('built')"),
        py("import sys; print('none found'); sys.exit(1)", may_fail=True),
        py("import sys; sys.stderr.write('error: it broke\\n'); sys.exit(3)"),
        py("print('never')"),
    ]
    spec = SPEC | {"steps": steps, "files": ["made", "missing"]}
    execute = Executor()
    done = lab(tmp_path, execute).run(head(tmp_path), spec, tmp_path / "out")
    assert done.code == 3 and done.reason is None
    assert [s.code for s in done.steps] == [0, 1, 3, None]
    # Standard error is kept, the step after the failure is shown as not run, and the files' ends
    # follow the steps, read where the steps wrote them.
    assert "error: it broke\nexit 3\n" in done.output
    assert "\nnot run\n--- end of made\nbuilt\n--- missing: not read\ntail: " in done.output
    assert [c["argv"][0] for c in execute.calls] == ["python3"] * 3 + ["tail"] * 2


def test_a_patch_that_does_not_apply_is_a_failed_experiment(tmp_path: Path) -> None:
    execute = Executor()
    broken = SPEC | {"patch": ADD.replace("/dev/null", "a/missing").replace("-0,0", "-1,1")}
    done = lab(tmp_path, execute).run(head(tmp_path), broken, tmp_path / "out")
    assert (done.code, done.reason) == (None, "the patch does not apply to the head")
    assert execute.calls == []
    assert (tmp_path / "out/run1.log").read_text() == (
        "$ python3 probe.py\nnot run\nnot run: the patch does not apply to the head\n"
    )


@pytest.mark.parametrize(
    "raised",
    [errors.Stalled("timed out after 30s"), errors.Error("cargo is not installed")],
)
def test_a_command_that_times_out_or_is_missing_is_a_failed_experiment(
    tmp_path: Path, raised: errors.Error
) -> None:
    done = lab(tmp_path, Executor(raised)).run(head(tmp_path), SPEC, tmp_path / "out")
    assert (done.code, done.reason) == (None, f"python3 probe.py: {raised}")
    assert done.output == "$ python3 probe.py\nnot run\n"


def test_only_the_tail_of_the_output_is_kept(tmp_path: Path) -> None:
    long = SPEC | {"steps": [py(f"print('x' * {repro.LOG_CHARS} + 'end')")]}
    done = lab(tmp_path, Executor()).run(head(tmp_path), long, tmp_path / "out")
    assert len(done.output) < repro.LOG_CHARS and done.output.endswith("end\nexit 0\n")


def test_the_output_names_no_folder_of_the_host(tmp_path: Path) -> None:
    code = "import os; print(os.getcwd() + '/probe.py'); print(os.path.dirname(os.getcwd()))"
    shown = SPEC | {"steps": [py(code)], "files": ["value"]}
    done = lab(tmp_path, Executor()).run(head(tmp_path), shown, tmp_path / "out")
    assert "./probe.py\n<host>\nexit 0\n" in done.output
    assert str(tmp_path) not in done.output and tmp_path.name not in done.output
    assert str(tmp_path) not in (tmp_path / "out/run1.log").read_text()


@pytest.mark.parametrize(
    "value",
    [
        [SPEC, SPEC | {"id": "run2"}, SPEC | {"id": "run3"}],
        [SPEC, SPEC],
        [SPEC | {"id": "Run 1"}],
        [SPEC | {"steps": []}],
        [SPEC | {"steps": [py("1")] * 7}],
        [SPEC | {"steps": [{"argv": ["python3", ""]}]}],
        [SPEC | {"steps": [{"argv": ["sh", "-c", "cargo build 2>/dev/null; true"]}]}],
        [SPEC | {"steps": [{"argv": ["/usr/bin/env", "bash", "-c", "x"]}]}],
        [SPEC | {"steps": [py("1") | {"may_fail": "yes"}]}],
        [SPEC | {"files": ["a", "b", "c", "d", "e"]}],
        [SPEC | {"files": ["../outside"]}],
        [{k: v for k, v in SPEC.items() if k != "steps"} | {"argv": ["cargo", "build"]}],
        [SPEC | {"expects": " "}],
        [{k: v for k, v in SPEC.items() if k != "patch"}],
        "run it",
    ],
)
def test_a_malformed_proposal_breaks_the_contract(value: Any) -> None:
    with pytest.raises(errors.ContractError):
        experiment.proposed(value, 2)


def test_no_room_takes_no_experiment() -> None:
    assert experiment.proposed([], 0) == [] and experiment.proposed(None, 0) == []
    with pytest.raises(errors.ContractError):
        experiment.proposed([SPEC], 0)


def recorded(work: Path, output: str = "answer: 42\n") -> Path:
    step = experiment.Step(["python3", "probe.py"], code=0)
    given = experiment.Result("run1", ADD, [step], [], "42", 0, output, printed=[output])
    experiment.record(work / experiment.FOLDER, [given])
    return work


@pytest.mark.parametrize(
    ("evidence", "quote", "shown"),
    [
        ("run:run1", "answer:   42", True),
        ("run:run1", "answer: 41", False),
        ("run:run2", "answer: 42", False),
        ("run1", "answer: 42", False),
        ("run:run1", "42", False),
        ("run:run1", None, False),
    ],
)
def test_a_run_citation_holds_only_a_quote_of_that_output(
    tmp_path: Path, evidence: str, quote: Any, shown: bool
) -> None:
    assert experiment.shows(evidence, quote, recorded(tmp_path)) is shown


def test_no_experiment_given_shows_nothing(tmp_path: Path) -> None:
    assert not experiment.shows("run:run1", "answer: 42", tmp_path)


def test_the_evidence_shows_every_step_and_its_exit_in_a_fence_its_output_cannot_close() -> None:
    steps = [
        {"argv": ["cargo", "rustc"], "may_fail": False, "code": 0},
        {"argv": ["grep", "-c", "x"], "may_fail": True, "code": 1},
        {"argv": ["grep", "y"], "may_fail": False, "code": None},
    ]
    ran = [{"id": "run1", "steps": steps, "code": 0}, {"id": "run2", "steps": steps, "code": 0}]
    made = [
        {"says": "it prints", "evidence": "run:run1", "quote": "```\n@alice"},
        {"says": "again", "evidence": "run:run1", "quote": "```\n@alice"},
        {"says": "a line", "evidence": "src/plan.rs:1"},
    ]
    assert experiment.evidence(made, ran) == (
        "\n\n<details><summary>Experiment run1, exit 0</summary>\n\n"
        "````\n$ cargo rustc\nexit 0\n$ grep -c x\nexit 1\n$ grep y\nnot run\n\n```\n@alice\n"
        "````\n</details>"
    )
    assert experiment.evidence(made[2:], ran) == ""


def test_a_record_from_before_steps_still_renders(tmp_path: Path) -> None:
    old = {"id": "run1", "argv": ["sh", "-c", "x"], "code": None}
    made = [{"says": "it prints", "evidence": "run:run1", "quote": "answer: 42"}]
    assert experiment.evidence(made, [old]) == (
        "\n\n<details><summary>Experiment run1, not finished</summary>\n\n"
        "```\n$ sh -c x\nnot run\n\nanswer: 42\n```\n</details>"
    )
    folder = tmp_path / experiment.FOLDER
    disk.write(folder / experiment.RESULTS, [old | {"patch": "", "expects": "", "output": ""}])
    [kept] = experiment.summary(folder)
    assert kept["steps"] == [{"argv": ["sh", "-c", "x"], "may_fail": False, "code": None}]


TOY = """--- /dev/null
+++ b/src/bin/probe.rs
@@ -0,0 +1,5 @@
+fn main() {
+    let kernel = std::fs::read_to_string("/proc/sys/kernel/osrelease").unwrap();
+    println!("kernel {}", kernel.trim());
+    println!("half of 84 is {}", widget::half(84));
+}
"""


def test_a_command_line_is_no_output_to_quote(tmp_path: Path) -> None:
    claimed = "the guard rejects an empty queue"
    steps = [py("print('it accepts one')"), py(f"pass  # {claimed}")]
    spec = SPEC | {"steps": steps, "files": ["value", claimed]}
    done = lab(tmp_path, Executor()).run(head(tmp_path), spec, tmp_path / "out")
    experiment.record(tmp_path / experiment.FOLDER, [done])
    assert claimed in done.output and not experiment.shows("run:run1", claimed, tmp_path)
    assert experiment.shows("run:run1", "it accepts one", tmp_path)
    assert done.printed == ["it accepts one\n", "", "42\n", ""]
