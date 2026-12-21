"""Go modules, tested with `go test`."""

import json
import re
from pathlib import Path

from oakagent.runners.plan import Plan

# A test function, after the folder of its package below the module's root.
ID = re.compile(r"(?:([\w.-]+(?:/[\w.-]+)*)/)?((?:Test|Example|Fuzz)\w*)")
ENDED = {"pass": True, "fail": False, "skip": None}


def events(name: str, code: int, output: str, report: Path) -> bool | None:
    """Returns whether the test passed, from the one pass or fail `go test -json` reports for it.
    Returns None for a skip, or when the output holds no single verdict."""
    found = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get("Test") == name and event.get("Action") in ENDED:
            found.append(ENDED[event["Action"]])
    return found[0] if len(found) == 1 else None


class Go:
    """The runner for a Go module, tested with `go test -json` and no timeout of its own, so a hang
    ends at the harness's timeout as unfinished rather than failed."""

    name = "go"

    def applies(self, tree: Path) -> bool:
        """Returns whether `tree` has a `go.mod` at its root."""
        return (tree / "go.mod").is_file()

    def plan(self, tree: Path, test: str) -> Plan | None:
        """Returns the plan for a `Test`, `Example` or `Fuzz` function, after the folder of its
        package below the module's root. A folder with `..` names no test."""
        found = ID.fullmatch(test)
        if found is None or ".." in test.split("/"):
            return None
        folder, name = found.groups()
        package = f"./{folder}" if folder else "."
        return Plan(
            test=name,
            # The run sets no timeout of its own, so a hang ends at the harness's timeout as
            # unfinished, not failed.
            run=lambda name: [
                *("go", "test", "-json", "-count=1", "-timeout=0", "-run", f"^{name}$", package)
            ],
            result=events,
            fence="go",
            listing=("go", "test", "-list", f"^{name}$", package),
            pick=lambda listed: name if listed.splitlines().count(name) == 1 else None,
        )

    def tests(self, path: str, runs: list[list[str]]) -> bool:
        """Returns whether `path` is a `_test.go` file."""
        return path.endswith("_test.go")

    def env(self, work: Path) -> dict[str, str]:
        """Returns the environment that puts builds and modules inside the work directory, with
        the toolchain installed."""
        return {
            "GOCACHE": str(work / "go-build"),
            "GOMODCACHE": str(work / "go-mod"),
            "GOFLAGS": "-modcacherw",
            "GOTOOLCHAIN": "local",
        }
