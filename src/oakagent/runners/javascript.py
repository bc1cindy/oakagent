"""JavaScript and TypeScript projects tested with jest or vitest, installed by the package
manager their lockfile names, with no install scripts."""

import json
import re
from pathlib import Path

from oakagent.runners.plan import Plan, report

# The test file, then the test's full name: its describe blocks and its own, joined by spaces.
ID = re.compile(r"([\w.@][\w.@-]*(?:/[\w.@-]+)*\.[cm]?([jt])sx?)::([^\s`][^\n`]*)")
TOOLS = ("vitest", "jest")
RAN = {"passed", "failed"}
SOURCE = re.compile(r"\.[cm]?[jt]sx?$")
TEST_NAME = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")


def _escaped(name: str) -> str:
    return re.sub(r"[\\^$.*+?()[\]{}|/]", r"\\\g<0>", name)


def _manager(tree: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Returns the command that installs the lockfile's pinned packages, and the prefix that runs
    a tool it installed."""
    if (tree / "pnpm-lock.yaml").is_file():
        return ("pnpm", "install", "--frozen-lockfile", "--ignore-scripts"), ("pnpm", "exec")
    if (tree / "yarn.lock").is_file():
        if (tree / ".yarnrc.yml").is_file():
            return ("yarn", "install", "--immutable", "--mode=skip-build"), ("yarn", "run")
        return ("yarn", "install", "--frozen-lockfile", "--ignore-scripts"), ("yarn", "run")
    verb = "ci" if (tree / "package-lock.json").is_file() else "install"
    return ("npm", verb, "--ignore-scripts", "--no-audit", "--no-fund"), ("npx", "--no-install")


def assertions(name: str, code: int, output: str, path: Path) -> bool | None:
    """Returns whether the one test the JSON report shows run passed; the plan skips the other
    tests by name. Returns None unless exactly one test ran."""
    try:
        found = json.loads(report(path) or "null")
    except (ValueError, RecursionError):
        return None
    suites = found.get("testResults") if isinstance(found, dict) else None
    statuses = [
        result.get("status")
        for suite in suites or ()
        if isinstance(suite, dict)
        for result in suite.get("assertionResults") or ()
        if isinstance(result, dict)
    ]
    ran = [status for status in statuses if status in RAN]
    return ran[0] == "passed" if len(ran) == 1 else None


class JavaScript:
    """The runner for a project whose `package.json` declares vitest or jest, vitest first when it
    declares both. Packages are installed from the lockfile with install scripts off."""

    name = "javascript"

    def tool(self, tree: Path) -> str | None:
        """Returns the test tool `package.json` declares, or None when it declares neither or cannot
        be read."""
        try:
            package = json.loads((tree / "package.json").read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(package, dict):
            return None
        declared = {
            name
            for field in ("devDependencies", "dependencies")
            if isinstance(package.get(field), dict)
            for name in package[field]
        }
        return next((tool for tool in TOOLS if tool in declared), None)

    def applies(self, tree: Path) -> bool:
        """Returns whether `package.json` declares vitest or jest."""
        return self.tool(tree) is not None

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan for a test named `file::full name`, the full name being its describe
        blocks and its own joined by spaces. The JSON report goes to a file, out of reach of the
        output a test's own code prints."""
        found = ID.fullmatch(test)
        tool = self.tool(tree)
        if found is None or tool is None or ".." in test.split("::")[0].split("/"):
            return None
        path, kind, name = found.groups()
        install, run = _manager(tree)
        # A full name ends the pattern; vitest puts the file's name before it.
        pattern = f"(^| ){_escaped(name.strip())}$"
        if tool == "vitest":
            argv = [*run, "vitest", "run", path, "-t", pattern, "--reporter=json"]
        else:
            argv = [*run, "jest", "--ci", "--json", "--runTestsByPath", path, "-t", pattern]
        return Plan(
            test=test,
            run=lambda test: argv,
            result=assertions,
            fence="typescript" if kind == "t" else "javascript",
            # The report goes to a file, not to the output a test's own code can print to.
            reported=lambda report: [f"--outputFile={report}"],
            steps=(install,),
        )

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether `path` is a `.test` or `.spec` source file or lies under a `__tests__`
        folder."""
        *folders, name = path.split("/")
        if SOURCE.search(name) is None:
            return False
        return TEST_NAME.search(name) is not None or "__tests__" in folders

    def env(self, work: Path) -> dict[str, str]:
        """Returns the variables that keep npm, pnpm and yarn caches inside `work` and keep yarn's
        install scripts off."""
        return {
            "CI": "1",
            "npm_config_cache": str(work / "npm-cache"),
            "npm_config_store_dir": str(work / "pnpm-store"),
            "YARN_CACHE_FOLDER": str(work / "yarn-cache"),
            "YARN_ENABLE_SCRIPTS": "0",
        }
