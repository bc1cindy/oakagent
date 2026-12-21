"""The harness's own runs, with no model in them: the trees a fix is checked on, the change as a
git diff, and the checks and tests run in the sandbox."""

import dataclasses
import re
import shlex
import shutil
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from oakagent.basis import disk, errors, process
from oakagent.basis.agents.opencode import HELD
from oakagent.fix.criteria import Verify
from oakagent.fix.gate import key
from oakagent.review import repro
from oakagent.runners import Runner
from oakagent.threads import experiment

GIT_SECONDS = 300
# The files a build or a test leaves in a tree. They are never part of a change.
LEFTOVERS = (
    "__pycache__/",
    "*.pyc",
    ".pytest_cache/",
    ".ruff_cache/",
    ".mypy_cache/",
    "target/",
    "node_modules/",
    ".venv/",
    "cargo-target/",
)
IDENTITY = ("-c", "user.name=oakagent", "-c", "user.email=oakagent@localhost")
# Variables only a CI runner sets: a step that reads one cannot run outside it.
RUNNER = re.compile(r"\$\{?(?:GITHUB|RUNNER)_\w+")


def _git(tree: Path, *args: str, stdin: str | None = None) -> str:
    done = process.run(
        [
            "git",
            *IDENTITY,
            f"--git-dir={tree / '.git'}",
            f"--work-tree={tree}",
            "-C",
            str(tree),
            *args,
        ],
        env=process.git_env(),
        timeout=GIT_SECONDS,
        stdin=stdin,
    )
    if done.code:
        raise errors.Error(f"git {args[0]}: {done.err.strip() or done.code}")
    return done.out


def _clear(tree: Path) -> None:
    for child in tree.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def tracked(tree: Path) -> None:
    """Commits every file of `tree` to a new git repository there. A flake reference such as
    `.?shallow=1` needs a git tree, and Nix reads only the files git tracks, so a file a change
    added must be committed too.

    Whatever sits at `.git` is removed first, a link included: a check that ran in `tree` may have
    written it, and this git runs outside the sandbox with the configuration it finds there."""
    disk.remove_tree(tree / ".git")
    _git(tree, "init", "-q")
    disk.put(tree / ".git" / "info" / "exclude", "\n".join(LEFTOVERS) + "\n")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "--no-verify", "--allow-empty", "-m", "tree")


def _oversized(base: Path) -> list[Path]:
    """Returns the files a session's workspace cuts short. A change never touches them, so `patch`
    copies them back from the base."""
    return [
        path.relative_to(base)
        for path in base.rglob("*")
        if path.is_file() and not path.is_symlink() and path.stat().st_size > disk.EVIDENCE_LIMIT
    ]


def _unheld(base: Path, tree: Path) -> None:
    """Gives back the instruction files a session's workspace held under the `HELD` suffix, so a
    change never renames the repository's own instructions. A file the session wrote itself under
    that name, with no original in the base, is left as it is."""
    for held in [p for p in tree.rglob(f"*{HELD}") if p.is_file() and not p.is_symlink()]:
        original = held.with_name(held.name.removesuffix(HELD))
        relative = original.relative_to(tree)
        if (base / relative).is_file() and not original.exists():
            held.rename(original)


def _restore(original: Path, tree: Path, name: Path) -> None:
    """Copies `original` to `name` in `tree`, over whatever is there. A session may have left a
    link at `name` or above it, and the copy must not write where the link leads."""
    target = tree / name
    if not target.parent.resolve().is_relative_to(tree.resolve()):
        raise errors.Error(f"the change moves {name.parent} outside the tree")
    disk.remove_tree(target)
    shutil.copy2(original, target)


