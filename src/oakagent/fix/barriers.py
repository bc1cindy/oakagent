"""The hard barriers, which the harness decides alone, with no model. A change passes them when
it applies, keeps to the paths the criteria may touch, deletes or skips no test and removes no
assertion, makes the reproducing check pass, breaks no check that passed before it, and holds a
guard that fails without the rest of it.

The barrier on tests counts lines: an assertion rewritten to one that cannot fail passes it. The
judges read the change for that."""

import re
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Any, TypedDict

from oakagent.basis import diff
from oakagent.fix.criteria import Criterion

APPLIES = "applies"
SCOPE = "scope"
TESTS_KEPT = "tests kept"
REPRODUCED = "reproduced"
GUARD = "guard"
CHECK = "check: "
LOCKFILES = {
    "Cargo.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "poetry.lock",
    "go.sum",
    "flake.lock",
    "Gemfile.lock",
}
WORKFLOWS = ".github/workflows/"
SKIPS = re.compile(
    r"@pytest\.mark\.(?:skip|xfail)|\bpytest\.skip\(|@unittest\.skip|#\[ignore\]|\bt\.Skip\("
    r"|\.skip\(|\bxit\(|\bxdescribe\("
)
ASSERTS = re.compile(r"\bassert|\bexpect\(|\.should\b|\bt\.(?:Error|Fatal)")


class Barrier(TypedDict):
    """One barrier's outcome. `detail` gives the reason it broke, or a note it held with, such as
    `passes`."""

    passed: bool
    detail: str


def held(detail: str = "") -> Barrier:
    return {"passed": True, "detail": detail}


def broken(detail: str) -> Barrier:
    return {"passed": False, "detail": detail}


def testing(path: str) -> bool:
    """Returns whether a path is test code by the common conventions of the languages the runners
    know."""
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return (
        any(part in ("test", "tests", "__tests__") for part in parts[:-1])
        or name.startswith("test_")
        or re.search(r"(?:_test\.\w+|\.(?:test|spec)\.\w+)$", name) is not None
    )


def allowed(path: str, patterns: Sequence[str]) -> bool:
    """Returns whether `path` matches a glob of `patterns` or lies under one of them read as a
    directory."""
    return any(fnmatchcase(path, p) or path.startswith(p.rstrip("/") + "/") for p in patterns)


def _named(path: str, patterns: Sequence[str]) -> bool:
    """Returns whether a pattern names this file outright, as a lockfile or a workflow must be
    named."""
    return path in patterns


def modules(changed: Sequence[diff.File], patterns: Sequence[str]) -> dict[str, str]:
    """Returns the new files the change creates beside a file a criterion names but outside every
    criterion's paths, by stem. Such a module holds a criterion's logic in a repository that keeps
    such code in files of its own."""
    beside = {str(PurePosixPath(p).parent) for p in patterns if not any(c in p for c in "*?[")}
    return {
        PurePosixPath(f.new).stem: f.new
        for f in changed
        if f.old is None
        and f.new
        and not testing(f.new)
        # A workflow or a lockfile is in scope only by name, never as a neighbour.
        and not f.new.startswith(WORKFLOWS)
        and PurePosixPath(f.new).name not in LOCKFILES
        and not allowed(f.new, patterns)
        and str(PurePosixPath(f.new).parent) in beside
        and len(PurePosixPath(f.new).stem) >= 4
    }


def serves(file: diff.File, stems: Sequence[str]) -> bool:
    """Returns whether `file` only serves a new module. It does when it is a new test named after
    the module, or an existing file whose every added line names a module and whose every removed
    line comes back with only that name added, as in a package list."""
    path = file.path or ""
    if path.startswith(WORKFLOWS) or PurePosixPath(path).name in LOCKFILES:
        return False
    if testing(path) and file.old is None:
        return any(stem in PurePosixPath(path).stem for stem in stems)
    lines = list(file.lines())
    gained = [line.text for line in lines if line.kind is diff.Kind.ADDED]
    lost = [line.text for line in lines if line.kind is diff.Kind.REMOVED]

    def without(text: str) -> str:
        return " ".join(word for word in text.split() if not any(stem in word for stem in stems))

    return (
        bool(gained)
        and all(any(stem in text for stem in stems) for text in gained)
        and all(" ".join(text.split()) in map(without, gained) for text in lost)
    )


