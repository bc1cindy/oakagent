"""An MCP server on stdio that reads, lists and searches one folder, for an agent given no shell.

Every path is resolved with links followed and refused when it leads outside `ROOT`, so a link
planted in the folder cannot expose a file elsewhere. The server runs on the standard library
alone, as `python -I -S reader.py ROOT`, so nothing in the folder can be imported into it.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

LINES = 2000
MATCHES = 500
WIDTH = 2000

TOOLS = [
    {
        "name": "read_file",
        "description": "The numbered lines of a file, from `offset` (1 first), at most `limit`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_dir",
        "description": "The entries of a folder, a trailing / marking each folder.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
    {
        "name": "grep",
        "description": "Lines matching a Python regular expression, as path:line:text, in a file "
        "or under a folder; `glob` limits the file names searched.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "glob": {"type": "string"},
            },
            "required": ["pattern"],
        },
    },
]
for tool in TOOLS:
    tool["annotations"] = {"readOnlyHint": True, "openWorldHint": False}


def place(root: Path, given: Any) -> Path:
    """Returns `given` resolved inside `root` with links followed.

    Raises `ValueError` when the resolved path leads outside `root`.
    """
    path = (root / str(given or ".")).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"{given} is outside the folder")
    return path


def read_file(root: Path, path: Any, offset: Any = 1, limit: Any = LINES) -> str:
    """Returns the numbered lines of a file, at most `LINES` of them, each cut to `WIDTH`
    characters so one minified line cannot fill the agent's context."""
    lines = place(root, path).read_text(errors="replace").splitlines()
    start = max(int(offset), 1)
    shown = lines[start - 1 : start - 1 + min(int(limit), LINES)]
    return "\n".join(f"{start + i}\t{line[:WIDTH]}" for i, line in enumerate(shown))


def list_dir(root: Path, path: Any = ".") -> str:
    """Returns the folder's entry names, one per line, with a trailing `/` on each folder."""
    entries = sorted(place(root, path).iterdir())
    return "\n".join(e.name + "/" * e.is_dir() for e in entries)


def grep(root: Path, pattern: Any, path: Any = ".", glob: Any = "*") -> str:
    """Returns matching lines as `path:line:text`, stopping at `MATCHES`. Files reached through a
    link that leads outside `root` are skipped, not refused, so one planted link does not end the
    search."""
    search, top = re.compile(str(pattern)), place(root, path)
    files = [top] if top.is_file() else sorted(top.rglob(str(glob or "*")))
    found: list[str] = []
    for file in files:
        if not file.is_file() or not file.resolve().is_relative_to(root):
            continue
        try:
            lines = file.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            if search.search(line):
                found.append(f"{file.relative_to(root)}:{number}:{line[:WIDTH]}")
                if len(found) >= MATCHES:
                    return "\n".join(found)
    return "\n".join(found)


CALLS = {"read_file": read_file, "list_dir": list_dir, "grep": grep}
# What a call raises for arguments it cannot take: a path outside the folder or with no file, a
# pattern that is no regular expression or nests too deep, a glob that starts at the root, a
# number that is none.
UNANSWERED = (
    OSError,
    ValueError,
    TypeError,
    re.error,
    NotImplementedError,
    OverflowError,
    RecursionError,
)


def answer(root: Path, message: dict[str, Any]) -> dict[str, Any] | None:
    """Returns the reply to one JSON-RPC message, or `None` for a notification."""
    if "id" not in message:
        return None
    method, params = message.get("method"), message.get("params")
    if not isinstance(params, dict):
        params = {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        version = params.get("protocolVersion", "2025-06-18")
        info = {"name": "oakagent-reader", "version": "1"}
        result = {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": info}
        return reply | {"result": result}
    if method == "ping":
        return reply | {"result": {}}
    if method == "tools/list":
        return reply | {"result": {"tools": TOOLS}}
    name = params.get("name")
    if method == "tools/call" and isinstance(name, str) and name in CALLS:
        # The agent writes the arguments, and one the call cannot take is answered as an error:
        # an exception past here would end the server and the session's every later call.
        try:
            text, failed = CALLS[name](root, **(params.get("arguments") or {})), False
        except UNANSWERED as error:
            text, failed = str(error) or type(error).__name__, True
        return reply | {"result": {"content": [{"type": "text", "text": text}], "isError": failed}}
    return reply | {"error": {"code": -32601, "message": f"no method {method}"}}


def main() -> None:
    """Serves JSON-RPC on stdin and stdout until stdin closes. A line that is not JSON is dropped
    without a reply, since it carries no `id` to answer."""
    root = Path(sys.argv[1]).resolve()
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue
        reply = answer(root, message) if isinstance(message, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