def patch(base: Path, changed: Path, place: Path) -> str:
    """Returns the change from `base` to `changed` as a git diff, without the `LEFTOVERS` of
    builds and tests."""
    tree = place / "diff"
    disk.remove_tree(tree)
    shutil.copytree(base, tree, symlinks=True)
    try:
        _git(tree, "init", "-q")
        disk.put(tree / ".git" / "info" / "exclude", "\n".join(LEFTOVERS) + "\n")
        _git(tree, "add", "-A")
        _git(tree, "commit", "-q", "--no-verify", "--allow-empty", "-m", "base")
        _clear(tree)
        for child in changed.iterdir():
            target = tree / child.name
            if child.name == ".git":
                continue
            if child.is_dir() and not child.is_symlink():
                shutil.copytree(child, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))
            else:
                shutil.copy2(child, target, follow_symlinks=False)
        for name in _oversized(base):
            _restore(base / name, tree, name)
        _unheld(base, tree)
        _git(tree, "add", "-A")
        return _git(tree, "diff", "--cached", "--no-color", "--no-ext-diff", "--find-renames")
    finally:
        disk.remove_tree(tree)


def applied(base: Path, change: str, tree: Path) -> bool:
    """Copies `base` to `tree` and applies the change there. Returns False, and leaves no tree,
    when the change does not apply."""
    done = experiment.patched(base, change, tree)
    if not done:
        disk.remove_tree(tree)
    return done


def suite(runner: Runner | None, tree: Path) -> list[list[str]]:
    """Returns the build, lint and test commands of the tree's runner, or none for a runner
    without known commands."""
    match runner.name if runner else None:
        case "cargo":
            return [["cargo", "fmt", "--all", "--", "--check"], ["cargo", "test", "--workspace"]]
        case "pytest":
            python = (
                ["uv", "run", "--frozen", "python"] if (tree / "uv.lock").is_file() else ["python3"]
            )
            pyproject = tree / "pyproject.toml"
            ruff = (tree / "ruff.toml").is_file() or (
                pyproject.is_file() and "[tool.ruff" in pyproject.read_text(errors="replace")
            )
            linted = [[*python, "-m", "ruff", "check"]] if ruff else []
            return [*linted, [*python, "-m", "pytest", "-q"]]
        case "go":
            return [["go", "build", "./..."], ["go", "vet", "./..."], ["go", "test", "./..."]]
        case _:
            return []


# The events of a workflow that runs on a pull request's code.
PULL_EVENTS = {"pull_request", "pull_request_target", "push"}


def ci(tree: Path) -> list[list[str]]:
    """Returns the shell steps of the CI workflows that run on a pull request, each as a bash
    command line, in the workflow's order. A step that reads `${{ ... }}`, a secret or the
    workflow's token needs the CI runner and is left out, as is one that reads a runner variable
    or a variable its workflow, job or step sets from `${{ ... }}`. A step that still cannot run
    here fails on the base too, and a check that fails before the change is never held against
    it."""
    found: list[list[str]] = []
    for path in sorted((tree / ".github" / "workflows").glob("*.y*ml")):
        try:
            workflow = yaml.safe_load(path.read_text(errors="replace"))
        except yaml.YAMLError:
            continue
        if not isinstance(workflow, dict):
            continue
        # YAML reads the key `on` as True.
        events = workflow.get("on", workflow.get(True))
        # The file is the pull request's: a part of any other shape names no step to run.
        listed = events if isinstance(events, dict | list | tuple) else ()
        named = {events} if isinstance(events, str) else {e for e in listed if isinstance(e, str)}
        if not named & PULL_EVENTS:
            continue
        jobs = workflow.get("jobs")
        for job in jobs.values() if isinstance(jobs, dict) else ():
            steps = job.get("steps") if isinstance(job, dict) else None
            for step in steps if isinstance(steps, list) else ():
                script = step.get("run") if isinstance(step, dict) else None
                if not isinstance(script, str) or not script.strip():
                    continue
                if "${{" in script or "secrets." in script or "GITHUB_TOKEN" in script:
                    continue
                unset = _from_runner(workflow, job, step)
                if RUNNER.search(script) or any(
                    re.search(rf"\$\{{?{re.escape(n)}\b", script) for n in unset
                ):
                    continue
                command = ["bash", "-eo", "pipefail", "-c", script.strip()]
                if command not in found:
                    found.append(command)
    return found


