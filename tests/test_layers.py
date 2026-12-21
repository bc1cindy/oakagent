import ast
import sys
from pathlib import Path

import pytest

OAKAGENT = Path(__file__).resolve().parent.parent / "src" / "oakagent"
# Top-level modules the packages share: findings, the config, the ledger, the stage hooks, the
# loader of the optional features, the snapshot and the record of which models answered.
MODEL = {"findings", "config", "ledger", "stages", "features", "snapshot", "signature"}
# The entry points: nothing below them imports them, nor the setup commands.
ENTRY = {"cli", "__main__"}
FEATURES = {"chat", "research"}
ALLOWED = {
    "memory": set(),
    "runners": set(),
    "prompts": set(),
    "findings": {"snapshot"},
    "config": {"findings", "runners", "prompts"},
    "ledger": {"config", "snapshot"},
    "stages": {"config", "runners", "signature"},
    "features": set(),
    "snapshot": set(),
    "signature": {"config"},
    "review": {"memory", "runners", "prompts", *MODEL},
    "checks": {"review", "memory", "prompts", *MODEL},
    "feedback": {"review", "checks", "prompts", *MODEL},
    "threads": {"review", "checks", *MODEL},
    "chat": {"review", "checks", "threads", *MODEL},
    "fix": {"review", "checks", "threads", "runners", "prompts", *MODEL},
    "runtimes": {"review", "checks", "threads", "feedback", "fix", "prompts", *MODEL},
    "setup": {"runtimes", *MODEL},
    "research": {"review", "memory", "feedback", "chat", "fix", *MODEL},
}


def _sources(layer: str) -> list[Path]:
    path = OAKAGENT / layer
    return list(path.rglob("*.py")) if path.is_dir() else [path.with_suffix(".py")]


def _imports(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            found += [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
    return found


def test_subpackages_count_as_their_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = tmp_path / "review" / "deep"
    nested.mkdir(parents=True)
    (nested / "leak.py").write_text("from oakagent.chat import answer\n")
    for package in ALLOWED:
        (tmp_path / package).mkdir(exist_ok=True)
    monkeypatch.setattr(sys.modules[__name__], "OAKAGENT", tmp_path)
    with pytest.raises(AssertionError):
        test_packages_import_only_the_layers_below()


def test_a_top_level_module_is_a_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for layer in ALLOWED.keys() - MODEL:
        (tmp_path / layer).mkdir()
    for module in MODEL:
        (tmp_path / f"{module}.py").write_text("")
    (tmp_path / "ledger.py").write_text("from oakagent.review import gate\n")
    monkeypatch.setattr(sys.modules[__name__], "OAKAGENT", tmp_path)
    with pytest.raises(AssertionError):
        test_packages_import_only_the_layers_below()


def test_packages_import_only_the_layers_below() -> None:
    edges = {
        (package, name.split(".")[1])
        for package in ALLOWED
        for path in _sources(package)
        for name in _imports(path)
        if name.startswith("oakagent.")
        and name.split(".")[1] in ALLOWED
        and name.split(".")[1] != package
    }
    assert {e for e in edges if e[1] not in ALLOWED[e[0]]} == set()


def test_a_command_line_import_of_a_feature_is_a_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "commands.py").write_text("from oakagent.chat import run\n")
    (tmp_path / "cli.py").write_text("from oakagent import research\n")
    monkeypatch.setattr(sys.modules[__name__], "OAKAGENT", tmp_path)
    with pytest.raises(AssertionError):
        test_the_core_never_imports_an_optional_feature()


def test_the_core_never_imports_an_optional_feature() -> None:
    core = [
        path
        for path in OAKAGENT.rglob("*.py")
        if path.relative_to(OAKAGENT).parts[0] not in FEATURES
    ]
    leaks = {
        (path.relative_to(OAKAGENT).as_posix(), name)
        for path in core
        for name in _imports(path)
        if name.startswith("oakagent.") and name.split(".")[1] in FEATURES
    }
    assert core and leaks == set()


def test_a_basis_import_from_a_layer_above_is_a_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "basis").mkdir()
    (tmp_path / "basis" / "store.py").write_text("from oakagent import config\n")
    monkeypatch.setattr(sys.modules[__name__], "OAKAGENT", tmp_path)
    with pytest.raises(AssertionError):
        test_basis_imports_nothing_else_from_oakagent()


def test_basis_imports_nothing_else_from_oakagent() -> None:
    sources = list((OAKAGENT / "basis").rglob("*.py"))
    leaks = {
        (path.relative_to(OAKAGENT).as_posix(), name)
        for path in sources
        for name in _imports(path)
        if name == "oakagent" or (name.startswith("oakagent.") and name.split(".")[1] != "basis")
    }
    assert sources and leaks == set()


def test_a_layer_importing_the_setup_is_a_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "runtimes").mkdir()
    (tmp_path / "runtimes" / "tick.py").write_text("from oakagent.setup import service\n")
    monkeypatch.setattr(sys.modules[__name__], "OAKAGENT", tmp_path)
    with pytest.raises(AssertionError):
        test_only_the_entry_points_import_them_or_the_setup()


def test_only_the_entry_points_import_them_or_the_setup() -> None:
    sources = [
        path
        for path in OAKAGENT.rglob("*.py")
        if path.relative_to(OAKAGENT).with_suffix("").parts[0] not in ENTRY | {"setup"}
    ]
    leaks = {
        (path.relative_to(OAKAGENT).as_posix(), name)
        for path in sources
        for name in _imports(path)
        if name.startswith("oakagent.") and name.split(".")[1] in ENTRY | {"setup"}
    }
    assert sources and leaks == set()
