"""A reproducing test for a finding: patch lines added to a commit, run by the harness itself."""

import dataclasses
import enum
import re
import shlex
import shutil
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from oakagent.basis import clock, diff, disk, errors, markdown, process
from oakagent.findings import Finding, evidence_path
from oakagent.review import citations
from oakagent.runners import Plan, Runner

ADDED_LINES = 20
APPLY_SECONDS = 60
LOG_CHARS = 20_000
# A shown test is public: it must not carry where or by whom it was run.
LOCAL = re.compile(
    r"(?<![\w.])/(?:Users|home|private|tmp|var|nix/store|root)/|~/|\bgh[pousr]_\w{20}|\bsk-\w{20}"
)
# The Unicode categories a patch may not hold besides newline and tab: control, format (bidi
# among them), surrogate, private-use and unassigned characters, and the line and paragraph
# separators that could fake the start of a hunk.
HIDING = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
# The headers a patch of a plain added test never holds, and the modes a file it creates may have.
HEADERS = (
    "GIT binary patch",
    "Binary files",
    "rename ",
    "copy ",
    "old mode",
    "new mode",
    "deleted file mode",
    "similarity index",
    "dissimilarity index",
)
MODES = {"100644", "100755"}
SUMMARY_LINE = re.compile(r" create (?:mode 100(?:644|755) |(?!mode ))\S.*")
# Files that decide how the code builds or how its tests run, wherever they are, and any dotfile.
CONFIGURES = re.compile(
    r"(?:^|/)(?:conftest\.py|pytest\.ini|pyproject\.toml|setup\.(?:cfg|py)|tox\.ini|noxfile\.py"
    r"|(?:site|user)customize\.py|[^/]*\.pth|package(?:-lock)?\.json|[^/]*\.config\.[^/]+"
    r"|[^/]*\.lock|pnpm-[^/]*\.yaml|build\.rs|Cargo\.toml|go\.(?:mod|sum|work)|Makefile"
    r"|[^/]*\.mk|CMakeLists\.txt|[tj]sconfig[^/]*\.json|rust-toolchain[^/]*"
    r"|[^/]*setup[^/]*\.[cm]?[jt]sx?)$|(?:^|/)(?:\.|vendor/)"
)
OPEN = "<details><summary>Test that fails on this commit"
SUMMARY = {
    "passes": "Test that fails on this commit and passes on its parent",
    "unbuilt": "Test that fails on this commit (it does not run on the parent commit)",
}
NO_RUNNER = "no test runner applies to this tree"


class Outcome(enum.Enum):
    """The outcome of one run of a reproducing test. Only `PASSED` and `FAILED` say anything about
    the code."""

    FAILED = "failed"
    PASSED = "passed"
    UNBUILT = "did not build"
    UNSELECTED = "selects no single test"
    UNRUN = "did not run to a pass or a failure"
    DISAGREED = "result and exit status disagree"
    UNFINISHED = "did not finish"
    FLAKY = "gave another result when run again"


ON_COMMIT = {
    Outcome.UNBUILT: "the test did not build on the commit",
    Outcome.UNSELECTED: "the test name selects no single test",
    Outcome.UNRUN: "the test did not run to a pass or a failure on the commit",
    Outcome.DISAGREED: "the test's own result and the run's exit status disagree",
    Outcome.UNFINISHED: "the test run did not finish",
    Outcome.FLAKY: "the test gave another result when run again on the commit",
}


@dataclasses.dataclass(frozen=True)
class Verdict:
    """The test's outcome on the commit; on the parent, where it failed on the commit, whether it
    `passes`, `fails`, is `unbuilt` or `unfinished` there; and the command that ran it."""

    outcome: Outcome
    parent: str | None
    command: str


