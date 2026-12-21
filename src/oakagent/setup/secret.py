"""Secrets given on standard input, for `oakagent secret set`, so a value never appears in a
command line, a log or the output."""

import dataclasses
from pathlib import Path
from typing import IO, Any

from oakagent import config
from oakagent.basis import disk, errors
from oakagent.runtimes import configured

# The shape `secret set` prints; see `cli._show`.
SCHEMA_VERSION = 1


@dataclasses.dataclass(frozen=True)
class Kind:
    """A secret `secret set` writes: the config key that names its file, or None for a file the
    home always holds, and the file in the home it takes when that key is unset."""

    key: str | None
    default: str


NAMES = {
    "github-token": Kind(None, "github-token"),
    "model-key": Kind("agents.provider.api_key_file", "model-key"),
    "claude-token": Kind("crosscheck.claude_token_file", "claude-token"),
}


def write(path: Path, value: str) -> None:
    """Writes `value` and a newline at `path` with the mode of a secret in its folder: 0600, or
    0640 under a default ACL."""
    disk.replace(path, (value + "\n").encode(), secret=True)


def read(stream: IO[str]) -> str:
    """Returns the value on `stream` without its one trailing newline. An empty value, or one that
    spans lines, raises `ConfigError` without quoting it."""
    value = stream.read().removesuffix("\n").removesuffix("\r")
    if not value.strip():
        raise errors.ConfigError("no value on standard input")
    if "\n" in value or "\r" in value:
        raise errors.ConfigError("the value on standard input spans more than one line")
    return value


def put(home: Path, name: str, value: str) -> dict[str, Any]:
    """Writes the secret `name` to the file the configuration names for it, else to its file in
    the home, which then gets named through `config set` with its backup. A relative path is
    the home's, as `config.rooted` reads it. Returns the name, the
    path, whether a file was replaced and that `config set` result, or None."""
    kind = NAMES.get(name)
    if kind is None:
        raise errors.ConfigError(f"unknown secret {name!r}; choose one of {', '.join(NAMES)}")
    named = None
    if kind.key:
        settings = configured.shown(config.load(home / "config.json"))
        named = configured.found(settings, kind.key)
    path = home / Path(named or kind.default).expanduser()
    replaced = path.exists()
    write(path, value)
    change = None
    if kind.key and not named:
        change = configured.assign(home, kind.key, kind.default, recipe_ok=False)
    return {"name": name, "path": str(path), "replaced": replaced, "config": change}
