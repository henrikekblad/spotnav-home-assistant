"""The recorder behind the charging controller's golden traces (`test_charger_golden_traces.py`).

While a recorded scenario runs (`SCENARIOS`, marked `charger_golden` by `conftest.py`), every `ChargingController`
built is watched, and the trace records in order:

* each service call the execution code makes (the controller, its adapters, the other execution parts: `OWN_CODE`),
  as `domain.service` and its data, and an error it raised;
* each line the controller logs (its level and text, never the logger's name, which a move between modules changes);
* after each `_notify` of a controller, after each such call and once at the end: what changed in everything that
  controller keeps (its attributes, read with `vars` and never through a property; the integration's own objects
  nested in them down to `DEPTH` levels; Home Assistant's objects, callables and locks by their type alone).

Nothing the trace holds names a module, a memory address, a random id or a method's class: code moved between modules
(or to a mixin) leaves it as it was, a change of behaviour does not. The clock is frozen at `T0` when a scenario
begins, so a scenario that froze none, or froze the real time, records the same dates on every run.
"""

from __future__ import annotations

import dataclasses
import enum
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest
from freezegun import api as freezegun_api
from homeassistant.core import ServiceRegistry

from custom_components.spotnav import log_buffer
from custom_components.spotnav.execution.controller import ChargingController