# The label for the parent's outcome of a test that failed on the commit: it passed, failed too,
# could not be built or found there (the weaker proof carries this label), or did not run to an end.
PARENT = {
    Outcome.PASSED: "passes",
    Outcome.FAILED: "fails",
    Outcome.UNBUILT: "unbuilt",
    Outcome.UNSELECTED: "unbuilt",
    Outcome.UNRUN: "unfinished",
    Outcome.DISAGREED: "unfinished",
    Outcome.UNFINISHED: "unfinished",
    Outcome.FLAKY: "flaky",
}


class Execute(Protocol):
    """Runs a command in a sandboxed session with its own work folder and environment."""

    def __call__(
        self,
        argv: list[str],
        *,
        work: Path,
        cwd: Path,
        extra: dict[str, str],
        timeout: float,
        keep: Sequence[Path] = (),
    ) -> process.Completed: ...


@dataclasses.dataclass(frozen=True)
class Trial:
    """The harness running a reproducing test itself, with no model in its sessions.

    The test runs on the commit with the patch applied and, when it fails there, on the parent
    commit. Each run has its own folder and caches, so nothing the commit's run leaves reaches the
    parent's, and each has the whole `seconds`. The test is judged by its own result, which must be
    the same twice in a row, so a test that fails or passes by chance decides nothing. The agent's
    logs of its own runs are never read."""

    runner: Runner
    execute: Execute
    root: Path
    tree: Path
    parent: Callable[[Path], None]
    seconds: float
    prepare: Callable[[Path], None] = lambda place: None
    deadline: clock.Deadline | None = None
    changed: tuple[str, ...] = ()

    def verdict(self, patch: Path, plan: Plan, index: int) -> Verdict:
        """Returns the test's outcome on the commit and, where it failed there, on the parent."""
        place = self.root / f"proof-{index}"
        disk.remove_tree(place)
        here, command = self.outcome(place / "commit", patch, plan, lambda d: _copy(self.tree, d))
        if here is not Outcome.FAILED:
            return Verdict(here, None, command)
        there, _ = self.outcome(place / "parent", patch, plan, self.parent)
        return Verdict(here, PARENT[there], command)

    def outcome(
        self,
        place: Path,
        patch: Path,
        plan: Plan,
        checkout: Callable[[Path], None],
    ) -> tuple[Outcome, str]:
        """Runs the test on one checkout and returns its outcome and command. A patch that does not
        apply counts as `UNBUILT`. The folder is removed afterwards, and the log beside it
        remains."""
        tree = place / "repo"
        log = place.with_name(f"{place.name}.log")
        try:
            place.mkdir(parents=True)
            checkout(tree)
            if _apply(tree, patch, check=False, deadline=self.deadline).code:
                disk.put(log, "the patch does not apply\n")
                return Outcome.UNBUILT, ""
            self.prepare(place)
            return self.steps(place, tree, plan, time.monotonic() + self.seconds, log)
        except OSError as error:
            disk.put(log, f"{error}\n")
            return Outcome.UNFINISHED, ""
        finally:
            # The builds and caches are regenerable; the log beside the folder is the record.
            disk.remove_tree(place)

    def steps(
        self, place: Path, tree: Path, plan: Plan, until: float, log: Path
    ) -> tuple[Outcome, str]:
        """Runs the plan's steps, then the test twice. A failed step leaves the test `UNFINISHED`,
        and two runs that disagree make it `FLAKY`. The command comes back only for a consistent
        pass or failure."""
        written: list[str] = []

        def run(argv: Iterable[str], keep: Sequence[Path] = ()) -> process.Completed | None:
            argv = list(argv)
            left = until - time.monotonic()
            written.append("$ " + shlex.join(argv))
            try:
                if left <= 0:
                    raise errors.Stalled("out of time")
                done = self.execute(
                    argv,
                    work=place,
                    cwd=tree,
                    extra=self.runner.env(place),
                    timeout=left,
                    keep=keep,
                )
            except errors.Error as error:
                written.append(str(error))
                return None
            written.append((done.out + done.err)[-LOG_CHARS:] + f"\nexit {done.code}")
            return done

        try:
            for step in plan.steps:
                # An install that fails, as on a network error, says nothing of the code.
                done = run(step)
                if done is None or done.code:
                    return Outcome.UNFINISHED, ""
            test: str | None = plan.test
            if plan.listing is not None:
                done = run(plan.listing)
                if done is None:
                    return Outcome.UNFINISHED, ""
                if done.code in plan.unlisted:
                    return Outcome.UNSELECTED, ""
                if done.code:
                    return Outcome.UNBUILT, ""
                test = plan.pick(done.out)
            if test is None:
                return Outcome.UNSELECTED, ""
            argv = plan.run(test)

            def once() -> Outcome:
                # The report path is random, so neither the test nor the tree can know it
                # beforehand.
                report = place / f"report-{uuid.uuid4().hex}"
                done = run([*argv, *plan.reported(report)], keep=[report])
                if done is None:
                    return Outcome.UNFINISHED
                passed = plan.result(test, done.code, done.out + "\n" + done.err, report)
                written.append(f"result: {passed}")
                if passed is None:
                    return Outcome.UNRUN if done.code in {0, *plan.failed} else Outcome.UNFINISHED
                # A suite's own gate, as a coverage threshold, fails a run whose test passed.
                if done.code != 0 if passed else done.code not in plan.failed:
                    return Outcome.DISAGREED
                return Outcome.PASSED if passed else Outcome.FAILED

            first = once()
            if first not in (Outcome.PASSED, Outcome.FAILED):
                return first, ""
            # The second run reuses the built tree and the same time budget.
            again = once()
            if again is first:
                return first, shlex.join(argv)
            return (Outcome.FLAKY if again in (Outcome.PASSED, Outcome.FAILED) else again), ""
        finally:
            disk.put(log, "\n".join(written) + "\n")