def _from_runner(*scopes: object) -> set[str]:
    """Returns the variables the `env` of the given scopes sets from `${{ ... }}`, which only the
    CI runner fills in."""
    found = set()
    for scope in scopes:
        env = scope.get("env") if isinstance(scope, dict) else None
        if isinstance(env, dict):
            found |= {str(k) for k, v in env.items() if "${{" in str(v)}
    return found


def configured(checks: Mapping[str, Sequence[str]], repo: str) -> list[list[str]] | None:
    """Returns the commands `fix.checks` gives the repository under its first matching pattern,
    or None when no pattern matches."""
    for pattern, commands in checks.items():
        if fnmatchcase(repo, pattern):
            return [shlex.split(command) for command in commands]
    return None


Execute = Callable[..., process.Completed]


@dataclasses.dataclass(frozen=True)
class Bench:
    """A sandboxed bench for commands and named tests on a tree. A command is judged by its exit
    status. A test is judged by the runner's own reading of it, and must give the same result
    twice."""

    execute: Execute
    runner: Runner | None
    commands: Sequence[Sequence[str]]
    seconds: float
    prepare: Callable[[Path], None] = lambda tree: None

    def command(self, argv: Sequence[str], tree: Path, log: Path) -> bool | None:
        """Returns whether `argv` exits zero in `tree`, or `None` when it could not run, and writes
        the tail of its output to `log`."""
        done = self.output(argv, tree, log)
        return None if done is None else done.code == 0

    def output(self, argv: Sequence[str], tree: Path, log: Path) -> process.Completed | None:
        """Returns how `argv` ended in `tree`, with all it printed, or `None` when it could not
        run, and writes the tail of its output to `log`."""
        work = tree.parent
        env = self.runner.env(work) if self.runner else {}
        try:
            done = self.execute(list(argv), work=work, cwd=tree, extra=env, timeout=self.seconds)
        except errors.Error as error:
            disk.put(log, f"$ {shlex.join(argv)}\n{error}\n")
            return None
        shown = (done.out + done.err)[-repro.LOG_CHARS :]
        disk.put(log, f"$ {shlex.join(argv)}\n{shown}\nexit {done.code}\n")
        return done

    def test(self, name: str, tree: Path, log: Path) -> bool | None:
        """Returns whether the test `name` passes in `tree`, or `None` when no runner selects it or
        the runner reads it as neither passed nor failed."""
        plan = self.runner.plan(tree, name) if self.runner else None
        if self.runner is None or plan is None:
            disk.put(log, f"no runner selects {name!r} in this tree\n")
            return None
        work = tree.parent
        trial = repro.Trial(
            self.runner,
            self.execute,
            root=work,
            tree=tree,
            parent=lambda d: None,
            seconds=self.seconds,
        )
        outcome, _ = trial.steps(work, tree, plan, time.monotonic() + self.seconds, log)
        return {repro.Outcome.PASSED: True, repro.Outcome.FAILED: False}.get(outcome)

    def run(self, tree: Path, logs: Path, checks: Iterable[Verify]) -> dict[str, bool | None]:
        """Returns each test and command by its key: True passed, False failed, None ran to
        neither. They run in the folder that holds `tree`, the only folder they may write, and
        log under `logs`."""
        self.prepare(tree)
        tracked(tree)
        logs.mkdir(parents=True, exist_ok=True)
        found: dict[str, bool | None] = {}
        for number, check in enumerate(checks, 1):
            log = logs / f"run-{number}.log"
            if check["kind"] == "test":
                found[key(check)] = self.test(check["test"], tree, log)
            elif check["kind"] == "command":
                found[key(check)] = self.command(check["argv"], tree, log)
        return found

    def checks(self, tree: Path, logs: Path) -> dict[str, bool | None]:
        """Returns the results of the suite's commands, each by its command line."""
        ran = self.run(tree, logs, [{"kind": "command", "argv": list(c)} for c in self.commands])
        return {k.removeprefix("command: "): v for k, v in ran.items()}
