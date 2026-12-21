"""A repository's own test command, from the configuration, for a project no runner knows."""

import dataclasses
import re
import shlex
from fnmatch import fnmatchcase
from pathlib import Path

from oakagent.basis import errors, process
from oakagent.runners.plan import Plan

# A test name goes into the command as one word: never a flag, never a line or a fence.
NAME = re.compile(r"[^\s`-][^\n`]{0,199}")
# Interpreters, and the flags that make them run code given on their command line.
INTERPRETERS = re.compile(r"(?:python|pypy|node|deno|bun|perl|ruby|php|lua|pwsh|tclsh)[\d.]*")
INLINE = {"-c", "-e", "-E", "-r", "-p", "--eval", "--print", "-Command"}


@dataclasses.dataclass(frozen=True, slots=True)
class Configured:
    """A repository's test command.

    `files` are the patterns of the files a reproducing test may add lines to. `test` runs one
    test, with `{test}` where its name goes. `ran` is a pattern, also with `{test}`, that the run's
    output matches only when it ran that test. `build`, when set, must succeed first. `failed`
    holds the exit statuses that mean the test failed."""

    test: str
    ran: str
    build: str = ""
    failed: tuple[int, ...] = (1,)
    fence: str = ""
    files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        words = shlex.split(self.test)
        if "{test}" not in self.test or not words:
            raise errors.ConfigError("runners.repos.*.test must hold {test}")
        head = Path(words[0]).name
        if head in process.SHELLS or (INTERPRETERS.fullmatch(head) and INLINE & set(words[1:])):
            raise errors.ConfigError("runners.repos.*.test runs a command, not a shell")
        if not self.failed or any(not 0 < code < 256 for code in self.failed):
            raise errors.ConfigError("runners.repos.*.failed must list exit statuses 1 to 255")
        if not re.fullmatch(r"[\w+-]*", self.fence):
            raise errors.ConfigError("runners.repos.*.fence must be a language name")
        try:
            re.compile(self.ran.replace("{test}", "t"))
        except re.error as error:
            raise errors.ConfigError(f"runners.repos.*.ran is not a pattern: {error}") from None
        if "{test}" not in self.ran:
            raise errors.ConfigError("runners.repos.*.ran must hold {test}")

    @property
    def name(self) -> str:
        """The phrase refusals and reports use for a repository's own command, which has no name of
        its own."""
        return "the configured command"

    def applies(self, tree: Path) -> bool:
        """Returns True: the configuration chose this command for the repository, whatever its tree
        holds."""
        return True

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan that puts `test` into the command as one word. A name that could be a
        flag, or holds a newline or a backtick, names no test."""
        if NAME.fullmatch(test) is None:
            return None
        words = shlex.split(self.test)
        ran = re.compile(self.ran.replace("{test}", re.escape(test)), re.M)
        failed = frozenset(self.failed)

        def result(name: str, code: int, output: str, report: Path) -> bool | None:
            # A command no runner knows reports the test it ran only in its output.
            if ran.search(output) is None:
                return None
            return True if code == 0 else False if code in failed else None

        return Plan(
            test=test,
            run=lambda test: [word.replace("{test}", test) for word in words],
            result=result,
            fence=self.fence,
            steps=(tuple(shlex.split(self.build)),) if self.build.strip() else (),
            failed=failed,
        )

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether `path` matches a pattern of `files`. With no `files`, no line is test
        code, so no test can be proven."""
        return any(fnmatchcase(path, pattern) for pattern in self.files)

    def env(self, work: Path) -> dict[str, str]:
        """Returns no variables, since oakagent knows neither the command's caches nor its build
        output."""
        return {}