def _copy(tree: Path, destination: Path) -> None:
    shutil.copytree(tree, destination, symlinks=True)


def _apply(
    tree: Path, patch: Path, *, check: bool, deadline: clock.Deadline | None
) -> process.Completed:
    return process.run(
        ["git", "apply", *(["--check"] if check else []), str(patch.resolve())],
        cwd=tree,
        env=process.git_env(),
        timeout=APPLY_SECONDS,
        deadline=deadline,
    )


def read(patch: Path) -> list[tuple[str, list[list[str]]]] | str:
    """Returns the lines a patch adds, by file and in runs of consecutive lines, or the reason it
    cannot be read.

    The patch is read as git reads it. Lines end at a newline alone, and a hunk holds as many lines
    as its header counts, so a line starting with `+++` inside a hunk is an added line, not a
    header. A patch is refused when it holds a character that would end, hide or reorder a line
    where git sees none, since the lines shown must be the lines that run."""
    try:
        text = patch.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return "the patch is not UTF-8 text"
    if any(c != "\n" and c != "\t" and unicodedata.category(c) in HIDING for c in text):
        return "the patch holds a character that would hide or reorder what is shown"
    try:
        files = list(diff.files(text, strict=True, adding=True))
    except diff.Unreadable as error:
        return str(error)
    found: list[tuple[str, list[list[str]]]] = []
    for file in files:
        if not file.headed:
            continue
        if file.new is None:
            return diff.UNREADABLE
        runs: list[list[str]] = []
        for hunk in file.hunks:
            adding = False
            for line in hunk:
                if line.kind is diff.Kind.ADDED:
                    if not adding:
                        runs.append([])
                    runs[-1].append(line.text)
                adding = line.kind is diff.Kind.ADDED
        found.append((file.new, runs))
    return found


def flat(runs: list[list[str]]) -> list[str]:
    """Joins the runs of added lines into one list of lines."""
    return [line for run in runs for line in run]


