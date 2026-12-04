"""Write the charging controller's host protocol (`execution/controller/host.py`) from the controller's own code.

The controller is one class made of mixins (`execution/controller/core.py`), each on the one state. A mixin reaches
attributes and methods its siblings define; a type checker reading the mixin alone cannot see them. Each mixin declares
`ChargerHost` as its base for the type checker only (`if TYPE_CHECKING`; at run time the base is `object`), and
`ChargerHost` names every attribute `ChargingController.__init__` (or a mixin) sets and every method and property of
the class and its mixins, with their signatures.

Usage:
    python tools/gen_charger_host.py            write it
    python tools/gen_charger_host.py --check    fail when it is not what the code says (`tests/test_charger_host.py`)
"""

from __future__ import annotations

import ast
import builtins
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "custom_components" / "spotnav" / "execution" / "controller"
HOST = PACKAGE / "host.py"
CLASS = "ChargingController"
#: What the protocol never names: the constructor, and what Python gives every object.
SKIPPED = frozenset({"__init__"})

HEADER = '''"""The host every mixin of the charging controller works on, as a protocol for the type checker: every attribute
`ChargingController` keeps and every method and property of it and its mixins. Written by `tools/gen_charger_host.py`
from the code (never by hand: `tests/test_charger_host.py` fails when it is not what the code says).

A mixin declares it as its base only for the type checker; at run time its base is `object`:

    if TYPE_CHECKING:
        from .host import ChargerHost
    else:
        ChargerHost = object
"""

# ruff: noqa: E501, F401, I001

from __future__ import annotations

from typing import Any, Protocol, TYPE_CHECKING
'''


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise LookupError(name)


def _mixins(core: ast.Module) -> list[tuple[str, str]]:
    """The mixins of the class in its bases' order, each with the module it is imported from (`.balancing`)."""
    imported = {
        alias.asname or alias.name: node.module
        for node in core.body
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
        for alias in node.names
    }
    bases = [base.id for base in _class(core, CLASS).bases if isinstance(base, ast.Name)]
    return [(base, imported[base]) for base in bases]


