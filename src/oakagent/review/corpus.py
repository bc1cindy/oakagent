"""The team notes an export holds, as a review reads them."""

from pathlib import Path
from typing import Any

from oakagent.basis import disk

# Marks an index.json as an export's, so only a folder holding one is replaced.
FORMAT = "oakagent-team-1"


def notes(index: Path) -> dict[str, Any] | None:
    """Returns the notes an export's `index` names, or None when `index` is not an export's."""
    try:
        value = disk.read(index)
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("format") != FORMAT:
        return None
    found = value.get("notes")
    return found if isinstance(found, dict) else None