def _plain(
    tree: Path,
    patch: Path,
    lines: list[str],
    parsed: list[tuple[str, list[list[str]]]],
    deadline: clock.Deadline | None,
) -> str | None:
    """Returns why the patch is more than text added to test files, or None. A plain patch holds no
    binary, rename, copy, mode, link or deletion, and no file that configures the build or its
    tests."""
    if any(line.startswith(HEADERS) for line in lines):
        return "the patch may only add text to files"
    modes = [line.split()[-1] for line in lines if line.startswith("new file mode")]
    if any(mode not in MODES for mode in modes):
        return "the patch may only add text to files"
    done = process.run(
        ["git", "apply", "--numstat", "--summary", str(patch.resolve())],
        cwd=tree,
        env=process.git_env(),
        timeout=APPLY_SECONDS,
        deadline=deadline,
    )
    if done.code:
        return "the patch does not apply to the reviewed commit"
    paths = []
    for line in done.out.splitlines():
        if line.startswith(" "):
            if SUMMARY_LINE.fullmatch(line) is None:
                return "the patch may only add text to files"
            continue
        plus, minus, path = line.split("\t", 2)
        if plus == "-" or minus != "0":
            return "the patch may only add text to files"
        paths.append(path)
    if sorted(paths) != sorted(path for path, _ in parsed) or not paths:
        return "the patch may only add text to files"
    if any(path.startswith('"') or "`" in path or "<" in path for path in paths):
        return "the patch may only add text to files"
    if any(CONFIGURES.search(path) for path in paths):
        return "the patch may not touch a file that configures the build or its tests"
    return None


def _names_home(text: str) -> bool:
    """Returns whether the text names this machine's home folder as a path segment."""
    name = Path.home().name
    return bool(name) and re.search(rf"[/\\]{re.escape(name)}(?![\w.-])", text) is not None


def refusal(
    finding: dict[str, Any],
    work: Path,
    tree: Path,
    runner: Runner,
    *,
    deadline: clock.Deadline | None = None,
) -> str | Plan:
    """Returns the plan the harness runs this finding's reproducing test with, or the reason it will
    not. The patch must only add a short test that applies to the commit and can be shown, under a
    name the runner can run."""
    repro = finding.get("repro")
    if not isinstance(repro, dict) or not all(
        isinstance(repro.get(key), str) and repro[key].strip() for key in ("source", "name")
    ):
        return "a reproducing test needs a source patch and a test name"
    name = repro["name"].strip()
    plan = runner.plan(tree, name)
    if plan is None:
        return f"the test name is not one {runner.name} can run"
    try:
        patch = evidence_path(work, repro["source"])
    except errors.Error as error:
        return str(error)
    parsed = read(patch)
    if isinstance(parsed, str):
        return parsed
    lines = patch.read_bytes().decode("utf-8").split("\n")
    if why := _plain(tree, patch, lines, parsed, deadline):
        return why
    new = [line for _, runs in parsed for line in flat(runs)]
    if len(new) > ADDED_LINES:
        return f"the patch adds more than {ADDED_LINES} lines"
    if not all(runner.tests(path, runs) for path, runs in parsed):
        return f"the patch may add lines only to files {runner.name} runs as tests"
    shown = shlex.join(plan.run(plan.test))
    if "`" in name + shown or any("```" in t or "</details>" in t for t in [*new, name, shown]):
        return "the test would break out of its block in a comment"
    if any(LOCAL.search(text) or _names_home(text) for text in [name, shown, *new]):
        return "the test would show a path or name from the machine that ran it"
    if _apply(tree, patch, check=True, deadline=deadline).code:
        return "the patch does not apply to the reviewed commit"
    return plan


