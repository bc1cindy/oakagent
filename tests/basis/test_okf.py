import ast
import re
import sys
from pathlib import Path

from oakagent.basis import okf


def test_okf_imports_nothing_from_the_reviewer():
    tree = ast.parse(Path(okf.__file__).read_text())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            modules.add(node.module or "")
            if node.module == "oakagent.basis":
                modules |= {f"oakagent.basis.{alias.name}" for alias in node.names}
    own = {m for m in modules if m.split(".")[0] == "oakagent"}
    assert own <= {"oakagent.basis", "oakagent.basis.errors"}
    assert {m.split(".")[0] for m in modules - own} <= set(sys.stdlib_module_names) | {"yaml"}


def test_okf_holds_the_format_without_the_reviewer_s_extensions() -> None:
    source = Path(okf.__file__).read_text()
    extensions = (
        "review_status",
        "shadow",
        "suppressions",
        "measurement",
        "until",
        "scope",
        "tags",
        "preference",
        "correction",
        "evaluation",
        "guidance",
        "review",
    )
    found = [word for word in extensions if re.search(rf"\b{word}\b", source, re.I)]
    assert not found, found
