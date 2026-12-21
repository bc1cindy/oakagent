"""The acceptance weights a review reconciles its findings with."""

import json
from importlib import resources
from typing import Any

from oakagent.basis import disk
from oakagent.basis.store import Store


def approved(store: Store) -> dict[str, Any]:
    """Returns the approved acceptance weights of every repository. A maintainer's weights in the
    home win; without them, the packaged neutral weights apply."""
    held = disk.read(store.root / "eval" / "acceptance-weights.json", None)
    if held is not None:
        return held
    packaged = resources.files("oakagent.review") / "acceptance-weights.json"
    return json.loads(packaged.read_text(encoding="utf-8"))
