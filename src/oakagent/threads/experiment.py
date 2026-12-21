"""Experiments a reply to a trusted person may rest on. The writer proposes a patch over the head
and the steps to run; the harness runs them in the sandbox of its own commands and records what
came out, so a claim about behavior quotes output the writer could not supply."""

import dataclasses
import re
import shlex
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from oakagent.basis import disk, errors, process
from oakagent.basis.store import Store
from oakagent.checks import claims
from oakagent.review import repro
from oakagent.review.grounds import Execute

ID = re.compile(r"[a-z][a-z0-9-]{0,19}")
FOLDER = "experiments"
RESULTS = "results.json"
CITED = re.compile(r"run:(.+)")
APPLY_SECONDS = 60
MOST_STEPS = 6
MOST_FILES = 4
# What the log keeps of each step's output and of each file's end.
STEP_CHARS = repro.LOG_CHARS // 2
FILE_CHARS = repro.LOG_CHARS // 4
FILE_SECONDS = 30


@dataclasses.dataclass(frozen=True)
class Step:
    """One command of an experiment. `code` is None while it has not run; `may_fail` lets the
    experiment go on past a nonzero exit, as `grep -c` gives when it counts nothing."""

    argv: list[str]
    may_fail: bool = False
    code: int | None = None

    def stops(self) -> bool:
        """Returns whether the experiment ends at this step's exit."""
        return self.code != 0 and not self.may_fail

    def said(self) -> str:
        """Returns how the step ended, as its log line and the posted block show it."""
        return "not run" if self.code is None else f"exit {self.code}"


@dataclasses.dataclass(frozen=True)
class Result:
    """One experiment as the harness ran it. `code` is 0 when every step ran and none stopped it,
    the exit of the step that did, or None when a step could not run, and `reason` then says
    why. `output` is the log: each step's command, the end of what it printed, stderr included,
    and its exit, then the end of each of `files`. `printed` holds only what the commands wrote,
    one item each, for a claim to quote."""

    id: str
    patch: str
    steps: list[Step]
    files: list[str]
    expects: str
    code: int | None
    output: str
    reason: str | None = None
    printed: list[str] = dataclasses.field(default_factory=list)

    def log(self) -> str:
        """Returns the log a person reads: the output and the reason the
        experiment did not finish."""
        ended = "" if self.reason is None else f"not run: {self.reason}\n"
        return f"{self.output}{ended}"


def _word(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def proposed(value: Any, room: int) -> list[dict[str, Any]]:
    """Returns the experiments a draft proposes, at most `room`. Raises `ContractError` for one
    that lacks an id, a patch, its steps or what it expects, runs a shell, or reuses an id."""
    if value is None or value == []:
        return []
    if not isinstance(value, list) or len(value) > room:
        raise errors.ContractError(f"experiments is a list of at most {room}")
    for index, spec in enumerate(value):
        with errors.located(f"experiments[{index}]"):
            if (
                not isinstance(spec, dict)
                or not isinstance(spec.get("id"), str)
                or not ID.fullmatch(spec["id"])
                or not isinstance(spec.get("patch"), str)
                or not isinstance(spec.get("expects"), str)
                or not spec["expects"].strip()
            ):
                raise errors.ContractError(
                    f"each experiment has an id matching {ID.pattern}, a patch and what it expects"
                )
            steps, files = spec.get("steps"), spec.get("files", [])
            if not isinstance(steps, list) or not 0 < len(steps) <= MOST_STEPS:
                raise errors.ContractError(f"each experiment has 1 to {MOST_STEPS} steps")
            for step in steps:
                if not isinstance(step, dict) or not isinstance(step.get("may_fail", False), bool):
                    raise errors.ContractError("a step is an argv and whether it may fail")
                argv = step.get("argv")
                if not isinstance(argv, list) or not argv or not all(map(_word, argv)):
                    raise errors.ContractError("a step's argv is a list of words")
                if PurePosixPath(argv[0]).name in process.SHELLS:
                    raise errors.ContractError("a step runs a program, not a shell")
            if not isinstance(files, list) or len(files) > MOST_FILES:
                raise errors.ContractError(f"files is a list of at most {MOST_FILES} paths")
            for path in files:
                if not _word(path) or PurePosixPath(path).is_absolute() or ".." in path.split("/"):
                    raise errors.ContractError(f"a file is a path inside the tree: {path!r}")
    if len({s["id"] for s in value}) < len(value):
        raise errors.ContractError("each experiment has an id of its own")
    return value


def patched(head: Path, patch: str, tree: Path) -> bool:
    """Copies `head` to `tree` and applies `patch` there with git, which refuses a path that
    leaves the tree. Returns whether it applied."""
    shutil.copytree(head, tree, symlinks=True)
    if not patch.strip():
        return True
    done = process.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=tree,
        env=process.git_env(),
        timeout=APPLY_SECONDS,
        stdin=patch,
    )
    return done.code == 0


