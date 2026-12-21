"""Variables oakagent reads: this process's environment, then the home's `env` file.

The file is read here and never exported, so no program oakagent starts inherits a key or a token.
"""

import os
import shlex
from pathlib import Path

from oakagent.basis import errors

_file: dict[str, str] = {}


def parse(text: str) -> dict[str, str]:
    """Returns the variables of an `env` file: one `NAME=value` a line, the value quoted as a shell
    quotes it or not at all. A blank line, a `#` comment and a leading `export` are skipped."""
    found = {}
    for number, line in enumerate(text.splitlines(), 1):
        try:
            words = shlex.split(line, comments=True)
        except ValueError as error:
            raise errors.ConfigError(f"env file line {number}: {error}") from error
        if words[:1] == ["export"]:
            words = words[1:]
        if not words:
            continue
        name, equals, value = words[0].partition("=")
        if len(words) > 1 or not equals or not name.isidentifier():
            raise errors.ConfigError(f"env file line {number} is not NAME=value")
        found[name] = value
    return found


def hold(path: Path) -> None:
    """Reads the `env` file at `path` for `get` to answer from. A missing file holds nothing."""
    global _file
    try:
        _file = parse(path.read_text())
    except FileNotFoundError:
        _file = {}
    except OSError as error:
        raise errors.ConfigError(f"cannot read {path}: {error.strerror or error}") from error


def get(name: str) -> str:
    """Returns the variable `name`, stripped: as this process's environment sets it, else as the
    `env` file does, else empty."""
    return os.environ.get(name, "").strip() or _file.get(name, "").strip()
