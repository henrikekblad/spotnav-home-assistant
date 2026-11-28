"""The charging controller's decisions (`execution/controller/decide/`) stay pure: no module of the package imports Home
Assistant, nor does any module of the integration it imports, followed import by import (a type read only under
`TYPE_CHECKING` is no import). A package's `__init__` on the way is not followed: `execution/controller/__init__.py`
names the whole controller, and the decisions never read it."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "spotnav"
DECIDE = ROOT / "execution" / "controller" / "decide"


def _module_path(package: Path, level: int, name: str | None) -> list[Path]:
    """The integration's files a relative import from `package` names (a module, or a package's `__init__`)."""
    base = package
    for _ in range(level - 1):
        base = base.parent
    target = base.joinpath(*name.split(".")) if name else base
    if target.with_suffix(".py").is_file():
        return [target.with_suffix(".py")]
    return []


def _type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _imports(path: Path) -> tuple[set[str], list[Path]]:
    """The absolute modules `path` imports at run time, and the integration's files its relative imports name."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    absolute: set[str] = set()
    relative: list[Path] = []

    def visit(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, ast.If) and _type_checking(node):
                visit(node.orelse)
                continue
            if isinstance(node, ast.Import):
                absolute.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    absolute.add(node.module or "")
                else:
                    for alias in node.names:
                        found = _module_path(path.parent, node.level, f"{node.module}.{alias.name}" if node.module else alias.name)
                        relative.extend(found or _module_path(path.parent, node.level, node.module))
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    visit([child])

    visit(tree.body)
    return absolute, relative


def _closure(start: Path) -> dict[Path, set[str]]:
    seen: dict[Path, set[str]] = {}
    todo = [start]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        absolute, relative = _imports(path)
        seen[path] = absolute
        todo.extend(relative)
    return seen


MODULES = sorted(DECIDE.glob("*.py"))


def test_the_decisions_are_a_package_of_modules() -> None:
    assert (DECIDE / "__init__.py").is_file()
    assert len(MODULES) > 1


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.name)
def test_a_decision_module_imports_no_home_assistant(path: Path) -> None:
    for module, absolute in _closure(path).items():
        bad = sorted(name for name in absolute if name == "homeassistant" or name.startswith("homeassistant."))
        assert bad == [], f"{path.name} imports {module.relative_to(ROOT)}, which imports {bad}"


def test_the_guard_follows_imports_into_the_integration() -> None:
    """The guard is not vacuous: a mixin's closure reaches Home Assistant."""
    closure = _closure(ROOT / "execution" / "controller" / "balancing.py")
    assert any(name.startswith("homeassistant") for absolute in closure.values() for name in absolute)
    assert ROOT / "execution" / "charger_outcomes.py" in _closure(DECIDE / "balancing.py")