def _bindings(tree: ast.Module, module: str) -> dict[str, str]:
    """Every name a module binds at its top level (also under `TYPE_CHECKING`), as the import that brings it into
    `host.py`: an import of its own, or an import of the name from the module itself."""
    names: dict[str, str] = {}

    def visit(nodes: list[ast.stmt]) -> None:
        for node in nodes:
            if isinstance(node, ast.If):
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.ImportFrom):
                source = "." * node.level + (node.module or "")
                for alias in node.names:
                    bound = alias.asname or alias.name
                    as_part = f" as {alias.asname}" if alias.asname else ""
                    names[bound] = f"from {source} import {alias.name}{as_part}"
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    names[bound] = f"import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")
            elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.setdefault(node.name, f"from .{module} import {node.name}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        names.setdefault(target.id, f"from .{module} import {target.id}")

    visit(tree.body)
    return names


def _names(node: ast.AST | None) -> set[str]:
    if node is None:
        return set()
    return {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}


def _strip_defaults(args: ast.arguments) -> ast.arguments:
    stub = ast.Constant(value=...)
    return ast.arguments(
        posonlyargs=args.posonlyargs,
        args=args.args,
        vararg=args.vararg,
        kwonlyargs=args.kwonlyargs,
        kw_defaults=[None if default is None else stub for default in args.kw_defaults],
        kwarg=args.kwarg,
        defaults=[stub for _ in args.defaults],
    )


def _annotations(args: ast.arguments) -> list[ast.AST]:
    every = [*args.posonlyargs, *args.args, *args.kwonlyargs]
    every += [arg for arg in (args.vararg, args.kwarg) if arg is not None]
    return [arg.annotation for arg in every if arg.annotation is not None]


#: The decorators a member keeps in the protocol: those that change what it is (a property, a context manager).
KEPT_DECORATORS = frozenset({"property", "staticmethod", "classmethod", "asynccontextmanager"})


def _decorators(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    kept = []
    for decorator in function.decorator_list:
        text = ast.unparse(decorator)
        if text in KEPT_DECORATORS or text.endswith((".setter", ".deleter")):
            kept.append(text)
    return kept


def _inferred(value: ast.expr | None) -> str:
    """The type of an attribute set without an annotation, from its value; `Any` when it cannot be told."""
    if isinstance(value, ast.Constant):
        if isinstance(value.value, bool):
            return "bool"
        if isinstance(value.value, (int, float, str)):
            return type(value.value).__name__
    if isinstance(value, ast.Call) and isinstance(value.func, (ast.Name, ast.Attribute)):
        text = ast.unparse(value.func)
        if text[:1].isupper() or "." in text and text.rsplit(".", 1)[1][:1].isupper():
            return text
    return "Any"


def _attributes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, tuple[str, set[str]]]:
    """The attributes `self.<name>` a method sets, with the type it gives them and the names that type reads."""
    found: dict[str, tuple[str, set[str]]] = {}
    for node in ast.walk(function):
        if isinstance(node, ast.AnnAssign) and _is_self(node.target):
            assert isinstance(node.target, ast.Attribute)
            found[node.target.attr] = (ast.unparse(node.annotation), _names(node.annotation))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                elements = target.elts if isinstance(target, ast.Tuple) else [target]
                for element in elements:
                    if _is_self(element) and isinstance(element, ast.Attribute) and element.attr not in found:
                        value = node.value if element is target else None
                        kind = _inferred(value)
                        found[element.attr] = (kind, _names(ast.parse(kind, mode="eval")))
    return found


def _is_self(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self"


def generate() -> str:
    core = _tree(PACKAGE / "core.py")
    classes: list[tuple[str, ast.ClassDef, dict[str, str]]] = [("core", _class(core, CLASS), _bindings(core, "core"))]
    for name, module in _mixins(core):
        tree = _tree(PACKAGE / f"{module}.py")
        classes.append((module, _class(tree, name), _bindings(tree, module)))

    attributes: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    imports: set[str] = set()
    builtin = set(dir(builtins))

    def need(names: set[str], bindings: dict[str, str], where: str) -> None:
        for name in names:
            if name in builtin or name in ("Any", "self", "cls"):
                continue
            if name not in bindings:
                raise LookupError(f"{where}: {name} is not imported where it is used")
            imports.add(bindings[name])

    # The attributes first: the constructor's, then any a mixin sets that it does not.
    for module, cls, bindings in classes:
        for node in cls.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for attr, (kind, names) in _attributes(node).items():
                    if attr in attributes:
                        continue
                    attributes[attr] = kind
                    need(names, bindings, f"{module}.{attr}")
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                attributes.setdefault(node.target.id, ast.unparse(node.annotation))
                need(_names(node.annotation), bindings, f"{module}.{node.target.id}")

    # Then the methods and properties, the first in the class's order winning, as at run time.
    for module, cls, bindings in classes:
        for node in cls.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name in SKIPPED:
                continue
            decorators = _decorators(node)
            setter = any(text.endswith((".setter", ".deleter")) for text in decorators)
            if node.name in members and not setter:
                continue
            if node.name in attributes and not decorators:
                continue
            args = _strip_defaults(node.args)
            need({name for annotation in _annotations(node.args) for name in _names(annotation)}, bindings, module)
            need(_names(node.returns), bindings, module)
            returns = "" if node.returns is None else f" -> {ast.unparse(node.returns)}"
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            if "asynccontextmanager" in decorators and isinstance(node.returns, ast.Subscript):
                # What the decorator makes of the generator: a method that returns an async context manager.
                decorators = [text for text in decorators if text != "asynccontextmanager"]
                inner = node.returns.slice
                if isinstance(inner, ast.Tuple):
                    inner = inner.elts[0]
                returns = f" -> AbstractAsyncContextManager[{ast.unparse(inner)}]"
                prefix = "def"
                imports.add("from contextlib import AbstractAsyncContextManager")
            lines = [f"    @{text}" for text in decorators]
            lines.append(f"    {prefix} {node.name}({ast.unparse(args)}){returns}: ...")
            members.setdefault(node.name, []).extend(lines)

    for name in list(attributes):
        if name in members:
            # A property of the class shadows the attribute of the same name set through it.
            del attributes[name]

    body = [f"    {name}: {kind}" for name, kind in sorted(attributes.items())]
    for name in sorted(members):
        body.extend(members[name])
    guarded = "\n".join(f"    {line}" for line in sorted(imports))
    return (
        HEADER
        + "\nif TYPE_CHECKING:\n"
        + guarded
        + "\n\n\nclass ChargerHost(Protocol):\n"
        + '    """Everything a mixin of `ChargingController` may reach on the one state (the module)."""\n\n'
        + "\n".join(body)
        + "\n"
    )


def main() -> int:
    text = generate()
    if "--check" in sys.argv:
        if not HOST.exists() or HOST.read_text(encoding="utf-8") != text:
            print("execution/controller/host.py is not what the controller says: python tools/gen_charger_host.py")
            return 1
        return 0
    HOST.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
