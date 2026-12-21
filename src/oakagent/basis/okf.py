"""The Open Knowledge Format v0.2, read leniently: a concept's frontmatter and body."""

import re
from typing import Any

import yaml

from oakagent.basis.errors import ContractError

Values = dict[str, Any]


def parts(text: str) -> tuple[str, str]:
    """Splits a concept into its frontmatter and body. `---` on its own line opens and closes the
    frontmatter."""
    clean = text.removeprefix("﻿").replace("\r\n", "\n")
    found = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", clean, re.S)
    if not found:
        raise ContractError("knowledge document lacks frontmatter")
    return found.group(1), clean[found.end() :]


def frontmatter(text: str) -> Values:
    """Returns a concept's YAML frontmatter with no scalar read as a number, a date or a truth
    value: each stays the text it was written as. A scalar at the top level loses the blanks
    around it, and a blank one is `None`."""
    front, _ = parts(text)
    try:
        node = yaml.compose(front, Loader=yaml.BaseLoader)
        data = yaml.load(front, Loader=yaml.BaseLoader)
    except yaml.YAMLError as error:
        detail = " ".join(str(error).split())[:160]
        raise ContractError(f"frontmatter is not valid YAML: {detail}") from error
    if not isinstance(data, dict) or not isinstance(node, yaml.MappingNode):
        raise ContractError("frontmatter must be a mapping")
    keys = [key.value for key, _ in node.value]
    if len(keys) != len(set(keys)):
        # YAML keys are unique; a repeated one would let an edit land on the copy nobody reads.
        raise ContractError("frontmatter repeats a key")
    return {str(k): (v.strip() or None) if isinstance(v, str) else v for k, v in data.items()}