def scope(
    patch: str, criteria: Sequence[Criterion], most: int, cited: Sequence[str] = ()
) -> Barrier:
    """Holds when the change is text that touches only the paths its criteria name, within `most`
    lines. A workflow or a lockfile is in scope only when a criterion names it outright. A new
    module beside a named file is in scope too, with a new test named after it and lines elsewhere
    that only list it. So is a file in `cited`, which the judges said the change must touch."""
    if not patch.strip():
        return broken("the change is empty")
    if "GIT binary patch" in patch or re.search(r"^Binary files ", patch, re.M):
        return broken("the change holds a binary file")
    patterns = [p for c in criteria for p in c["paths"]]
    changed = list(diff.files(patch))
    new = modules(changed, patterns)
    stems = sorted(new)
    problems, size = [], 0
    for file in changed:
        size += sum(line.kind is not diff.Kind.CONTEXT for line in file.lines())
        if file.path in new.values() or (stems and serves(file, stems)):
            continue
        for path in sorted(file.names):
            if not allowed(path, patterns) and path not in cited:
                problems.append(f"{path} is outside every criterion's paths")
            elif path.startswith(WORKFLOWS) and not _named(path, patterns):
                problems.append(f"{path} is a CI workflow no criterion names")
            elif PurePosixPath(path).name in LOCKFILES and not _named(path, patterns):
                problems.append(f"{path} is a lockfile no criterion names")
    if size > most:
        problems.append(f"the change spans {size} lines, more than {most}")
    return broken("; ".join(problems)) if problems else held(f"{size} lines")


def tests_kept(patch: str) -> Barrier:
    """Holds when the change deletes no test file, skips no test and leaves no test file with fewer
    assertions."""
    problems = []
    for file in diff.files(patch):
        path = file.path or ""
        added = [line.text for line in file.lines() if line.kind is diff.Kind.ADDED]
        removed = [line.text for line in file.lines() if line.kind is diff.Kind.REMOVED]
        if file.new is None and file.old and testing(file.old):
            problems.append(f"{file.old} is a test file the change deletes")
        if any(SKIPS.search(text) for text in added):
            problems.append(f"{path} gains a skipped test")
        if testing(path) and sum(map(bool, map(ASSERTS.search, removed))) > sum(
            map(bool, map(ASSERTS.search, added))
        ):
            problems.append(f"{path} loses assertions")
    return broken("; ".join(problems)) if problems else held()


def reproduced(after: bool | None) -> Barrier:
    """Holds when the check the request names, which failed before the change, passes with it."""
    if after:
        return held("passes with the change")
    return broken("still fails with the change" if after is False else "did not run to a result")


def alone(patch: str, guard: Criterion) -> str:
    """Returns the part of `patch` that touches the guard's paths, the guard without the rest of
    the change."""
    return "".join(f.text for f in diff.files(patch) if ruling(f, guard))


def rest(patch: str, guard: Criterion) -> str:
    """Returns the part of `patch` that `alone` leaves out, the change without its guard."""
    return "".join(f.text for f in diff.files(patch) if not ruling(f, guard))


def ruling(file: diff.File, guard: Criterion) -> bool:
    """Returns whether `file` touches the guard's paths."""
    return any(allowed(n, guard["paths"]) for n in file.names)


def guarded(whole: bool | None, without: bool | None) -> Barrier:
    """Holds when the guard's check passes with the whole change and fails with the guard's own
    files alone on the base, so it stops what the request reported."""
    if whole is not True:
        return broken("the guard's check does not pass with the whole change")
    if without is None:
        return broken("the guard's files alone did not apply to the base or ran to no result")
    if without:
        return broken("the guard's check passes on the base without the rest, so it stops nothing")
    return held("fails without the rest of the change and passes with it")


def regressions(base: Mapping[str, bool | None], after: Mapping[str, bool | None]) -> dict:
    """Returns one barrier per check. A check that passed before the change must pass with it. A
    check that failed before the change too is recorded, not held against the change."""
    found: dict[str, Barrier] = {}
    for command, before in base.items():
        now = after.get(command)
        if now:
            found[CHECK + command] = held("passes")
        elif before:
            found[CHECK + command] = broken("passed before the change and does not with it")
        else:
            found[CHECK + command] = held("failed before the change too")
    return found


def failed(barriers: Mapping[str, Barrier]) -> list[str]:
    """Returns the names of the broken barriers, in their order in `barriers`."""
    return [name for name, barrier in barriers.items() if not barrier["passed"]]


def passed(barriers: Mapping[str, Any]) -> set[str]:
    """Returns the names of the barriers that held."""
    return {name for name, barrier in barriers.items() if barrier["passed"]}
