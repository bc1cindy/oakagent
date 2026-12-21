"""The stage lists in config, tied to the call sites that run those stages."""

import ast
from pathlib import Path

from oakagent import config, prompts

SOURCE = Path(config.__file__).parent
CONTRACTS = {n for n in prompts.names() if "/" not in n}


def _constants(tree: ast.Module) -> list[ast.expr]:
    return [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets)
    ]


def _named(tree: ast.Module, name: str) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return node.value
    return None


def _stages(tree: ast.Module, argument: ast.expr) -> set[str]:
    """A literal, a module constant, or else a name bound from the module's constants: every
    contract name those constants hold (reconcile loops over CONTRACTS)."""
    if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
        return {argument.value}
    assert isinstance(argument, ast.Name), ast.dump(argument)
    value = _named(tree, argument.id)
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return {value.value}
    return {
        node.value
        for constant in _constants(tree)
        for node in ast.walk(constant)
        if isinstance(node, ast.Constant) and node.value in CONTRACTS
    }


def _agent_runs(tree: ast.Module) -> list[ast.Call]:
    def agent(node: ast.expr) -> bool:
        return (isinstance(node, ast.Name) and node.id == "agent") or (
            isinstance(node, ast.Attribute) and node.attr == "agent"
        )

    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and agent(node.func.value)
    ]


def _withheld(call: ast.Call) -> bool:
    return any(
        k.arg == "with_references" and isinstance(k.value, ast.Constant) and k.value.value is False
        for k in call.keywords
    )


def _modules() -> list[ast.Module]:
    return [ast.parse(path.read_text()) for path in sorted(SOURCE.rglob("*.py"))]


def _calls_check_refs(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "check_refs"
        for node in ast.walk(tree)
    )


def reading() -> set[str]:
    found: set[str] = set()
    for tree in _modules():
        for call in _agent_runs(tree):
            if not _withheld(call):
                stages = _stages(tree, call.args[1])
                assert stages, ast.dump(call)
                found |= stages
    return found


def checked() -> set[str]:
    found: set[str] = set()
    for tree in _modules():
        if _calls_check_refs(tree):
            for call in _agent_runs(tree):
                if not _withheld(call):
                    found |= _stages(tree, call.args[1])
    return found


def test_the_stages_that_read_corpora_are_those_run_with_references():
    assert reading() == config.READING


def test_private_corpora_reach_only_stages_whose_validator_checks_citations():
    """Ast sees which modules validate `reference_refs` with `corpora.check_refs`; it cannot see
    whether a stage's output then passes the leak guard in `publish.unposted`, which every
    reviewed finding does (test_publish covers that guard)."""
    assert checked() == set(config.GUARDED)