FIXTURES = Path(__file__).parent / "fixtures" / "charger" / "golden"
#: Where the clock stands when a scenario begins.
T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
#: Record the traces instead of comparing them.
RECORD = bool(os.environ.get("SPOTNAV_RECORD_GOLDEN"))
#: The catch-up after a missed departure is not among them: Auto drives it from the relay's prices, whose fetches
#: race with its timers, so even the order of its starts and stops differs from run to run. What the controller does
#: for it is a plain start and stop, recorded in the other scenarios.
#: The scenarios: each test module under `tests/` and its tests that are recorded (every parameter of one).
SCENARIOS: dict[str, tuple[str, ...]] = {
    "test_window_hold": (
        "test_a_charge_that_starts_by_itself_between_windows_is_stopped_once",
        "test_a_second_start_after_the_hold_is_respected_and_noticed",
        "test_the_next_window_starts_as_usual_and_ends_the_session",
    ),
    "test_window_end_owner": (
        "test_a_plan_charge_stops_at_a_window_end_and_the_plan_stays",
        "test_a_plan_charge_stops_at_the_last_window_end_and_the_plan_ends",
        "test_a_persons_start_goes_on_past_a_window_end",
        "test_a_solar_start_inside_a_window_goes_on_past_its_end",
    ),
    "test_window_start_retry": (
        "test_a_start_the_charger_ignores_is_sent_again_three_times_and_no_more",
        "test_an_easee_left_awaiting_start_is_resumed_again_until_it_charges",
        "test_a_car_that_finished_by_itself_is_not_resumed_at_the_next_windows",
    ),
    "test_manual_pause": (
        "test_a_stop_pauses_auto_for_the_plug_in_and_clears_its_plan",
        "test_a_stop_survives_a_restart_inside_the_window",
        "test_an_unplug_ends_a_stop",
        "test_a_start_replaces_a_stop_and_a_stop_a_start",
    ),
    "test_solar_execution": (
        "test_surplus_rises_starts_a_short_cloud_survives_a_lasting_drop_stops",
        "test_restart_adoption_does_not_cycle_the_contactor_and_still_stops_normally",
    ),
    "test_yield_stepping_wiring": (
        "test_enabled_on_the_real_condition_a_probe_write_reaches_the_charger",
        "test_urgent_revert_reaches_the_charger_without_the_dwell",
    ),
    "test_solar_phase_execution": (
        "test_a_start_on_two_kw_of_sun_is_made_on_one_phase_set_right_before_it",
        "test_a_dip_to_one_kw_stops_without_a_switch",
        "test_rising_sun_switches_back_to_three_phases_after_the_up_delay_minimum_first",
        "test_a_plan_window_start_sets_three_phases_before_the_start",
    ),
    "test_top_off": (
        "test_a_tapering_car_finishes_within_the_extension",
        "test_the_top_off_ends_an_hour_past_the_window_as_a_normal_end",
        "test_a_persons_stop_ends_the_top_off",
    ),
    "test_target_soc": (
        "test_the_real_controller_stops_on_the_estimate_and_records_which",
    ),
    "test_target_stop_lifetime": (
        "test_the_field_case_arming_three_hours_later_then_charging_after_the_car_drove",
    ),
    "test_commands_before_charger_ready": (
        "test_a_stop_before_the_window_goes_out_once_the_charger_is_ready",
        "test_a_window_start_goes_out_once_the_charger_is_ready_at_the_plan_current",
        "test_a_charger_that_never_becomes_ready_is_given_up_on_once",
        "test_an_offline_charger_is_logged_as_offline_once_per_outage",
    ),
    "test_field_offline_unplugged_27_november": (
        "test_the_field_night_offline_and_unplugged_sends_and_tells_nothing",
        "test_a_car_plugged_in_after_the_outage_is_started_and_told_it_will_not_be_ready",
    ),
    "test_replug": (
        "test_a_plug_in_inside_an_open_window_starts_it",
        "test_a_plug_in_outside_every_window_starts_nothing_and_a_self_start_is_held",
        "test_a_plug_in_with_the_target_reached_ends_the_plan_instead",
    ),
    "test_plan_car_ended": (
        "test_the_night_of_10_october_the_car_full_by_the_estimate_ends_the_plan",
        "test_a_car_that_ended_the_charge_short_of_full_keeps_the_plan",
        "test_an_easee_car_that_ends_the_plans_charge_itself_is_the_cars_end_not_an_outside_pause",
    ),
    "test_car_start": (
        "test_a_refusing_car_has_its_charge_started_once_and_taking_it_tells_nothing",
        "test_a_car_that_still_refuses_is_told_once_and_its_end_comes_as_before",
    ),
    "test_person_stop_blind_charger": (
        "test_the_cars_plug_sensor_ends_the_stop_at_a_charger_that_cannot_tell_and_the_plug_in_runs_the_plan",
    ),
    "test_min_soc_floor": (
        "test_below_the_floor_it_charges_at_once_and_stops_at_the_floor_with_no_plan",
        "test_a_plan_window_open_now_takes_the_charge_over_at_the_floor",
        "test_under_the_sun_it_charges_at_once_and_hands_the_charge_to_the_sun_at_the_floor",
        "test_a_persons_stop_wins_over_the_floor",
    ),
    "test_stop_held_at_floor": (
        "test_a_stop_held_at_the_floor_keeps_the_owner_and_the_plan_and_says_so",
        "test_a_window_end_held_at_the_floor_is_tried_again",
    ),
    "test_stop_not_executed": (
        "test_a_last_window_end_whose_stop_is_not_executed_is_retried",
    ),
    "test_charger_closed_loop": (
        "test_an_overload_the_adapter_cannot_lower_in_time_stops_the_charge_and_writes_nothing",
    ),
    "test_ocpp_012_compatibility": (
        "test_a_stored_target_is_all_it_takes_to_apply_a_current",
        "test_a_refused_configure_reports_not_applied_and_writes_nothing_else",
    ),
    "test_charger_handback": (
        "test_a_stop_of_spotnavs_own_is_undone",
        "test_disabling_the_charger_hands_it_back_as_a_removal_does",
        "test_disabling_leaves_a_persons_stop_as_a_removal_does",
        "test_a_disabled_charger_enabled_again_starts_afresh",
        "test_removal_gives_back_the_current_the_charger_had_before_spotnav",
        "test_the_recorded_current_survives_a_restart",
    ),
    "test_restart_memory": (
        "test_a_charge_balancing_paused_is_still_resumed_after_a_restart",
        "test_a_persons_override_of_the_hold_is_still_respected_after_a_restart",
        "test_an_easee_pause_of_ours_is_still_ours_after_a_restart",
    ),
    "test_restart_running_charge": (
        "test_a_restart_inside_the_window_keeps_the_plans_charge_with_its_request",
        "test_a_restart_outside_the_windows_stops_the_charge_once_the_charger_is_ready",
    ),
    "test_zaptec_pause_resume": (
        "test_a_zaptec_spotnav_paused_is_resumed_at_the_next_window",
    ),
    "test_charger_test_hold": (
        "test_a_charge_begun_under_the_hold_is_stopped_a_bounded_number_of_times",
    ),
    "test_controller": (
        "test_requested_current_survives_a_stop_and_is_reused_on_the_next_start",
        "test_requested_current_is_restored_after_a_restart",
        "test_change_configuration_start_reads_and_rewrites_the_assigned_current",
        "test_a_sub_floor_current_sends_nothing_and_is_not_called_a_failure",
    ),
    "test_switch_only_balancing": (
        "test_over_the_fuse_the_commandable_charger_is_lowered_first_then_the_switch_one_paused_and_resumed",
        "test_a_start_the_cap_held_back_is_resumed_once_its_whole_current_fits",
        "test_a_site_step_is_learned_through_the_site_for_a_charger_with_no_reading",
    ),
    "test_charger_controller_paths": (
        "test_a_button_pair_is_started_and_always_stopped",
        "test_a_session_start_writes_the_current_before_the_start",
        "test_a_reduction_the_fuse_needs_that_cannot_be_written_in_time_stops_the_charge",
        "test_a_pause_below_the_floor_stops_the_charge_instead_of_writing_zero",
        "test_easee_is_told_its_limit_again_when_a_car_is_plugged_in",
    ),
}

