"""The record of the models that answered, kept for the harness's own measurements and never
posted, and the footer every comment ends with."""

import json
import re
from pathlib import Path
from typing import Any

from oakagent.basis import disk
from oakagent.config import Config

CODEX = re.compile(r"^model: (\S+)$", re.M)
# Codex prints only the total, with the thousands grouped as the locale groups them.
CODEX_TOKENS = re.compile(r"^tokens used[^\S\n]*\n\s*+(\d[\d.,\u202f ]*)$", re.M)
# Claude's per-model counts, under the names the context-usage log keeps.
CLAUDE_TOKENS = {
    "inputTokens": "input_tokens",
    "cacheReadInputTokens": "cache_read_tokens",
    "cacheCreationInputTokens": "cache_write_tokens",
    "outputTokens": "output_tokens",
    "thinkingTokens": "reasoning_tokens",
}


def names(config: Config) -> dict[str, Any]:
    """Returns the name each configured model id is recorded under. An id without one stays
    unnamed."""
    return dict(config.models.names)


def checker(tool: str, log: Path, requested: str | None) -> str:
    """Returns the model a check ran on, read from its own log, else the one it was asked to run
    on. A check that ran is never left unnamed, and reading the name never fails the check."""
    text = disk.peek(log) or ""
    if tool == "codex":
        found = CODEX.search(text)
        return (found and found.group(1)) or requested or tool
    for line in reversed(text.splitlines()):
        if line.lstrip().startswith("{"):
            usage = _usage(line)
            # The fallback also runs a small model for housekeeping, and the check's model wrote
            # the most output.
            return max(usage, key=usage.__getitem__, default=None) or requested or tool
    return requested or tool


def used(tool: str, log: Path, requested: str | None) -> dict[str, dict[str, int]]:
    """Returns the tokens each model spent in a check's turn, as its own log reports them.

    Claude reports each model's input, cache and output, with its thinking counted inside the
    output, so it is taken out of `output_tokens` and no token is in two counts. Codex reports only
    its total, kept as `total_tokens`. A log with no count, such as one a failure cut short, gives
    an empty mapping.
    """
    text = disk.peek(log) or ""
    if tool == "codex":
        found = CODEX_TOKENS.search(text)
        digits = re.sub(r"\D", "", found.group(1)) if found else ""
        return {checker(tool, log, requested): {"total_tokens": int(digits)}} if digits else {}
    for line in reversed(text.splitlines()):
        if line.lstrip().startswith("{"):
            return _counts(line)
    return {}


def _counts(line: str) -> dict[str, dict[str, int]]:
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    usage = record.get("modelUsage") if isinstance(record, dict) else None
    if not isinstance(usage, dict):
        return {}
    found = {
        model: {
            ours: value
            for theirs, ours in CLAUDE_TOKENS.items()
            if isinstance(value := counts.get(theirs), int)
        }
        for model, counts in usage.items()
        if isinstance(counts, dict)
    }
    for spent in found.values():
        if "output_tokens" in spent:
            thought = spent.get("reasoning_tokens", 0)
            spent["output_tokens"] = max(0, spent["output_tokens"] - thought)
    return found


def _usage(line: str) -> dict[str, float]:
    """Returns the output tokens by model in one line of a Claude log, or an empty mapping when
    the line is not a Claude usage record."""
    try:
        record = json.loads(line)
    except ValueError:
        return {}
    usage = record.get("modelUsage") if isinstance(record, dict) else None
    if not isinstance(usage, dict):
        return {}
    tokens = {m: u.get("outputTokens", 0) for m, u in usage.items() if isinstance(u, dict)}
    return {m: n for m, n in tokens.items() if isinstance(n, int | float)}


def footer(*parts: str, config: Config) -> str:
    """Returns the line closing every posted comment: the configured footer and the non-empty
    `parts`, in small code text."""
    return (
        "<sub><code>"
        + " · ".join([config.signature.footer, *filter(None, parts)])
        + "</code></sub>"
    )
