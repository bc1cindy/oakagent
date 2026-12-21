"""The configuration in use, for `oakagent config`: config.json as loaded, with every default
filled in and the mode a command line forced. `config set` changes one key of it.

It holds no secret: the tokens and the model key come from the environment or from files the
configuration only names.
"""

import copy
import dataclasses
import datetime as dt
import enum
import json
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from oakagent import config
from oakagent.basis import disk, errors
from oakagent.config import Config
from oakagent.review import pipeline

# The shape `config --json` prints; see `cli._show`.
SCHEMA_VERSION = 1


def shown(settings: Config) -> dict[str, Any]:
    """Returns `settings` as JSON values, section by section."""
    return plain(settings)


def plain(value: Any) -> Any:
    """Returns `value` with dataclasses as objects, enums as their values, paths as text and sets
    sorted, so the result serializes to the same JSON on every run."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, set | frozenset):
        return sorted(plain(v) for v in value)
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def summary(found: Mapping[str, Any]) -> str:
    """Returns the configuration as text, one `section.key = value` line per setting."""
    return "\n".join(f"{key} = {value}" for key, value in flat(found))


def flat(value: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """Returns every leaf of `value` under its dotted key. An empty object or list counts as a
    leaf, so a setting left empty still gets a line."""
    if isinstance(value, Mapping) and value:
        return [pair for k, v in value.items() for pair in flat(v, f"{prefix}{k}.")]
    return [(prefix.removesuffix("."), value)]


def backup(path: Path, held: bytes) -> Path:
    """Writes `held`, what the config at `path` held, beside it as `config.json.bak-<UTC time>`
    with the config's mode, and returns the copy's path."""
    kept = path.with_name(f"config.json.bak-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%S.%fZ}")
    disk.replace(kept, held, mode=stat.S_IMODE(path.stat().st_mode))
    return kept


def assign(home: Path, key: str, text: str, *, recipe_ok: bool) -> dict[str, Any]:
    """Writes the dotted `key` of the home's config.json as `text`, read as JSON when it parses and
    as a string otherwise, once the whole result loads and its mode may run. The file before the
    change stays beside it as `config.json.bak-<UTC time>`. A change to the review recipe needs
    `recipe_ok` once the ledger holds a review, since no earlier review counts under the new recipe.
    Returns the key, its value before and after with the defaults filled in, the backup's name and
    whether the recipe changes."""
    path = home / "config.json"
    try:
        held = path.read_bytes()
        raw = json.loads(held)
    except FileNotFoundError:
        raise config.missing(path) from None
    except ValueError as error:
        raise errors.ConfigError(f"invalid JSON in {path}: {error}") from None
    try:
        value = json.loads(text)
    except ValueError:
        value = text
    before = config.parse(raw)
    changed = copy.deepcopy(raw)
    place(changed, key, value)
    after = config.parse(changed)
    config.confined(after)
    # Another prompts folder may hold other prompts, which the recipe digests.
    was, now = (pipeline.reviewed_behavior(c) | {"prompts": c.prompts} for c in (before, after))
    recipe = was != now
    if recipe and not recipe_ok and reviewed(home):
        raise errors.ConfigError(
            f"{key} changes the review recipe, so earlier reviews would no longer count: each open "
            "pull request waits for a push or tick.max_recipe_reviews_per_day; pass --recipe-ok "
            "to write it anyway",
            code="recipe",
        )
    mode = stat.S_IMODE(path.stat().st_mode)
    kept = backup(path, held)
    disk.replace(
        path, (json.dumps(changed, indent=2, ensure_ascii=False) + "\n").encode(), mode=mode
    )
    return {
        "key": key,
        "old": found(shown(before), key),
        "new": found(shown(after), key),
        "backup": kept.name,
        "recipe_changes": recipe,
    }


def place(raw: dict[str, Any], key: str, value: Any) -> None:
    """Sets the dotted `key` of `raw` to `value`, adding the objects on the way that are missing."""
    *parents, last = key.split(".")
    if not all((*parents, last)):
        raise errors.ConfigError(f"not a key: {key!r}")
    at = raw
    for depth, name in enumerate(parents):
        at = at.setdefault(name, {})
        if not isinstance(at, dict):
            raise errors.ConfigError(f"{'.'.join(parents[: depth + 1])} is not an object")
    at[last] = value


def found(value: Any, key: str) -> Any:
    """Returns the value under the dotted `key`, or None where there is none."""
    for name in key.split("."):
        if not isinstance(value, Mapping) or name not in value:
            return None
        value = value[name]
    return value


def reviewed(home: Path) -> bool:
    """Tells whether the home's ledger holds a review. Before the first one, a recipe change
    reviews nothing again, so `assign` writes it without `recipe_ok`."""
    return bool(disk.read(home / "state" / "state.json", {}).get("reviewed"))


def assigned(result: Mapping[str, Any]) -> str:
    """Writes the result of `assign` for a person."""
    line = f"{result['key']}: {result['old']!r} -> {result['new']!r} (backup {result['backup']})"
    if result["recipe_changes"]:
        line += "\nthe review recipe changes: earlier reviews no longer count"
    return line