def settle(
    result: dict[str, Any],
    work: Path,
    trial: Trial | None,
    *,
    deadline: clock.Deadline | None = None,
    unrun: str = NO_RUNNER,
) -> dict[str, Any]:
    """Replaces each reproducing test by its checked text, or by nothing.

    A later stage and the comment only ever see a test the harness itself saw fail on the commit,
    and pass on its parent or not run there. A finding whose test passed on the commit is
    withdrawn; with no trial, no test is proven, and each finding records `unrun` as the reason.
    """
    kept = []
    for index, finding in enumerate(result["post"], 1):
        if "repro" not in finding:
            kept.append(finding)
            continue
        checked = (
            refusal(finding, work, trial.tree, trial.runner, deadline=deadline) if trial else unrun
        )
        given = finding.pop("repro")
        if isinstance(checked, str):
            finding["repro_refused"] = checked
            kept.append(finding)
            continue
        assert trial is not None
        patch = evidence_path(work, given["source"])
        verdict = trial.verdict(patch, checked, index)
        if verdict.outcome is Outcome.PASSED and any(map(CONFIGURES.search, trial.changed)):
            # The commit itself decides how its tests run, so their passing withdraws nothing.
            finding["repro_refused"] = "the test passed on a commit that changes how tests run"
        elif verdict.outcome is Outcome.PASSED:
            # The reviewer's own test of the claim, run against the commit, says the claim is wrong.
            result["suppressed"].append(
                {"finding": finding.get("body"), "reason": "the test written to show it passed"}
            )
            continue
        elif verdict.outcome is not Outcome.FAILED:
            finding["repro_refused"] = ON_COMMIT[verdict.outcome]
        elif verdict.parent == "fails":
            finding["repro_refused"] = "the test fails on the parent commit too"
        elif verdict.parent == "unfinished":
            finding["repro_refused"] = "the test did not run to an end on the parent commit"
        elif verdict.parent == "flaky":
            finding["repro_refused"] = "the test gave another result when run again on the parent"
        else:
            parsed = read(patch)
            shown = [] if isinstance(parsed, str) else parsed
            finding["repro"] = {
                "command": verdict.command,
                "test": "\n".join(line for _, runs in shown for line in flat(runs)).strip("\n"),
                "files": [[path, "\n".join(flat(runs)).strip("\n")] for path, runs in shown],
                "parent": verdict.parent,
                "fence": checked.fence,
            }
        kept.append(finding)
    result["post"] = kept
    return result


def blocks(final: list[Finding], candidates: list[dict[str, Any]]) -> dict[str, str]:
    """Returns the block to show under each final finding, by ID.

    A finding the reconciling stages moved to another anchor is no longer the claim the test was
    written for, so it gets no block.
    """
    tested = {
        c["id"]: c
        for c in candidates
        if isinstance(c.get("repro"), dict) and c["repro"].get("test")
    }
    shown = {}
    for finding in final:
        origin = tested.get(finding.get("id"))
        if origin and (origin["path"], origin["line"]) == (
            finding.get("path"),
            finding.get("line"),
        ):
            given = origin["repro"]
            summary = SUMMARY.get(given.get("parent"), SUMMARY["unbuilt"])
            fence = given.get("fence", "")
            parts = given.get("files") or [["", given["test"]]]
            code = "".join(
                (f"{markdown.code(path)}\n\n" if path else "") + f"```{fence}\n{text}\n```\n\n"
                for path, text in parts
            )
            shown[finding["id"]] = (
                f"\n\n<details><summary>{summary}</summary>\n\n{code}`{given['command']}`\n</details>"
            )
    return shown


# The signature `signature.footer` closes a posted comment with: the reviewed head, which a new
# finding never names, would read as one more identifier it lacks.
SIGNED = re.compile(r"\n\n<sub><code>[^\n]*</code></sub>\s*\Z")


# The status line of a finding a later head was read to fix.
FIXED = re.compile(r"\A<!-- oakagent:status -->\s*\*\*Fixed at ")
# The status a later check of the head writes above a posted finding, replaced at each check.
STATUS = re.compile(r"\A<!-- oakagent:status -->\n.*?\n<!-- /oakagent:status -->\n\n", re.S)


def unstated(body: str | None) -> str:
    """Returns a posted comment without the status a later check wrote above it."""
    return STATUS.sub("", body or "")


def without(body: str | None) -> str:
    """Returns a posted comment as the finding it carries, for comparing with a new finding: without
    the status above it, the test, the signature at its end, or the citations shown before the
    signature."""
    return citations.without(SIGNED.sub("", unstated(body).split("\n\n" + OPEN, 1)[0]))
