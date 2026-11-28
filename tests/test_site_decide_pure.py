"""The site controller's pure decisions (`site/site_capacity_controller/decide/`) never import Home Assistant, nor does
any module of the integration they import, however deep: they are unit-tested on plain values. The walk is static, like
`tests/test_layering.py`'s; a package's own `__init__` that Python would run on the way is not followed (the
integration's root imports Home Assistant, which a test run has anyway)."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.test_layering import PACKAGE

DECIDE = PACKAGE / "site" / "site_capacity_controller" / "decide"


def _module_file(parts: list[str]) -> Path | None:
    path = PACKAGE.joinpath(*parts)
    if path.with_suffix(".py").is_file():
        return path.with_suffix(".py")
    if (path / "__init__.py").is_file():
        return path / "__init__.py"
    return None


def _imports(path: Path) -> tuple[list[Path], list[str]]:
    """The integration's modules `path` imports, and the Home Assistant modules it imports (`line: module`)."""
    rel = path.relative_to(PACKAGE).with_suffix("").parts
    package = list(rel[:-1])
    modules: list[Path] = []
    outside: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "homeassistant":
                    outside.append(f"{node.lineno}: {alias.name}")
                elif parts[:2] == ["custom_components", "spotnav"] and (found := _module_file(parts[2:])):
                    modules.append(found)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                parts = (node.module or "").split(".")
                if parts[0] == "homeassistant":
                    outside.append(f"{node.lineno}: {node.module}")
                    continue
                if parts[:2] != ["custom_components", "spotnav"]:
                    continue
                base = parts[2:]
            else:
                base = package[: len(package) - (node.level - 1)] + (node.module.split(".") if node.module else [])
            subs = [found for alias in node.names if (found := _module_file([*base, alias.name]))]
            if len(subs) < len(node.names) and (found := _module_file(base)):
                modules.append(found)
            modules.extend(subs)
    return modules, outside


def _reach(start: Path) -> dict[Path, list[Path]]:
    """Every module `start` reaches, each with the chain it is reached by."""
    chains: dict[Path, list[Path]] = {start: [start]}
    todo = [start]
    while todo:
        path = todo.pop()
        for module in _imports(path)[0]:
            if module not in chains:
                chains[module] = [*chains[path], module]
                todo.append(module)
    return chains


def test_the_decisions_never_import_home_assistant() -> None:
    modules = sorted(DECIDE.glob("*.py"))
    assert len(modules) > 1
    offenders = [
        " -> ".join(str(step.relative_to(PACKAGE)) for step in chain) + f" ({', '.join(_imports(chain[-1])[1])})"
        for module in modules
        for chain in _reach(module).values()
        if _imports(chain[-1])[1]
    ]
    assert not offenders, "\n".join(offenders)


def test_the_walk_sees_home_assistant_through_the_integration() -> None:
    """The check itself: a module of the integration that imports Home Assistant is found through another one."""
    reached = _reach(PACKAGE / "site" / "site_capacity_controller" / "phases.py")
    assert any(_imports(path)[1] for path in reached)
    assert PACKAGE / "site" / "site_capacity_controller" / "decide" / "reasons.py" in _reach(DECIDE / "overload.py")