#: How deep the integration's own objects kept on a controller are followed.
DEPTH = 4
#: The controller's attributes the trace leaves out: Home Assistant, the collaborators it was handed (the execution
#: boundary, the debug bundle's keeper), its listeners, which other parts add as their own setup runs, and when it
#: started (it never changes, and what it decides shows as the level of the lines it tells).
LEFT_OUT: frozenset[str] = frozenset(
    {"hass", "_automatic_gate", "_debug_day", "_listeners", "_charge_state_listeners", "_started_at"}
)
#: Attributes left out at any depth: whether a store's delayed save is still waiting (the executor's timing).
LEFT_OUT_NESTED: frozenset[str] = frozenset({"_dirty", "_save_waits"})
#: The code whose service calls and lines are recorded: the controller and what it drives (the adapters, the
#: other execution parts). A call another part of the integration makes on its own timer is not the controller's.
OWN_CODE = "custom_components.spotnav.execution"
OWN_LOGGER = "custom_components.spotnav.execution.controller"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")
#: A registry's or a uuid's random id, named in a trace by the order it first appears in (`<id1>`, ...).
_RANDOM_ID = re.compile(
    r"\b[0-9a-f]{32}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9A-HJKMNP-TV-Z]{26}\b"
)
_IDS: dict[str, str] = {}
#: A time of day in a line or a value, as the real clock gives it.
_CLOCK = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d+)?)?([+-]\d\d:\d\d|Z)?|\b\d\d:\d\d(:\d\d)?\b")
_GONE = "<gone>"

#: Scenarios whose steps race with what runs on the loop's real clock (the plan watch's and the phase sample's
#: intervals, a store loaded in the executor, a relay fetch), so what the controller keeps between two of its calls, and
#: where its lines fall among them, depends on which came first: only their calls are recorded, in order, and what the
#: controllers keep at the end.
AT_THE_END: frozenset[str] = frozenset(
    {
        "test_person_stop_blind_charger::"
        "test_the_cars_plug_sensor_ends_the_stop_at_a_charger_that_cannot_tell_and_the_plug_in_runs_the_plan",
        "test_switch_only_balancing::"
        "test_over_the_fuse_the_commandable_charger_is_lowered_first_then_the_switch_one_paused_and_resumed",
    }
)


def _frozen() -> bool:
    """Whether the clock is frozen now (`freezer`, `freeze_time`): the real clock's times differ from run to run."""
    return bool(freezegun_api.freeze_factories)


def _alias(match: re.Match[str]) -> str:
    return _IDS.setdefault(match.group(0), f"<id{len(_IDS) + 1}>")


#: The integration's version, as its manifest says: a trace names it `<version>`, so a release does not change it.
_VERSION: str = json.loads(
    (Path(__file__).resolve().parent.parent / "custom_components" / "spotnav" / "manifest.json").read_text()
)["version"]


def _text(value: str) -> str:
    value = _RANDOM_ID.sub(_alias, _ADDRESS.sub("0x?", value)).replace(_VERSION, "<version>")
    return value if _frozen() else _CLOCK.sub("<time>", value)


