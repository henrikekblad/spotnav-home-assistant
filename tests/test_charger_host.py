"""The charging controller's host protocol (`execution/controller/host.py`) is what the controller's code says
(`tools/gen_charger_host.py`), and it is the mixins' base for the type checker only: at run time each mixin derives
from `object`, so nothing of the protocol reaches the controller that runs."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Protocol

from custom_components.spotnav.execution.controller import ChargingController

TOOL = Path(__file__).resolve().parents[1] / "tools" / "gen_charger_host.py"


def _tool():
    spec = importlib.util.spec_from_file_location("gen_charger_host", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_host_is_what_the_controller_says() -> None:
    tool = _tool()
    assert tool.HOST.read_text(encoding="utf-8") == tool.generate(), "run: python tools/gen_charger_host.py"


def test_every_mixin_derives_from_object_at_run_time() -> None:
    mixins = ChargingController.__bases__
    assert len(mixins) > 10
    for mixin in mixins:
        assert mixin.__bases__ == (object,), mixin.__name__
    assert Protocol not in ChargingController.__mro__


def test_the_host_names_only_methods_the_controller_has() -> None:
    from custom_components.spotnav.execution.controller import host

    members = [
        name
        for name, value in vars(host.ChargerHost).items()
        if callable(value) or isinstance(value, property)
    ]
    assert len(members) > 100
    assert [name for name in members if not name.startswith("__") and not hasattr(ChargingController, name)] == []