def masked(said: str, tree: Path) -> str:
    """Returns `said` with the path of `tree` as `.` and a folder above it as `<host>`, since a
    reply quotes this text and would show where the harness keeps its files, the name of its user
    among them."""
    # A command names the folder it runs in with its links resolved.
    for root in dict.fromkeys([tree, tree.resolve()]):
        said = said.replace(str(root), ".")
        for above in [p for p in root.parents if len(p.parts) > 2]:
            said = said.replace(str(above), "<host>")
    return said


def printed(done: process.Completed, most: int, tree: Path) -> str:
    """Returns the last `most` characters a command wrote, `masked`, ending in a newline."""
    shown = masked(done.out + done.err, tree)[-most:]
    return shown if not shown or shown.endswith("\n") else shown + "\n"


@dataclasses.dataclass(frozen=True)
class Lab:
    """Runs experiments over copies of a head tree. `execute` runs a command as the harness's own
    commands run; `prepare` readies a tree first, such as fetching its crates. A build's jobs
    are left unbounded, since the VM's memory bounds them."""

    execute: Execute
    store: Store
    seconds: float
    prepare: Callable[[Path], None] = lambda tree: None

    def run(self, head: Path, spec: Mapping[str, Any], folder: Path) -> Result:
        """Applies the experiment's patch to a copy of `head`, runs its steps there and writes
        `<id>.log` under `folder`. A patch that does not apply, a command not installed or one
        that times out is a result that did not finish, never a raise."""
        work = self.store.workdir(FOLDER)
        try:
            ran = self.attempt(work, head, spec)
        finally:
            disk.remove_tree(work)
        folder.mkdir(parents=True, exist_ok=True)
        disk.put(folder / f"{ran.id}.log", ran.log())
        return ran

    def attempt(self, work: Path, head: Path, spec: Mapping[str, Any]) -> Result:
        """Runs the experiment in `work`, the only folder its steps may write. The steps share
        the tree and `seconds` in all, and stop at the first exit that is not 0 unless that step
        may fail; each step after it is logged as not run."""
        tree = work / "repo"
        steps = [Step(list(s["argv"]), s.get("may_fail", False)) for s in spec["steps"]]
        files = list(spec.get("files", []))
        reason = None
        if not patched(head, spec["patch"], tree):
            reason = "the patch does not apply to the head"
        else:
            try:
                self.prepare(tree)
            except errors.Error as error:
                reason = str(error) or type(error).__name__
        ready = reason is None
        ends = time.monotonic() + self.seconds
        ran: list[Step] = []
        log, wrote = [], []
        for step in steps:
            shown = ""
            if reason is None and not any(s.stops() for s in ran):
                step, shown, reason = self.one(step, work, tree, ends)
            ran.append(step)
            wrote.append(shown)
            log.append(f"$ {shlex.join(step.argv)}\n{shown}{step.said()}\n")
        for path in files if ready else []:
            heading, shown = self.tail(work, tree, path)
            wrote.append(shown)
            log.append(heading + shown)
        stopped = next((s.code for s in ran if s.stops()), 0)
        return Result(
            spec["id"],
            spec["patch"],
            ran,
            files,
            spec["expects"],
            None if reason else stopped,
            "".join(log),
            reason,
            wrote,
        )

    def one(self, step: Step, work: Path, tree: Path, ends: float) -> tuple[Step, str, str | None]:
        """Runs `step` until `ends` and returns it with its exit, the end of what it printed, and
        the reason it could not run, if it could not."""
        command = shlex.join(step.argv)
        left = ends - time.monotonic()
        if left <= 0:
            return step, "", f"no time was left for {command}"
        try:
            done = self.execute(step.argv, work=work, cwd=tree, extra={}, timeout=left)
        except errors.Error as error:
            return step, "", f"{command}: {str(error) or type(error).__name__}"
        return dataclasses.replace(step, code=done.code), printed(done, STEP_CHARS, tree), None

    def tail(self, work: Path, tree: Path, path: str) -> tuple[str, str]:
        """Returns the heading of `path` for the log and the end of the file in `tree`, read in the
        same sandbox as the steps, since in a VM what they wrote stays in the guest."""
        argv = ["tail", "-c", str(FILE_CHARS), "--", path]
        try:
            done = self.execute(argv, work=work, cwd=tree, extra={}, timeout=FILE_SECONDS)
        except errors.Error as error:
            return f"--- {path}: not read: {str(error) or type(error).__name__}\n", ""
        if done.code != 0:
            return f"--- {path}: not read\n{printed(done, FILE_CHARS, tree)}", ""
        return f"--- end of {path}\n", printed(done, FILE_CHARS, tree)


