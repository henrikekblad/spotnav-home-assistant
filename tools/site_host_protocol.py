"""Write the site controller's host Protocol (`site/site_capacity_controller/host.py`, `SiteHost`) from the package:
every attribute the controller (or any mixin) sets on `self`, with its annotation where it has one (else a guess from
the value it is first given, else `Any`), and every method and property of the mixins and the controller, with its
signature, `...` for each default and for the body.

Usage:
    python tools/site_host_protocol.py           rewrite host.py
    python tools/site_host_protocol.py --check   fail when host.py is not what this would write

Run it after a mixin's method or the controller's state changes (`tests/test_site_host_protocol.py` checks it)."""

from __future__ import annotations

import ast
import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "spotnav" / "site" / "site_capacity_controller"
HOST = PKG / "host.py"
#: The package's modules that hold no part of the class.
NOT_MIXINS = ("__init__", "const", "state", "helpers", "host")
KEPT_DECORATORS = ("property", "staticmethod", "classmethod")

HEADER = '''"""The state and the methods every mixin of the site controller reads on `self`, as one Protocol: each mixin derives
from it while type-checking only (`if TYPE_CHECKING`), so Pyright knows what the host class (`core.
SiteCapacityController`) gives them. Written from the package by `tools/site_host_protocol.py` (never by hand);
`tests/test_site_host_protocol.py` holds it to the package."""

from __future__ import annotations

from typing import Any, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
'''

CLASS = '''

class SiteHost(Protocol):
    """What the site controller's mixins share (see the module)."""

'''


def _import_line(node: ast.ImportFrom, alias: ast.alias) -> str:
    line = f"from {'.' * node.level}{node.module or ''} import {alias.name}"
    return line + (f" as {alias.asname}" if alias.asname else "")


def _self_attribute(target: ast.expr) -> str | None:
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
        return target.attr
    return None


def _guess(value: ast.expr, params: dict[str, str]) -> str | None:
    """A type for an attribute first set without an annotation, from the value it is given."""
    if isinstance(value, ast.Constant) and isinstance(value.value, bool):
        return "bool"
    if isinstance(value, ast.Constant) and isinstance(value.value, int):
        return "int"
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id[:1].isupper():
        return value.func.id
    if isinstance(value, ast.Name) and value.id in params:
        return params[value.id]
    return None


def _stub(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    stub = copy.deepcopy(function)
    stub.body = [ast.Expr(ast.Constant(...))]
    stub.args.defaults = [ast.Constant(...) for _ in stub.args.defaults]
    stub.args.kw_defaults = [None if value is None else ast.Constant(...) for value in stub.args.kw_defaults]
    stub.decorator_list = [
        decorator
        for decorator in stub.decorator_list
        if ast.unparse(decorator) in KEPT_DECORATORS or ast.unparse(decorator).endswith(".setter")
    ]
    return ast.unparse(stub)


def members() -> tuple[dict[str, str | None], dict[str, str], dict[str, str]]:
    """`(attributes, methods, imports)`: each attribute's annotation (`None`: not known), each method's stub (a
    setter under `name#setter`), and each name the modules import with the line that imports it."""
    attributes: dict[str, str | None] = {}
    methods: dict[str, str] = {}
    imports: dict[str, str] = {}
    for path in sorted(PKG.glob("*.py")):
        if path.stem in NOT_MIXINS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imports.setdefault(alias.asname or alias.name, _import_line(node, alias))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    line = f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")
                    imports.setdefault(alias.asname or alias.name.split(".")[0], line)
        for cls in (node for node in tree.body if isinstance(node, ast.ClassDef)):
            for item in cls.body:
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                    attributes[item.target.id] = ast.unparse(item.annotation)
                if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if item.name == "__init__":
                    params = {arg.arg: ast.unparse(arg.annotation) for arg in item.args.args if arg.annotation}
                    for node in ast.walk(item):
                        if isinstance(node, ast.AnnAssign) and (name := _self_attribute(node.target)):
                            attributes[name] = ast.unparse(node.annotation)
                        elif isinstance(node, ast.Assign):
                            for target in node.targets:
                                if (name := _self_attribute(target)) and attributes.get(name) is None:
                                    attributes[name] = _guess(node.value, params)
                    continue
                setter = any(ast.unparse(decorator).endswith(".setter") for decorator in item.decorator_list)
                methods[item.name + ("#setter" if setter else "")] = _stub(item)
            for node in ast.walk(cls):
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        for each in target.elts if isinstance(target, ast.Tuple) else [target]:
                            if name := _self_attribute(each):
                                attributes.setdefault(name, None)
                elif isinstance(node, ast.AnnAssign) and (name := _self_attribute(node.target)):
                    attributes.setdefault(name, ast.unparse(node.annotation))
    method_names = {key.split("#")[0] for key in methods}
    return {name: kind for name, kind in attributes.items() if name not in method_names}, methods, imports


def protocol_source() -> str:
    """The text of host.py as the package stands."""
    attributes, methods, imports = members()
    body = [f"    {name}: {attributes[name] or 'Any'}" for name in sorted(attributes)]
    body.append("")
    for key in sorted(methods, key=lambda key: (key.split("#")[0], key)):
        body.append("\n".join("    " + line for line in methods[key].splitlines()))
        body.append("")
    text = "\n".join(body).rstrip() + "\n"
    used = {node.id for node in ast.walk(ast.parse("class X:\n" + text)) if isinstance(node, ast.Name)}
    lines = sorted({imports[name] for name in used if name in imports and name != "Any"})
    return HEADER + "".join(f"    {line}\n" for line in lines) + CLASS + text


def main() -> int:
    text = protocol_source()
    if "--check" in sys.argv:
        if HOST.read_text(encoding="utf-8") != text:
            print("host.py is out of date: python tools/site_host_protocol.py")
            return 1
        return 0
    HOST.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
