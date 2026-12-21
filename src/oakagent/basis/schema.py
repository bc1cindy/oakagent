"""The structure a stage's output must have, as a subset of JSON Schema: checked with errors that
name the place, the value it needs and the value it has, after a conservative normalization.

Two keywords of our own drive the normalization: `x-aliases` maps a property to the other names
an agent writes it under, and `x-ids` gives the prefix of the IDs an array's objects get when they
have none. `shown` strips both from the copy an agent reads."""

import copy
from collections.abc import Mapping
from typing import Any

type Schema = Mapping[str, Any]

TYPES: dict[str, str] = {
    "object": "an object",
    "array": "an array",
    "string": "a string",
    "integer": "an integer",
    "number": "a number",
    "boolean": "true or false",
    "null": "null",
}
MOST_ERRORS = 8


def kind(value: Any) -> str:
    """Returns the JSON type of `value`. A whole float is a number, never an integer."""
    match value:
        case None:
            return "null"
        case bool():
            return "boolean"
        case int():
            return "integer"
        case float():
            return "number"
        case str():
            return "string"
        case list():
            return "array"
        case dict():
            return "object"
    return type(value).__name__


def quoted(names: Any) -> str:
    """Returns `names` double-quoted and joined by commas, for an error message."""
    return ", ".join(f'"{name}"' for name in names)


def both(names: list[str]) -> str:
    """Joins `names` as a reader would list them: "a", "a" and "b", "a", "b" and "c"."""
    shown = [f'"{name}"' for name in names]
    return " and ".join([", ".join(shown[:-1]), shown[-1]] if len(shown) > 1 else shown)


def brief(value: Any) -> str:
    """Returns the `repr` of `value` cut to 60 characters, so an error never echoes a whole
    output."""
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _typed(value: Any, expected: str | list[str]) -> bool:
    found = kind(value)
    allowed = [expected] if isinstance(expected, str) else expected
    return found in allowed or (found == "integer" and "number" in allowed)


def _at(path: str, key: str | int) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    return f"{path}.{key}" if path else key


def errors(value: Any, schema: Schema, path: str = "") -> list[str]:
    """Returns every place where `value` breaks `schema`, each with its path, the value it needs and
    the value it has. The root is named "top level"."""
    where = path or "top level"
    if "type" in schema and not _typed(value, schema["type"]):
        expected = schema["type"]
        wanted = " or ".join(
            TYPES[t] for t in ([expected] if isinstance(expected, str) else expected)
        )
        return [
            f"{where}: expected {wanted}; got {TYPES.get(kind(value), kind(value))} {brief(value)}"
        ]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where}: expected one of {quoted(schema['enum'])}; got {brief(value)}"]
    if "const" in schema and value != schema["const"]:
        return [f"{where}: expected {brief(schema['const'])}; got {brief(value)}"]
    found: list[str] = []
    if isinstance(value, str) and len(value.strip()) < schema.get("minLength", 0):
        found.append(f"{where}: expected a nonempty string")
    if isinstance(value, str) and len(value) > schema.get("maxLength", len(value)):
        found.append(
            f"{where}: expected at most {schema['maxLength']} characters; got {len(value)}"
        )
    if kind(value) in ("integer", "number"):
        if "minimum" in schema and value < schema["minimum"]:
            found.append(f"{where}: expected at least {schema['minimum']}; got {value}")
        if "maximum" in schema and value > schema["maximum"]:
            found.append(f"{where}: expected at most {schema['maximum']}; got {value}")
    if isinstance(value, list):
        found += _array(value, schema, path, where)
    if isinstance(value, dict):
        found += _object(value, schema, path, where)
    return found


def _array(value: list[Any], schema: Schema, path: str, where: str) -> list[str]:
    found = []
    if len(value) < schema.get("minItems", 0):
        found.append(f"{where}: expected at least {schema['minItems']} items; got {len(value)}")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        found.append(f"{where}: expected at most {schema['maxItems']} items; got {len(value)}")
    if "items" in schema:
        for index, item in enumerate(value):
            found += errors(item, schema["items"], _at(path, index))
    return found


def _object(value: dict[str, Any], schema: Schema, path: str, where: str) -> list[str]:
    found = []
    if missing := [name for name in schema.get("required", ()) if name not in value]:
        given = f"got {quoted(value)}" if value else "got an empty object"
        found.append(f"{where}: needs {both(missing)}; {given}")
    properties: Mapping[str, Schema] = schema.get("properties", {})
    extra = schema.get("additionalProperties", True)
    for name, item in value.items():
        if name in properties:
            found += errors(item, properties[name], _at(path, name))
        elif extra is False:
            found.append(f'{where}: unexpected "{name}"; allowed {quoted(properties)}')
        elif isinstance(extra, Mapping):
            found += errors(item, extra, _at(path, name))
    return found


def check(value: Any, schema: Schema) -> str | None:
    """Returns one message naming every place `value` breaks `schema`, or `None` when it conforms.
    Past `MOST_ERRORS` places, the message only counts the rest."""
    found = errors(value, schema)
    if not found:
        return None
    more = len(found) - MOST_ERRORS
    return "; ".join(found[:MOST_ERRORS]) + (f"; and {more} more" if more > 0 else "")


def normalize(value: Any, schema: Schema) -> tuple[Any, list[str]]:
    """Returns a copy of `value` with each unambiguous alias renamed and each missing ID numbered,
    as the schema's `x-aliases` and `x-ids` say, and a line per change. Nothing is invented: a
    property is renamed only when it is absent and exactly one of its aliases is present."""
    changed: list[str] = []
    fixed = copy.deepcopy(value)
    _normalize(fixed, schema, "", changed)
    return fixed, changed


def _normalize(value: Any, schema: Schema, path: str, changed: list[str]) -> None:
    where = path or "top level"
    if isinstance(value, list):
        prefix = schema.get("x-ids")
        if prefix:
            _number(value, prefix, path, changed)
        for index, item in enumerate(value):
            _normalize(item, schema.get("items", {}), _at(path, index), changed)
    elif isinstance(value, dict):
        for name, aliases in schema.get("x-aliases", {}).items():
            given = [alias for alias in aliases if alias in value]
            if name not in value and len(given) == 1:
                value[name] = value.pop(given[0])
                changed.append(f'{where}: renamed "{given[0]}" to "{name}"')
        properties: Mapping[str, Schema] = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                _normalize(item, properties[name], _at(path, name), changed)
            elif isinstance(extra, Mapping):
                _normalize(item, extra, _at(path, name), changed)


def _number(items: list[Any], prefix: str, path: str, changed: list[str]) -> None:
    taken = {str(item.get("id")) for item in items if isinstance(item, dict)}
    count = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict) or "id" in item:
            continue
        count += 1
        while f"{prefix}{count}" in taken:
            count += 1
        item["id"] = f"{prefix}{count}"
        changed.append(f'{_at(path, index)}: added "id": "{item["id"]}"')


def shown(schema: Schema) -> Any:
    """Returns the schema as an agent reads it, without the normalizing `x-` keywords."""
    if isinstance(schema, Mapping):
        return {k: shown(v) for k, v in schema.items() if not str(k).startswith("x-")}
    if isinstance(schema, list):
        return [shown(item) for item in schema]
    return schema