def record(folder: Path, results: Sequence[Result]) -> None:
    """Writes the results under `folder` for the stages that read them and the validator that
    checks quotes against them."""
    disk.write(folder / RESULTS, [dataclasses.asdict(r) for r in results])


def recorded(folder: Path) -> dict[str, dict[str, Any]]:
    """Returns the results `record` wrote under `folder`, by id; none when it wrote none."""
    return {r["id"]: r for r in disk.read(folder / RESULTS, [])}


def steps(run: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Returns the steps of a recorded experiment. A record from before steps ran one `argv`,
    whose exit was the experiment's."""
    if "steps" in run:
        return list(run["steps"])
    return [{"argv": run["argv"], "may_fail": False, "code": run["code"]}]


def summary(folder: Path) -> list[dict[str, Any]]:
    """Returns what a reply's record keeps of each experiment under `folder`: enough to show its
    steps and exits beside the quotes, and where its log is."""
    return [
        {
            "id": r["id"],
            "steps": steps(r),
            "code": r["code"],
            "log": str(folder / f"{r['id']}.log"),
        }
        for r in recorded(folder).values()
    ]


def shows(evidence: str, quote: Any, work: Path) -> bool:
    """Returns whether `evidence` names an experiment given under `work` as `run:<id>` and its
    commands printed `quote`, at least `claims.MIN_QUOTE` characters besides spaces. The command
    lines are the writer's own words, so they show nothing."""
    match = CITED.fullmatch(evidence)
    found = recorded(work / FOLDER).get(match.group(1)) if match else None
    if found is None or not isinstance(quote, str):
        return False
    wanted = claims.flat(quote)
    return len(wanted.replace(" ", "")) >= claims.MIN_QUOTE and any(
        wanted in claims.flat(wrote) for wrote in found["printed"]
    )


def evidence(made: Sequence[Mapping[str, Any]], ran: Sequence[Mapping[str, Any]]) -> str:
    """Returns the collapsed blocks a posted reply shows its experiments in: for each experiment a
    claim cites, every step's command and exit, then the quotes the claims take from its output.
    Output is text the tree's code printed, so it stays inside a fence no line of it can close."""
    blocks = []
    for run in ran:
        cited = (c.get("quote") for c in made if c.get("evidence") == f"run:{run['id']}")
        quotes = list(dict.fromkeys(q for q in cited if isinstance(q, str)))
        if not quotes:
            continue
        commands = [
            f"$ {shlex.join(s['argv'])}\n{Step(s['argv'], code=s['code']).said()}"
            for s in steps(run)
        ]
        body = "\n".join([*commands, "", *quotes])
        fence = "`" * max(3, max(map(len, re.findall("`+", body)), default=0) + 1)
        ended = "not finished" if run["code"] is None else f"exit {run['code']}"
        blocks.append(
            f"\n\n<details><summary>Experiment {run['id']}, {ended}</summary>\n\n"
            f"{fence}\n{body}\n{fence}\n</details>"
        )
    return "".join(blocks)
