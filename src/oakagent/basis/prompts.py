"""Stage contracts, kickoff messages, language guidance and output schemas read from a
package's data."""

import json
from collections.abc import Iterable
from importlib import resources
from pathlib import Path
from string import Template
from typing import Any

from oakagent.basis import errors, text

MESSAGES = "messages/"
SCHEMAS = "schemas"
FOLDERS = ("contracts", "messages", "languages")


class Prompts:
    """The texts under one package's `contracts/`, `messages/` and `languages/`, and the schemas
    under its `schemas/`."""

    def __init__(self, package: str):
        self.package = package
        self._override: Path | None = None

    def _shipped(self, folder: str) -> list[str]:
        root = resources.files(self.package) / folder
        return sorted(p.name for p in root.iterdir() if p.name.endswith(".md"))

    def configure(self, root: Path | None) -> None:
        """Reads each prompt from `root` where it holds a file of the same name, and from the
        package elsewhere. A file in `root` that overrides no shipped prompt, or has a bad
        placeholder, is a `ConfigError`."""
        if root is not None:
            if not root.is_dir():
                raise errors.ConfigError(f"prompts.dir is not a directory: {root}")
            for folder in FOLDERS:
                known = set(self._shipped(folder))
                for path in sorted((root / folder).glob("*.md")):
                    if path.name not in known:
                        raise errors.ConfigError(
                            f"prompts.dir overrides no prompt: {folder}/{path.name}"
                        )
                    if folder == "languages":
                        continue
                    try:
                        Template(path.read_text(encoding="utf-8")).substitute(bot="bot")
                    except (KeyError, ValueError) as error:
                        raise errors.ConfigError(
                            f"prompts.dir {folder}/{path.name} has a bad placeholder: {error}"
                        ) from None
        self._override = root

    def _read(self, folder: str, name: str) -> str:
        if self._override is not None and (self._override / folder / f"{name}.md").is_file():
            return (self._override / folder / f"{name}.md").read_text(encoding="utf-8")
        return (resources.files(self.package) / folder / f"{name}.md").read_text(encoding="utf-8")

    def contract(self, name: str, *, bot: str) -> str:
        """Returns a stage's contract with `$bot` replaced by the posting login."""
        return Template(self._read("contracts", name)).substitute(bot=bot)

    def message(self, name: str, *, bot: str) -> str:
        """Returns a kickoff message with `$bot` replaced by the posting login."""
        return Template(self._read("messages", name)).substitute(bot=bot)

    def language(self, name: str) -> str:
        """Returns a language's guidance as written; no placeholder is substituted."""
        return self._read("languages", name)

    def schema(self, name: str) -> dict[str, Any]:
        """Returns the JSON Schema of a stage's output under `schemas/`. A schema that is only a
        `$ref` resolves to the file it names."""
        found = json.loads((resources.files(self.package) / SCHEMAS / f"{name}.json").read_text())
        if set(found) == {"$ref"}:
            return self.schema(found["$ref"].removesuffix(".json"))
        return found

    def languages(self) -> list[str]:
        """Returns the names of the shipped language guides. An override in `prompts.dir` can
        replace a guide, never add one."""
        return [name.removesuffix(".md") for name in self._shipped("languages")]

    def names(self) -> list[str]:
        """Returns every contract by name, and every message as `messages/<name>`."""
        return sorted(
            prefix + name.removesuffix(".md")
            for folder, prefix in (("contracts", ""), ("messages", MESSAGES))
            for name in self._shipped(folder)
        )

    def digest(self, names: Iterable[str]) -> str:
        """Returns one hash over the named prompts as read, overrides included, so a changed
        prompt changes the recipe of every review that uses it. Names take the form `names`
        returns."""
        texts = []
        for name in sorted(names):
            if name.startswith(MESSAGES):
                texts.append(self._read("messages", name.removeprefix(MESSAGES)))
            else:
                texts.append(self._read("contracts", name))
        return text.digest(texts)
