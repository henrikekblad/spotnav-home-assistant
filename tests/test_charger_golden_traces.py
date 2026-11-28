"""The charging controller pinned call by call before `execution/controller.py` was split into a package of modules.

A set of the suite's own scenarios (`tests/charger_golden.py` `SCENARIOS`) is recorded while it runs against the real
controller: every service call sent (start, stop, current, phases, OCPP), every line logged, and after every `_notify`,
every call and at the end what each controller keeps, as a diff. Each trace is compared with the one recorded on the
code as it was (`fixtures/charger/golden/<module>__<test>.json`) once the scenario's own test has run, in the scenario's
own module, so it runs with that module's fixtures; a move of code between modules must leave every fixture as it is.

The scenarios cover a plan's window start and end, a person's pause and resume, the sun's start and stop with yield
stepping and phase switching, the catch-up after a missed departure, a target stop and the top-off, a charger offline
or unavailable and back, a plug-in, an unplug and a charge the car ended, a person's Stop held, the minimum state of
charge, a switched-current charger, OCPP, the hand-back when an entry is disabled, and a restart.

Run them all: `pytest -m charger_golden`. Regenerate only on purpose, on the code whose behaviour is wanted:
`SPOTNAV_RECORD_GOLDEN=1 pytest -m charger_golden`. This module checks that the list and the fixtures agree."""

from __future__ import annotations

import importlib

import pytest

from tests import charger_golden


@pytest.mark.parametrize("module", sorted(charger_golden.SCENARIOS))
def test_every_scenario_is_a_test_of_its_module(module: str) -> None:
    tests = vars(importlib.import_module(f"tests.{module}"))
    missing = [name for name in charger_golden.SCENARIOS[module] if not callable(tests.get(name))]
    assert missing == []


def _owner(trace: str) -> bool:
    return any(
        trace == f"{stem}.json" or trace.startswith(f"{stem}_")
        for module, names in charger_golden.SCENARIOS.items()
        for stem in (charger_golden.fixture_path(module, name).stem for name in names)
    )


def test_every_scenario_has_its_trace_and_every_trace_a_scenario() -> None:
    traces = sorted(path.name for path in charger_golden.FIXTURES.glob("*.json"))
    for module, names in charger_golden.SCENARIOS.items():
        for name in names:
            stem = charger_golden.fixture_path(module, name).stem
            assert any(trace == f"{stem}.json" or trace.startswith(f"{stem}_") for trace in traces), stem
    assert [trace for trace in traces if not _owner(trace)] == []


def test_the_trace_names_no_module_and_no_address() -> None:
    """What makes a trace survive a move: no logger name, no module path, no memory address in it."""
    for path in charger_golden.FIXTURES.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert "execution.controller" not in text and "0x7f" not in text, path.name
