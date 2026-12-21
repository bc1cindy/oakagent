import ast
import re
from pathlib import Path

from oakagent import prompts

ROOT = Path(__file__).resolve().parent.parent.parent
OAKAGENT = ROOT / "src" / "oakagent"
BASIS = OAKAGENT / "basis"


def _modules(package: Path) -> list[Path]:
    return sorted(package.rglob("*.py"))


def _imports(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            found += [module, *(f"{module}.{alias.name}" for alias in node.names)]
    return found


def _in_basis(name: str) -> bool:
    return name == "oakagent.basis" or name.startswith("oakagent.basis.")


def test_basis_never_imports_oakagent() -> None:
    offenders = [
        f"{path.relative_to(BASIS)}: {name}"
        for path in _modules(BASIS)
        for name in _imports(path)
        if name.startswith(".") or (name.split(".")[0] == "oakagent" and not _in_basis(name))
    ]
    assert _modules(BASIS) and not offenders, offenders


def test_oakagent_does_not_reexport_basis() -> None:
    offenders = []
    for path in _modules(OAKAGENT):
        if path.is_relative_to(BASIS):
            continue
        body = [
            node
            for node in ast.parse(path.read_text()).body
            if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        ]
        if body and all(
            isinstance(node, ast.Import | ast.ImportFrom)
            and all(_in_basis(name) for name in _imports_of(node))
            for node in body
        ):
            offenders.append(str(path.relative_to(OAKAGENT)))
    assert not offenders, offenders


def _imports_of(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    return [node.module or ""]


# The modules that left oakagent, by the names they had there.
MOVED = (
    "agent",
    "agents",
    "clock",
    "coreconfig",
    "disk",
    "egress",
    "errors",
    "github",
    "host",
    "identity",
    "keyproxy",
    "log",
    "process",
    "repository",
    "sandbox",
    "stats",
    "store",
    "text",
)
STALE = re.compile(rf"""["']oakagent\.(?:{"|".join(MOVED)})\b""")


def test_the_stale_patch_guard_flags_old_names_only() -> None:
    fixture = (
        'patch("oakagent.agent.Agent"); setattr("oakagent.sandbox.select", f); '
        "patch('oakagent.coreconfig.Models'); patch(\"oakagent.agents.opencode\"); "
        'patch("oakagent.config.parse"); patch("oakagent.prompts.language"); '
        'patch("oakagent.stages.hooks"); patch("oakagent.agents_x")'
    )
    assert [m.group(0)[1:] for m in STALE.finditer(fixture)] == [
        "oakagent.agent",
        "oakagent.sandbox",
        "oakagent.coreconfig",
        "oakagent.agents",
    ]


def test_no_test_patches_a_moved_module_by_its_old_name() -> None:
    offenders = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in sorted((ROOT / "tests").rglob("*.py"))
        if path != Path(__file__).resolve()
        for match in STALE.finditer(path.read_text())
    ]
    assert not offenders, offenders


def test_the_stage_runner_knows_no_reviewer_stage_or_its_settings() -> None:
    stages = {name for name in prompts.names() if "/" not in name}
    labels = {"runs", "review"}
    found = [
        node.value
        for node in ast.walk(ast.parse((BASIS / "stage.py").read_text()))
        if isinstance(node, ast.Constant)
        and (node.value == 0.8 or (isinstance(node.value, str) and node.value in stages | labels))
    ]
    assert not found, found
