"""The systemd units, in the user's scope or the system's, that run a home, for `check`.

A unit installed by hand, such as a system service with `User=` and a wrapper script, runs the
home as well as the user service `service install` writes. Its environment, not the shell running
`check`, holds the token and the key, so `check` asks which variables it sets. It reads variable
names only, never their values.
"""

import dataclasses
import re
import shlex
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

# Returns what `systemctl` printed on stdout for these arguments, or "" when it could not run.
Systemctl = Callable[[Sequence[str]], str]
SCOPES = ("user", "system")
# A wrapper script larger than this is not a script that names a home.
WRAPPER_BYTES = 1 << 16


def systemctl(arguments: Sequence[str]) -> str:
    """Returns what `systemctl` printed on stdout for `arguments`, whatever its exit status, or ""
    when it could not run."""
    try:
        done = subprocess.run(
            ["systemctl", *arguments], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout


@dataclasses.dataclass(frozen=True)
class Unit:
    """A service unit that runs the home: its name and scope, the variables its `Environment=`
    lines set, its `EnvironmentFile=` files, and the state of its timer, or of the service itself
    when it has no timer."""

    name: str
    scope: str
    variables: frozenset[str]
    files: tuple[str, ...]
    timer: bool
    active: bool
    exported: frozenset[str] = frozenset()

    def provides(self, variable: str) -> str | None:
        """Returns how the unit sets `variable`, or None when it does not: through `Environment=`,
        an `EnvironmentFile=` that names it or that this user cannot read, or an assignment in
        its `ExecStart` script."""
        if variable in self.variables:
            return "Environment="
        if variable in self.exported:
            return "its ExecStart script"
        for file in self.files:
            names = _names(Path(file))
            if names is None or variable in names:
                return "EnvironmentFile"
        return None

    def described(self) -> str:
        """Returns the unit's name, scope and state for a person."""
        state = "active" if self.active else "inactive"
        what = "whose timer" if self.timer else "which"
        return f"the {self.scope} unit {self.name}, {what} is {state}"


def running(home: Path, run: Systemctl = systemctl) -> list[Unit]:
    """Returns the `oakagent*.service` units in either scope whose unit file, drop-ins or
    `ExecStart` script name `home`."""
    named = re.compile(re.escape(str(home)) + r"(?![\w.-])")
    real = home.resolve()
    found = []
    for scope in SCOPES:
        where = ["--user"] if scope == "user" else []
        listed = run([*where, "list-unit-files", "oakagent*.service", "--no-legend", "--plain"])
        for name in sorted({line.split()[0] for line in listed.splitlines() if line.strip()}):
            text = run([*where, "cat", name])
            settings = _settings(text)
            scripts = [_script(value) for value in settings.get("ExecStart", [])]
            if not any(named.search(b) or _reaches(b, real) for b in (text, *scripts)):
                continue
            timer = name.removesuffix(".service") + ".timer"
            has_timer = bool(run([*where, "list-unit-files", timer, "--no-legend"]).strip())
            state = run([*where, "is-active", timer if has_timer else name]).strip()
            variables = {
                pair.split("=", 1)[0]
                for value in settings.get("Environment", [])
                for pair in _split(value)
                if "=" in pair
            }
            files = tuple(v.removeprefix("-") for v in settings.get("EnvironmentFile", []))
            exported = frozenset(m for body in scripts for m in _ASSIGNED.findall(body))
            found.append(
                Unit(
                    name, scope, frozenset(variables), files, has_timer, state == "active", exported
                )
            )
    return found


# A shell assignment at the start of a line, exported or not: `export NAME=` or `NAME=`.
_ASSIGNED = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=", re.MULTILINE)
_ABSOLUTE = re.compile(r"/[^\s\"';|&<>()]+")


def _reaches(text: str, real: Path) -> bool:
    """Tells whether an absolute path in `text` is the home `real` or lies inside it once links
    resolve, so a unit that names the home through a symbolic link still counts."""
    for found in _ABSOLUTE.findall(text):
        try:
            resolved = Path(found).resolve()
        # A path no file system can hold, such as one with a NUL, names nothing.
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved == real or real in resolved.parents:
            return True
    return False


def _settings(text: str) -> dict[str, list[str]]:
    """Returns each `Key=value` of a unit and its drop-ins, as `systemctl cat` prints them."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        found.setdefault(key.strip(), []).append(value.strip())
    return found


def _split(value: str) -> list[str]:
    try:
        return shlex.split(value)
    except ValueError:
        return value.split()


def _script(command: str) -> str:
    """Returns the text of the program an `ExecStart=` runs when it is a small readable script,
    else ""."""
    words = _split(command)
    if not words:
        return ""
    path = Path(words[0].lstrip("-@+!:"))
    try:
        if not path.is_file() or path.stat().st_size > WRAPPER_BYTES:
            return ""
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _names(path: Path) -> set[str] | None:
    """Returns the variable names an environment file sets, none for a missing file, which systemd
    skips or refuses, and None for one this user cannot read."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    names = set()
    for line in lines:
        line = line.strip().removeprefix("export ").strip()
        if line and not line.startswith(("#", ";")) and "=" in line:
            names.add(line.split("=", 1)[0].strip())
    return names
