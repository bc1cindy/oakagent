"""Test runners: how a project's single test is named, run and kept inside its work directory."""

from collections.abc import Mapping
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Protocol

from oakagent.runners.cargo import Cargo
from oakagent.runners.configured import Configured
from oakagent.runners.go import Go
from oakagent.runners.javascript import JavaScript
from oakagent.runners.plan import Plan
from oakagent.runners.pytest import Pytest

__all__ = ["Cargo", "Configured", "Go", "JavaScript", "Plan", "Pytest", "Runner", "select"]


class Runner(Protocol):
    """A test runner the harness drives in the sandbox. `select` takes the repository's configured
    command, else the first built-in runner whose project is in the tree, and that runner runs
    every test of the review."""

    @property
    def name(self) -> str:
        """The runner's name as reports and refusals show it."""
        ...

    def applies(self, tree: Path) -> bool:
        """Returns whether the project files this runner needs are in `tree`."""
        ...

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan that runs the test the agent named, or None when the name names no
        test."""
        ...

    def env(self, work: Path) -> dict[str, str]:
        """Returns the variables added to each of the runner's commands. The built-in runners use
        them to keep caches and build output inside `work`."""
        ...

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether lines added to this file, in these runs of consecutive lines, are test
        code by the runner's own conventions."""
        ...


def configured(repos: Mapping[str, Configured], repo: str) -> Configured | None:
    """Returns the command configured for this repository: the one under the first pattern that
    matches its name."""
    return next((given for pattern, given in repos.items() if fnmatchcase(repo, pattern)), None)


def select(
    tree: Path, *, jobs: int, repo: str = "", repos: Mapping[str, Configured] | None = None
) -> Runner | None:
    """Returns the repository's configured command, else the first runner whose project is in the
    tree, or None."""
    given = configured(repos or {}, repo)
    if given is not None:
        return given
    for runner in (Cargo(jobs), Go(), Pytest(), JavaScript()):
        if runner.applies(tree):
            return runner
    return None
