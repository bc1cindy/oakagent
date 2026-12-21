"""Python projects tested with pytest, in the environment `uv.lock` pins where there is one."""

import re
from pathlib import Path
from xml.etree import ElementTree

from oakagent.runners.plan import Plan, report

# A node ID: the file, then the class if any, then the test function.
ID = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.py(?:::\w+){1,2}")
MARKERS = {
    "pytest.ini": "",
    "conftest.py": "",
    "tests/conftest.py": "",
    "pyproject.toml": "pytest",
    "setup.cfg": "[tool:pytest]",
    "tox.ini": "[pytest]",
}
# A verbosity set outright, after whatever `addopts` asks for, so a listing names each node.
QUIET = ("--verbosity=-1", "-p", "no:cacheprovider")
# pytest exits 4 for a node it cannot find, 5 when it collects nothing.
UNLISTED = frozenset({4, 5})


def junit(name: str, code: int, output: str, path: Path) -> bool | None:
    """Returns whether the one test case the JUnit report holds passed, or None when it was
    skipped, expected to fail, or broke in its setup."""
    text = report(path)
    try:
        cases = list(ElementTree.fromstring(text).iter("testcase")) if text else []
    except ElementTree.ParseError:
        return None
    if len(cases) != 1:
        return None
    marks = {child.tag for child in cases[0]}
    if marks & {"skipped", "error"}:
        return None
    return "failure" not in marks


class Pytest:
    """The runner for a project that configures pytest. With a `uv.lock`, tests run in the
    environment `uv sync --frozen` installs, otherwise with the `python3` on the agents' path."""

    name = "pytest"

    def applies(self, tree: Path) -> bool:
        """Returns whether the tree configures pytest: a `pytest.ini`, a `conftest.py` at the root
        or in `tests/`, or a pytest section in `pyproject.toml`, `setup.cfg` or `tox.ini`."""
        return any(
            (tree / name).is_file() and marker in (tree / name).read_text(errors="replace")
            for name, marker in MARKERS.items()
        )

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan for a test named by its pytest node ID. The listing must collect exactly
        that node."""
        if ID.fullmatch(test) is None or ".." in test.split("/"):
            return None
        locked = (tree / "uv.lock").is_file()
        python = ("uv", "run", "--frozen", "--no-sync", "python") if locked else ("python3",)
        pytest = (*python, "-m", "pytest", *QUIET)
        return Plan(
            test=test,
            run=lambda test: [*pytest, test],
            result=junit,
            fence="python",
            reported=lambda path: [f"--junitxml={path}"],
            steps=(("uv", "sync", "--frozen"),) if locked else (),
            listing=(*pytest, "--collect-only", test),
            pick=lambda listed: test if listed.splitlines().count(test) == 1 else None,
            unlisted=UNLISTED,
        )

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether `path` follows pytest's naming, `test_*.py` or `*_test.py`, or lies under
        a `tests` folder."""
        *folders, name = path.split("/")
        if not name.endswith(".py") or name == "__init__.py":
            return False
        return name.startswith("test_") or name.endswith("_test.py") or "tests" in folders

    def env(self, work: Path) -> dict[str, str]:
        """Returns the variables that keep uv's cache and Python installs inside `work` and keep
        Python from writing bytecode into the tree."""
        return {
            "PYTHONDONTWRITEBYTECODE": "1",
            "UV_CACHE_DIR": str(work / "uv-cache"),
            "UV_PYTHON_INSTALL_DIR": str(work / "uv-python"),
        }
