"""Rust projects, built and tested with cargo, or with nextest where the project configures it."""

import re
from pathlib import Path

from oakagent.runners.plan import Plan

PATH = r"(?:r#)?\w+(?:::(?:r#)?\w+)*"
# A test's path within its crate, after the package that holds it in a workspace.
ID = re.compile(rf"(?:(\w[\w-]*)/)?({PATH})")
# The line libtest prints for each test `--list` finds; a doc test's name has spaces.
LISTED = re.compile(rf"^({PATH}): test$", re.M)
# libtest's line for a test it ran; a test's own output is captured apart from it.
LIBTEST = re.compile(rf"^test ({PATH})(?: - should panic)? \.\.\. (ok|FAILED|ignored)$", re.M)
# nextest right-aligns a status in twelve columns before the time, the binary and the test.
NEXTEST = re.compile(
    rf"^ *(?:TRY \d+ )?([A-Z][A-Z-]*) +\[[^\]]*\] +(?:\([^)]*\) +)?\S+ +({PATH})$", re.M
)
NEXTEST_PASSED = {"PASS", "LEAK"}
# Statuses that report progress, not a verdict, and statuses of a test that did not run to its end.
NEXTEST_PROGRESS = {"SLOW", "START", "RETRY", "TRMNTG"}
NEXTEST_UNFINISHED = {"SKIP", "TIMEOUT", "TMT", "FLAKY"}


def libtest(path: str, code: int, output: str, report: Path) -> bool | None:
    """Returns libtest's verdict on the test at `path`. Returns None unless the output holds
    exactly one result line for it and that line says `ok` or `FAILED`, so an ignored test proves
    nothing."""
    found = [status for name, status in LIBTEST.findall(output) if name == path]
    return {"ok": True, "FAILED": False}.get(found[0]) if len(found) == 1 else None


def nextest(path: str, code: int, output: str, report: Path) -> bool | None:
    """Returns nextest's verdict on the test at `path`, or None when it did not run to its end.
    Every status outside `NEXTEST_PASSED` is a failure: FAIL, SIGSEGV, ABORT, LEAK-FAIL..."""
    verdicts = set()
    for status, name in NEXTEST.findall(output):
        if name != path or status in NEXTEST_PROGRESS:
            continue
        if status in NEXTEST_UNFINISHED:
            return None
        verdicts.add(status in NEXTEST_PASSED)
    return verdicts.pop() if len(verdicts) == 1 else None


# Rust's tokens, as far as finding a brace needs them; the scanner refuses what it cannot read.
WORD = re.compile(r"[A-Za-z_]\w*")
NUMBER = re.compile(r"\d[\w]*(?:\.\d[\w]*)?")
ESCAPE = r"\\(?:x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]{1,6}\}|[nrt0\\'\"])"
CHAR = re.compile(rf"'(?:{ESCAPE}|[^'\\\n\r\t])'")
LIFETIME = re.compile(r"'[A-Za-z_]\w*(?!')")
# Literal prefixes: raw strings with any number of #, byte and C strings, byte characters.
RAW_PREFIXES = {"r", "br", "cr"}
STRING_PREFIXES = {"b", "c"}
PUNCTUATION = set("()[];:,.=<>!&|+-*/%^~?@#$")
MODULE = re.compile(r"\s*mod\s+\w+\s*\{")


def _string(code: str, at: int) -> int | None:
    """Returns the index just past the string whose quote opens at `at`, honouring escapes."""
    at += 1
    while at < len(code) and code[at] != '"':
        at += 2 if code[at] == "\\" else 1
    return at + 1 if at < len(code) else None


def _comment(code: str, at: int) -> int | None:
    """Returns the index just past the block comment, doc comments included, that opens at `at`.
    Block comments nest."""
    nested, at = 1, at + 2
    while at < len(code) and nested:
        if code.startswith("/*", at):
            nested, at = nested + 1, at + 2
        elif code.startswith("*/", at):
            nested, at = nested - 1, at + 2
        else:
            at += 1
    return None if nested else at


def _prefixed(code: str, at: int, word: str) -> int | None:
    """Returns the index just past the literal that `word`, ending at `at`, prefixes: a raw
    string, a byte or C string, or a byte character. Returns `at` itself when the word prefixes
    nothing."""
    following = code[at : at + 1]
    if word in RAW_PREFIXES and following in ('"', "#"):
        hashes = len(code[at:]) - len(code[at:].lstrip("#"))
        opening = at + hashes
        if code[opening : opening + 1] != '"':
            # r#name is a raw identifier; any other # after a prefix is not Rust.
            name = WORD.match(code, opening) if word == "r" and hashes == 1 else None
            return name.end() if name else None
        close = code.find('"' + "#" * hashes, opening + 1)
        return None if close < 0 else close + 1 + hashes
    if word in STRING_PREFIXES and following == '"':
        return _string(code, at)
    if word == "b" and following == "'":
        char = CHAR.match(code, at)
        return char.end() if char else None
    # Any other word right before a quote or a # is a prefix Rust reserves.
    return None if following in ('"', "'") or code.startswith('#"', at) else at


