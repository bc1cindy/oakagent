import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from oakagent.basis.agents import reader


def call(root: Path, name: str, **arguments: Any) -> tuple[str, bool]:
    message = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    reply = reader.answer(root.resolve(), message)
    assert reply is not None
    [content] = reply["result"]["content"]
    return content["text"], reply["result"]["isError"]


def test_it_reads_lists_and_searches_its_folder(tmp_path: Path):
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo/a.rs").write_text("fn a() {}\nfn b() {}\n")
    assert call(tmp_path, "read_file", path="repo/a.rs", offset=2) == ("2\tfn b() {}", False)
    assert call(tmp_path, "list_dir") == ("repo/", False)
    assert call(tmp_path, "grep", pattern=r"fn b", glob="*.rs") == ("repo/a.rs:2:fn b() {}", False)


def test_nothing_outside_its_folder_is_read(tmp_path: Path):
    root, secret = tmp_path / "input", tmp_path / "auth.json"
    root.mkdir()
    secret.write_text("token")
    (root / "link").symlink_to(secret)
    (root / "out").symlink_to(tmp_path)
    for name, arguments in [
        ("read_file", {"path": "../auth.json"}),
        ("read_file", {"path": str(secret)}),
        ("read_file", {"path": "link"}),
        ("list_dir", {"path": "out"}),
        ("grep", {"pattern": "token", "path": "out"}),
    ]:
        text, failed = call(root, name, **arguments)
        assert failed and "token" not in text
    assert call(root, "grep", pattern="token") == ("", False)


def test_a_call_it_cannot_answer_is_an_error_not_the_end_of_the_server(tmp_path: Path):
    (tmp_path / "a.rs").write_text("fn a() {}\n")
    for name, arguments in [
        ("grep", {"pattern": "fn", "glob": "/etc/*"}),
        ("grep", {"pattern": "(" * 5000 + ")" * 5000}),
        ("read_file", {"path": "a.rs", "offset": float("inf")}),
        ("read_file", {"path": "a.rs", "limit": float("nan")}),
        ("read_file", {"path": "a\0.rs"}),
        ("list_dir", {"nothing": 1}),
    ]:
        text, failed = call(tmp_path, name, **arguments)
        assert failed and text, (name, arguments)
    for params in ([], "tools", {"name": ["grep"]}, {"name": "grep", "arguments": [1]}):
        reply = reader.answer(
            tmp_path.resolve(), {"id": 1, "method": "tools/call", "params": params}
        )
        assert reply is not None and ("error" in reply or reply["result"]["isError"]), params
    assert reader.answer(tmp_path.resolve(), {"id": 2, "method": "initialize", "params": []})


def test_it_speaks_mcp_on_the_standard_library_alone(tmp_path: Path):
    (tmp_path / "f.txt").write_text("hello\n")
    messages = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "v"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "rm"}},
    ]
    done = subprocess.run(
        [sys.executable, "-I", "-S", reader.__file__, str(tmp_path)],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert [r["id"] for r in replies] == [0, 1, 2]
    assert replies[0]["result"]["protocolVersion"] == "v"
    tools = replies[1]["result"]["tools"]
    assert {t["name"] for t in tools} == {"read_file", "list_dir", "grep"}
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    assert "error" in replies[2]
