"""The one way a test replaces a module global of the charging controller (`execution/controller`): one of Home
Assistant's event helpers its timers and watches are armed with (`async_track_point_in_utc_time`,
`async_track_state_change_event`), the integration's runtime data (`domain_data`), the wait before a DC charger's
start write is tried again (`power_start_retry_sleep`), or how long a refused lowering reads what the charger carries (`PRESENT_READ_TIMEOUT_S`).

A function reads a global from the module it is defined in. Once the controller is more than one module, a
`monkeypatch.setattr(controller_module, name, ...)` on the module the code was moved out of would change nothing and
the test would go on passing or failing for another reason. So every such patch goes through `patch`: it sets the name
in each module whose code reads it (`READ_IN`), and refuses a name that is not listed, not defined there, or not read by
that module's code. `test_controller_patch.py` proves the list is exactly where the controller's code reads each name. A
test that needs such a global's value reads it with `read`.

A move of code between the controller's modules changes `READ_IN` in the same commit."""
from __future__ import annotations

import dis
import importlib
import pkgutil
from functools import cache
from types import CodeType, ModuleType
from typing import Any, Final

import pytest

from custom_components.spotnav.execution import controller

#: Each patched name -> the controller's modules whose code reads it as a global, by name under `execution`.
READ_IN: Final[dict[str, tuple[str, ...]]] = {
    "PRESENT_READ_TIMEOUT_S": ("controller.balancing",),
    "async_track_point_in_utc_time": ("controller.current", "controller.topping_off", "controller.windows"),
    "domain_data": ("controller.current",),
    "async_track_state_change_event": ("controller.connection", "controller.observation", "controller.target"),
    "power_start_retry_sleep": ("controller.start",),
}


def module(name: str) -> ModuleType:
    """A controller module by its name under `execution` (`controller`, `controller.core`)."""
    return importlib.import_module(f"{controller.__name__.rsplit('.', 1)[0]}.{name}")


def listed(name: str) -> tuple[ModuleType, ...]:
    """The modules `READ_IN` names for the global `name`."""
    return tuple(module(short) for short in READ_IN[name])


def family() -> tuple[ModuleType, ...]:
    """The controller's modules: `execution.controller` itself and, once it is a package, every module in it."""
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
        raise LookupError(f"{name}: not a listed global of the charging controller (tests/controller_patch.py)")
    for member in listed(name):
        if name not in vars(member):
            raise LookupError(f"{name}: not defined in {member.__name__}")
        if name not in globals_read(member):
            raise LookupError(f"{name}: no code in {member.__name__} reads it")
        monkeypatch.setattr(member, name, value)


def read(name: str) -> Any:
    """The controller's global `name` as its code reads it now (a test's replacement, if one was made): never read it
    from the package, which only names its parts and would show the value before the replacement."""
    values = [vars(member)[name] for member in listed(name)]
    assert all(value is values[0] for value in values), f"{name}: the controller's modules read different values"
    return values[0]
