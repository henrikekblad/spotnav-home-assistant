"""The guard on `tests/site_patch.py`: every global of the site controller that a test replaces is replaced
in exactly the modules whose code reads it, and no test goes around the helper."""

from __future__ import annotations

import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests import site_patch

_SENTINEL = object()


@pytest.mark.parametrize("name", sorted(site_patch.READ_IN))
def test_a_listed_global_is_patched_in_every_controller_module_whose_code_reads_it_and_nowhere_else(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = site_patch.listed(name)
    assert listed, name
    assert {module.__name__ for module in listed} == {module.__name__ for module in site_patch.readers(name)}
    site_patch.patch(monkeypatch, name, _SENTINEL)
    for module in listed:
        # What the module's own functions and methods read from now on is the test's value.
        functions = _functions(module)
        assert functions and all(function.__globals__[name] is _SENTINEL for function in functions), module


def _functions(module: ModuleType) -> list[Any]:
    """The functions defined in the module, its classes' methods among them."""
    found: list[Any] = []
    for value in vars(module).values():
        if getattr(value, "__module__", None) != module.__name__:
            continue
        members = vars(value).values() if isinstance(value, type) else (value,)
        for member in members:
            member = getattr(member, "__func__", member)
            member = getattr(member, "fget", member)
            # Written in the module (a dataclass's generated methods are not).
            if getattr(member, "__globals__", None) is vars(module):
                found.append(member)
    return found


def test_a_name_no_controller_code_reads_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(LookupError):
        site_patch.patch(monkeypatch, "NO_SUCH_GLOBAL", 1)
    # Defined in the module, but only read at import (a constant no function reads): a patch would change nothing.
    module = site_patch.family()[0]
    short = module.__name__.split(".site.", 1)[1]
    unread = next(
        name for name in vars(module)
        if name.isupper() and not any(name in site_patch.globals_read(member) for member in site_patch.family())
    )
    monkeypatch.setitem(site_patch.READ_IN, unread, (short,))
    with pytest.raises(LookupError):
        site_patch.patch(monkeypatch, unread, 1)
    # Listed for a module that does not define it.
    monkeypatch.setitem(site_patch.READ_IN, "NO_SUCH_GLOBAL", (short,))
    with pytest.raises(LookupError):
        site_patch.patch(monkeypatch, "NO_SUCH_GLOBAL", 1)


def test_no_test_replaces_or_reads_a_replaced_controller_global_without_the_helper() -> None:
    names = {module.__name__ for module in site_patch.family()}
    aliases = re.compile(
        r"^\s*(?:from (custom_components\.spotnav\.site(?:\.site_capacity_controller)?) import (\([^)]*\)|.+)"
        r"|import (custom_components\.spotnav\.site\.site_capacity_controller\S*) as (\w+))$",
        re.MULTILINE,
    )
    for path in sorted(Path(__file__).parent.rglob("*.py")):
        if path.name == "site_patch.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert "spotnav.site.site_capacity_controller" not in "".join(
            re.findall(r"(?:setattr|patch)\(\s*\"[^\"]*\"", text)
        ), path.name
        modules: set[str] = set()
        for package, imported, dotted, alias in aliases.findall(text):
            if dotted:
                modules.add(alias)
                continue
            for part in imported.strip("()").split(","):
                source, _, alias = part.split("#")[0].strip().partition(" as ")
                if f"{package}.{source}" in names:
                    modules.add(alias or source)
        for module in modules:
            hits = re.findall(rf"setattr\(\s*{re.escape(module)}\s*,\s*\"(\w+)\"", text)
            assert hits == [], f"{path.name}: {hits} replaced on the module, not through tests/site_patch.py"
            # Nor reads one there: the package would show the value before a replacement.
            read = [name for name in re.findall(rf"\b{re.escape(module)}\.(\w+)", text) if name in site_patch.READ_IN]
            assert read == [], f"{path.name}: {read} read from the module, not with site_patch.read"


def test_a_replaced_global_is_read_back_as_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in site_patch.READ_IN:
        site_patch.patch(monkeypatch, name, _SENTINEL)
        assert site_patch.read(name) is _SENTINEL