def closing(code: str) -> int | None:
    """Returns the index just past the brace that closes the first one `code` opens, reading past
    comments and every literal. Returns None when no brace closes it, a literal never ends, or the
    scanner meets anything it cannot classify with certainty."""
    depth, at, size = 0, 0, len(code)
    while at < size:
        c = code[at]
        if c in " \t\n":
            at += 1
        elif code.startswith("//", at):
            end = code.find("\n", at)
            at = size if end < 0 else end
        elif code.startswith("/*", at):
            found = _comment(code, at)
            if found is None:
                return None
            at = found
        elif word := WORD.match(code, at):
            found = _prefixed(code, word.end(), word.group())
            if found is None:
                return None
            at = found
        elif number := NUMBER.match(code, at):
            at = number.end()
        elif c == '"':
            found = _string(code, at)
            if found is None:
                return None
            at = found
        elif c == "'":
            literal = CHAR.match(code, at) or LIFETIME.match(code, at)
            if literal is None:
                return None
            at = literal.end()
        elif c == "{":
            depth, at = depth + 1, at + 1
        elif c == "}":
            depth, at = depth - 1, at + 1
            if depth == 0:
                return at
            if depth < 0:
                return None
        elif c in PUNCTUATION and not code.startswith('#"', at):
            at += 1
        else:
            return None
    return None


def test_module(run: list[str]) -> bool:
    """Returns whether a run of added lines is one whole `#[cfg(test)]` module and nothing
    more."""
    lines = list(run)
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines or lines[0].strip() != "#[cfg(test)]":
        return False
    code = "\n".join(lines[1:])
    end = closing(code) if MODULE.match(code) else None
    return end is not None and not code[end:].strip()


class Cargo:
    """The runner for a tree with a `Cargo.toml`. It uses nextest only where `.config/nextest.toml`
    exists, and runs ignored tests too, since skipping one would read as a pass."""

    name = "cargo"

    def __init__(self, jobs: int):
        self.jobs = max(1, jobs)

    def applies(self, tree: Path) -> bool:
        """Returns whether `tree` has a `Cargo.toml` at its root."""
        return (tree / "Cargo.toml").is_file()

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan for a test named by its path within its crate, after `package/` in a
        workspace. A path without its modules runs when the listing finds exactly one test ending in
        it."""
        found = ID.fullmatch(test)
        if found is None:
            return None
        package, name = found.groups()
        where = ("-p", package) if package else ()
        uses = (tree / ".config/nextest.toml").is_file()

        def pick(listed: str) -> str | None:
            # A suffix keeps a module path optional; the test runs by its full path.
            ours = [p for p in LISTED.findall(listed) if p == name or p.endswith("::" + name)]
            return ours[0] if len(ours) == 1 else None

        def run(path: str) -> list[str]:
            # An ignored test runs too: skipping it would read as passing.
            if uses:
                return [
                    "cargo",
                    "nextest",
                    "run",
                    *where,
                    "--run-ignored",
                    "all",
                    path,
                    "--",
                    "--exact",
                ]
            return ["cargo", "test", *where, path, "--", "--exact", "--include-ignored"]

        return Plan(
            test=name,
            run=run,
            result=nextest if uses else libtest,
            fence="rust",
            steps=(("cargo", "nextest", "--version"),) if uses else (),
            listing=("cargo", "test", *where, name, "--", "--list"),
            pick=pick,
            # cargo exits 101 when a test fails, nextest 100.
            failed=frozenset({100 if uses else 101}),
        )

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether the lines are an integration test or bench, or a module of tests the
        patch adds whole to a source file, compiled only for tests."""
        *folders, name = path.split("/")
        if not name.endswith(".rs"):
            return False
        return bool({"tests", "benches"} & set(folders)) or all(map(test_module, runs))

    def env(self, work: Path) -> dict[str, str]:
        """Returns the environment that puts builds inside the work directory and bounds their jobs,
        which bounds the peak memory of several builds at once."""
        return {"CARGO_TARGET_DIR": str(work / "cargo-target"), "CARGO_BUILD_JOBS": str(self.jobs)}
