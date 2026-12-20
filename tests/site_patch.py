"""The one way a test replaces a module global of the site controller (`site/site_capacity_controller`): a check the
regulator's decision is applied through (`applyability_failure`), a lookup of a charger (`controller_for`), a timer
(`async_call_later`), the compile-time gate (`ACTIVE_CONTROL_READY`).

A function reads a global from the module it is defined in. Once the controller is more than one module, a
`monkeypatch.setattr(site_capacity_controller, name, ...)` on the package the code was moved out of would change
nothing and the test would go on passing or failing for another reason. So every such patch goes through `patch`: it
sets the name in each module whose code reads it (`READ_IN`), and refuses a name that is not listed, not defined there,
or not read by that module's code. `test_site_patch.py` proves the list is exactly where the controller's code reads
each name. A test that needs such a global's value reads it with `read`.

A move of code between the controller's modules changes `READ_IN` in the same commit."""

from __future__ import annotations

import dis
import importlib
import pkgutil
from functools import cache
from types import CodeType, ModuleType
from typing import Any, Final

import pytest

from custom_components.spotnav.site import site_capacity_controller as controller

#: Each patched name -> the controller's modules whose code reads it as a global, by name under `site`.
READ_IN: Final[dict[str, tuple[str, ...]]] = {
    "ACTIVE_CONTROL_READY": ("site_capacity_controller.active_control", "site_capacity_controller.regulation"),
    "applyability_failure": (
        "site_capacity_controller.apply",
        "site_capacity_controller.lowering",
        "site_capacity_controller.unread",
    ),
    "async_call_later": ("site_capacity_controller.lowering", "site_capacity_controller.resume"),
    "calculate_site_capacity": ("site_capacity_controller.readings",),
    "controller_for": (
        "site_capacity_controller.active_control",
        "site_capacity_controller.apply",
        "site_capacity_controller.credits",
        "site_capacity_controller.diagnostics",
        "site_capacity_controller.helpers",
        "site_capacity_controller.life",
        "site_capacity_controller.phases",
        "site_capacity_controller.readings",
        "site_capacity_controller.regulation",
        "site_capacity_controller.resume",
        "site_capacity_controller.sign_check",
        "site_capacity_controller.switched",
        "site_capacity_controller.target",
        "site_capacity_controller.target_release",
        "site_capacity_controller.target_status",
        "site_capacity_controller.unread",
    ),
    "domain_data": (
        "site_capacity_controller.diagnostics",
        "site_capacity_controller.helpers",
        "site_capacity_controller.target",
        "site_capacity_controller.target_release",
    ),
    "_LOGGER": (
        "site_capacity_controller.active_control",
        "site_capacity_controller.apply",
        "site_capacity_controller.core",
        "site_capacity_controller.credits",
        "site_capacity_controller.helpers",
        "site_capacity_controller.house",
        "site_capacity_controller.inverter_meter",
        "site_capacity_controller.life",
        "site_capacity_controller.lowering",
        "site_capacity_controller.measurement_lost",
        "site_capacity_controller.phases",
        "site_capacity_controller.readings",
        "site_capacity_controller.regulation",
        "site_capacity_controller.resume",
        "site_capacity_controller.sign_check",
        "site_capacity_controller.split_phase",
        "site_capacity_controller.stepping",
        "site_capacity_controller.target",
        "site_capacity_controller.target_release",
        "site_capacity_controller.target_status",
        "site_capacity_controller.unmeasured_phase",
        "site_capacity_controller.unread",
    ),
    "preview_for": ("site_capacity_controller.target", "site_capacity_controller.target_release"),
}


def module(name: str) -> ModuleType:
    """A controller module by its name under `site` (`site_capacity_controller`, `site_capacity_controller.core`)."""
    return importlib.import_module(f"{controller.__name__.rsplit('.', 1)[0]}.{name}")


def listed(name: str) -> tuple[ModuleType, ...]:
    """The modules `READ_IN` names for the global `name`."""
    return tuple(module(short) for short in READ_IN[name])


def family() -> tuple[ModuleType, ...]:
    """The controller's modules: the package itself and every module in it."""
    path = getattr(controller, "__path__", None)
    if path is None:
        return (controller,)
    return (controller, *(
        importlib.import_module(f"{controller.__name__}.{info.name}") for info in pkgutil.iter_modules(path)
    ))


def _globals_read(code: CodeType) -> set[str]:
    names = {instruction.argval for instruction in dis.get_instructions(code) if instruction.opname == "LOAD_GLOBAL"}
    for const in code.co_consts:
        if isinstance(const, CodeType):
            names |= _globals_read(const)
    return names


@cache
def globals_read(module: ModuleType) -> frozenset[str]:
    """The globals the module's functions and methods read when they run (never what its own top level reads once
    at import: a patch cannot reach that)."""
    file = module.__file__
    assert file is not None
    with open(file, encoding="utf-8") as source:
        return frozenset(_globals_read(compile(source.read(), file, "exec")))


def readers(name: str) -> tuple[ModuleType, ...]:
    """The controller's modules whose code reads the global `name`."""
    return tuple(member for member in family() if name in globals_read(member))


def patch(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """Replace the controller's global `name` with `value` where the controller's code reads it, for the test."""
    if name not in READ_IN:
        raise LookupError(f"{name}: not a listed global of the site controller (tests/site_patch.py)")
    for member in listed(name):
        if name not in vars(member):
            raise LookupError(f"{name}: not defined in {member.__name__}")
        if name not in globals_read(member):
            raise LookupError(f"{name}: no code in {member.__name__} reads it")
        monkeypatch.setattr(member, name, value)


def read(name: str) -> Any:
    """The controller's global `name` as its code reads it now (a test's replacement, if one was made): never read it from
    the package, which only names the constants and would show the value before the replacement."""
    values = [vars(member)[name] for member in listed(name)]
    assert all(value is values[0] for value in values), f"{name}: the controller's modules read different values"
    return values[0]