def _plain(value: Any, depth: int, seen: set[int], root: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, enum.Enum):
        return _plain(value.value, depth, seen, root)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat() if _frozen() else "<time>"
    if isinstance(value, timedelta):
        return {"timedelta_s": value.total_seconds()}
    if value is root:
        return "<controller>"
    if isinstance(value, ChargingController):
        return f"<controller {value.entry_id}>"
    if id(value) in seen:
        return "<cycle>"
    if isinstance(value, Mapping):
        seen = seen | {id(value)}
        if all(isinstance(key, (str, int, float, bool, enum.Enum)) or key is None for key in value):
            return {
                _text(str(_plain(key, 0, seen, root))): _plain(item, depth, seen, root)
                for key, item in sorted(value.items(), key=lambda kv: str(kv[0]))
            }
        # Keys that are objects (a task, a callable): the pairs, by what they show.
        pairs = [[_plain(key, 0, seen, root), _plain(item, depth, seen, root)] for key, item in value.items()]
        return sorted(pairs, key=lambda pair: json.dumps(pair, sort_keys=True, default=str))
    if isinstance(value, (list, tuple)):
        seen = seen | {id(value)}
        return [_plain(item, depth, seen, root) for item in value]
    if isinstance(value, (set, frozenset)):
        seen = seen | {id(value)}
        items = [_plain(item, depth, seen, root) for item in value]
        return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, default=str))
    module = type(value).__module__ or ""
    name = type(value).__qualname__
    if callable(value) and not dataclasses.is_dataclass(value) and not hasattr(value, "__dict__"):
        return "<fn>"
    if isinstance(value, type) or callable(value) and not module.startswith("custom_components"):
        return "<fn>"
    if not module.startswith("custom_components") or depth <= 0:
        return f"<{name}>"
    seen = seen | {id(value)}
    if dataclasses.is_dataclass(value):
        fields = {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    else:
        fields = dict(vars(value)) if hasattr(value, "__dict__") else {}
        for slot in getattr(type(value), "__slots__", ()):
            if hasattr(value, slot):
                fields[slot] = getattr(value, slot)
    return {
        "__type": name,
        **{key: _plain(item, depth - 1, seen, root) for key, item in sorted(fields.items()) if key not in LEFT_OUT_NESTED},
    }


def _flat(value: Any, prefix: str, into: dict[str, Any]) -> None:
    if isinstance(value, dict) and value:
        for key, item in value.items():
            _flat(item, f"{prefix}.{key}" if prefix else key, into)
    else:
        into[prefix] = value


def kept(controller: ChargingController) -> dict[str, Any]:
    """Everything the controller keeps, flattened to `path -> value`."""
    fields = {key: item for key, item in vars(controller).items() if key not in LEFT_OUT}
    flat: dict[str, Any] = {}
    _flat(_plain(fields, DEPTH, set(), controller), "", flat)
    return flat


class Recorder:
    """The trace of one test."""

    def __init__(self, *, steps: bool = True) -> None:
        #: Whether what the controllers keep is recorded at each step, or only at the end (`AT_THE_END`).
        self.steps = steps
        self.events: list[dict[str, Any]] = []
        self.controllers: list[ChargingController] = []
        self._last: dict[int, dict[str, Any]] = {}

    def _name(self, controller: ChargingController) -> str:
        same = [other for other in self.controllers if other.entry_id == controller.entry_id]
        return f"{controller.entry_id}#{same.index(controller)}"

    def snap(self, why: str) -> None:
        if not self.steps and why != "end":
            return
        for controller in self.controllers:
            now = kept(controller)
            before = self._last.get(id(controller), {})
            diff = {key: value for key, value in now.items() if before.get(key, _GONE) != value or key not in before}
            diff |= {key: _GONE for key in before if key not in now}
            self._last[id(controller)] = now
            if diff:
                self.events.append({"kept": self._name(controller), "after": why, "diff": dict(sorted(diff.items()))})

    def call(self, domain: str, service: str, data: Any) -> None:
        self.events.append({"call": f"{domain}.{service}", "data": _plain(data or {}, 2, set(), None)})

    def log(self, record: logging.LogRecord) -> None:
        if not self.steps:
            # Its lines interleave with the calls as the loop's real clock fires the watches' intervals.
            return
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed line is recorded as its template
            message = str(record.msg)
        self.events.append({"log": record.levelname, "msg": _text(message)})


class _Lines(logging.Handler):
    def __init__(self, recorder: Recorder) -> None:
        super().__init__(logging.DEBUG)
        self.recorder = recorder

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == OWN_LOGGER or record.name.startswith(f"{OWN_LOGGER}."):
            self.recorder.log(record)


def _from_own_code() -> bool:
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_globals.get("__name__", "").startswith(OWN_CODE):
            return True
        frame = frame.f_back
    return False


def install(monkeypatch: pytest.MonkeyPatch, *, steps: bool = True) -> tuple[Recorder, Callable[[], None]]:
    """Watch every controller built from now on; the second value ends the recording (the logger's level back)."""
    recorder = Recorder(steps=steps)
    _IDS.clear()
    built = ChargingController.__init__
    notify = ChargingController._notify
    service_call = ServiceRegistry.async_call

    def init(self: ChargingController, *args: Any, **kwargs: Any) -> None:
        built(self, *args, **kwargs)
        recorder.controllers.append(self)
        recorder.snap(f"init {self.entry_id}")

    def notified(self: ChargingController) -> None:
        notify(self)
        recorder.snap(f"notify {self.entry_id}")

    async def called(
        self: ServiceRegistry, domain: str, service: str, service_data: Any = None, *args: Any, **kwargs: Any
    ) -> Any:
        if not _from_own_code():
            return await service_call(self, domain, service, service_data, *args, **kwargs)
        recorder.snap(f"before {domain}.{service}")
        recorder.call(domain, service, service_data)
        try:
            result = await service_call(self, domain, service, service_data, *args, **kwargs)
        except BaseException as error:
            recorder.events.append({"raised": type(error).__name__})
            raise
        recorder.snap(f"after {domain}.{service}")
        return result

    monkeypatch.setattr(ChargingController, "__init__", init)
    monkeypatch.setattr(ChargingController, "_notify", notified)
    monkeypatch.setattr(ServiceRegistry, "async_call", called)
    logger = logging.getLogger("custom_components.spotnav")
    handler = _Lines(recorder)
    # The level set on the logger itself, never `logger.level`: once the debug bundle's buffer is attached, that is a
    # property reporting at least INFO (`log_buffer._CapturingLogger`), and setting it back would leave INFO set where
    # nothing was, so the next test's DEBUG lines would never reach its `caplog`.
    level = logger.__dict__.get(log_buffer._USER_LEVEL, logger.__dict__.get("level", logging.NOTSET))
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    def stop() -> None:
        recorder.snap("end")
        logger.removeHandler(handler)
        logger.setLevel(level)

    return recorder, stop


def steps(module: str, name: str) -> bool:
    """Whether the scenario's trace records what the controllers keep at each step (else only at its end)."""
    return f"{module}::{name}" not in AT_THE_END


def listed(module: str, name: str) -> bool:
    """Whether the test `name` of `tests/<module>.py` is a recorded scenario."""
    return name in SCENARIOS.get(module, ())


def fixture_path(module: str, nodename: str) -> Path:
    """The trace of the test `nodename` (its parameters included) of `tests/<module>.py`."""
    name = f"{module.removeprefix('test_')}__{nodename.removeprefix('test_')}"
    return FIXTURES / (re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") + ".json")


def finish(path: Path, events: list[dict[str, Any]]) -> None:
    """Write the trace when recording, else compare it with the one recorded."""
    if RECORD:
        write(path, events)
        return
    assert path.exists(), f"{path.name}: no trace recorded (SPOTNAV_RECORD_GOLDEN=1)"
    compare(path, events)


def compare(path: Path, events: list[dict[str, Any]]) -> None:
    """The trace equals the one recorded, or the first difference with what came before it."""
    expected = json.loads(path.read_text(encoding="utf-8"))
    got = json.loads(json.dumps(events, default=str))
    if got == expected:
        return
    for index, (left, right) in enumerate(zip(expected, got, strict=False)):
        if left != right:
            if "diff" in left and "diff" in right:
                # Only the keys that differ.
                was, now = left["diff"], right["diff"]
                keys = [key for key in sorted(set(was) | set(now)) if was.get(key, "<absent>") != now.get(key, "<absent>")]
                left = {**left, "diff": {key: was.get(key, "<absent>") for key in keys}}
                right = {**right, "diff": {key: now.get(key, "<absent>") for key in keys}}
            before = [
                event.get("call") or event.get("msg") or event.get("after") for event in expected[max(0, index - 5) : index]
            ]
            raise AssertionError(
                f"{path.name}: event {index} differs\n--- after: {before}\n"
                f"--- recorded:\n{json.dumps(left, indent=1)[:3000]}\n--- now:\n{json.dumps(right, indent=1)[:3000]}"
            )
    raise AssertionError(f"{path.name}: {len(expected)} events recorded, {len(got)} now")


def write(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(events, indent=0, sort_keys=False, default=str) + "\n", encoding="utf-8")
