"""The world the site controller's golden traces run in (`tests/test_site_golden_traces.py`).

Real config entries for the site and its chargers (OCPP chargers whose current is set, plain switch chargers whose
current cannot be), a derived-mode meter on the phases the site has, a home battery's power where asked, the wall
clock frozen and moved by hand (`freezegun`), and a small closed loop: each charger draws what was last assigned to
it while its charge control is on, and the meter reads the house plus the chargers on every phase. Every command the
site gives a charger answers at once (an OCPP `AssignedCurrent` slot per charge point, the switch turns on or off).

Each step serialises what the site controller holds and shows (`site_state`), so a change of the controller's code
that changes nothing is a trace that stays byte for byte the same."""

from __future__ import annotations

import dataclasses
import enum
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers.storage import Store

from custom_components.spotnav.const import (
    CONF_CHARGER_PRIORITY,
    CONF_IMPORT_TARGET_KW,
    CONF_MEASURED_CURRENT_SOURCE,
    CURRENT_CONTROL_CHANGE_CONFIGURATION,
    DOMAIN,
    MEASUREMENT_MODE_DERIVED,
)
from custom_components.spotnav.execution.chargers.ocpp import assigned_amps_for_connector, rewrite_assigned_current

from .helpers import make_entry, make_site_entry
from .world import controller_of, separate_entities_source

FIXTURES = Path(__file__).parent / "fixtures" / "site" / "golden"
RECORD = bool(os.environ.get("SPOTNAV_RECORD_GOLDEN"))
V = 230.0
PHASES = ("L1", "L2", "L3")


def plain(value: Any) -> Any:
    """`value` as plain JSON: dataclasses field by field, mappings with their keys as text and sorted, sets sorted,
    instants as ISO text, floats to four places. Anything else by its type's name (never an address)."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        rounded = round(value, 4)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: plain(getattr(value, item.name)) for item in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted((plain(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, (list, tuple)) or type(value).__name__ == "deque":
        return [plain(item) for item in value]
    return f"<{type(value).__name__}>"


@dataclass
class Charger:
    """One member charger: `ocpp` (its current is set, `AssignedCurrent`) or `switch` (switched whole, at
    `switched_a`); on three phases, or one (`phase`, `None` for "Automatic", where the car really draws on
    `draws_on`)."""

    key: str
    kind: str = "ocpp"
    phases: int = 3
    phase: str | None = None
    draws_on: str = "L1"
    priority: str | None = None
    measured: bool = True
    switched_a: float = 10.0
    min_current_a: float = 6.0


@dataclass
class World:
    hass: HomeAssistant
    name: str
    frozen: Any
    chargers: dict[str, Charger]
    site_phases: tuple[str, ...]
    house_a: dict[str, float]
    voltage: dict[str, float] = field(default_factory=lambda: dict.fromkeys(PHASES, V))
    battery_w: float | None = None
    battery_entity: str | None = None
    #: The meter's power entities read unavailable (the measurement lost).
    meter_unavailable: bool = False
    #: Chargers whose own current sensors read unavailable.
    charger_unavailable: set[str] = field(default_factory=set)
    #: Per charger, steps during which its own current still reports what it reported before (an OCPP charger's meter
    #: values lag the site's meter), and what it reported last.
    lag: dict[str, int] = field(default_factory=dict)
    reported_a: dict[str, float] = field(default_factory=dict)
    #: Drive the site by its own listeners (a state written is a recompute), not by explicit passes.
    listeners: bool = False
    #: Whether a car is plugged in (every charger's `vehicle_connected`).
    plugged: bool = True
    slots: dict[str, str] = field(default_factory=dict)
    calls: list[list[Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    clock: Any = None
    site_entry: Any = None
    entries: dict[str, Any] = field(default_factory=dict)
    #: The overload episodes begun so far (`OverloadEpisodes.observe`).
    episodes: int = 0
    _logged: int = 0
    _called: int = 0

    # ---- the plant

    @property
    def controller(self) -> Any:
        return controller_of(self.hass, self.site_entry.entry_id)

    def entry_id(self, key: str) -> str:
        return f"{self.name}_{key}"

    def cc(self, key: str) -> Any:
        return controller_of(self.hass, self.entry_id(key))

    def switch_on(self, key: str) -> bool:
        state = self.hass.states.get(f"switch.{self.entry_id(key)}")
        return state is not None and state.state == "on"

    def drawn_a(self, key: str) -> float:
        charger = self.chargers[key]
        if not self.switch_on(key):
            return 0.0
        if charger.kind == "switch":
            return charger.switched_a
        amps = assigned_amps_for_connector(self.slots.get(self.entry_id(key), "1.16"), 1)
        return float(amps or 0)

    def charger_phases(self, key: str) -> tuple[str, ...]:
        charger = self.chargers[key]
        if charger.phases == 3 and len(self.site_phases) == 3:
            return PHASES
        return (charger.phase or charger.draws_on,)

    def phase_a(self, phase: str) -> float:
        amps = self.house_a.get(phase, 0.0)
        for key in self.chargers:
            if phase in self.charger_phases(key):
                amps += self.drawn_a(key)
        return amps

    def show(self) -> None:
        """The meter, the chargers and the battery report now, changed or not."""
        hass = self.hass
        site = f"{self.name}_site"
        for phase in self.site_phases:
            low = phase.lower()
            amps = self.phase_a(phase)
            volts = self.voltage[phase]
            power = "unavailable" if self.meter_unavailable else str(round(amps * (volts if volts > 0 else V), 3))
            if volts <= 0:
                power = "0.0"
            hass.states.async_set(f"sensor.{site}_power_{low}", power, {"unit_of_measurement": "W"}, force_update=True)
            hass.states.async_set(f"sensor.{site}_reactive_{low}", "0", {"unit_of_measurement": "var"}, force_update=True)
            hass.states.async_set(
                f"sensor.{site}_voltage_{low}", str(volts), {"unit_of_measurement": "V"}, force_update=True
            )
        for key, charger in self.chargers.items():
            if not charger.measured:
                continue
            phases = self.charger_phases(key)
            if self.lag.get(key, 0) <= 0:
                self.reported_a[key] = self.drawn_a(key)
            for phase in PHASES:
                value = "unavailable" if key in self.charger_unavailable else str(
                    self.reported_a.get(key, 0.0) if phase in phases else 0.0
                )
                hass.states.async_set(
                    f"sensor.{self.entry_id(key)}_{phase.lower()}", value, {"unit_of_measurement": "A"},
                    force_update=True,
                )
        if self.battery_entity is not None and self.battery_w is not None:
            hass.states.async_set(
                self.battery_entity, str(round(self.battery_w)), {"unit_of_measurement": "W"}, force_update=True
            )

    # ---- the steps

    async def settle(self) -> None:
        await self.hass.async_block_till_done()

    async def tick(self) -> None:
        """One recompute on the latest readings and the apply pass it schedules (or the listeners' own)."""
        await self.settle()
        if not self.listeners:
            self.controller._recompute(schedule_apply=False)  # noqa: SLF001
            await self.controller._async_apply_active_control()  # noqa: SLF001
        await self.settle()

    async def step(self, seconds: float = 10.0, note: str | None = None) -> None:
        """`seconds` pass, the plant reports, the site decides and acts, the plant answers; then one trace row."""
        self.frozen.tick(timedelta(seconds=seconds))
        for key, steps in self.lag.items():
            self.lag[key] = steps - 1
        if self.clock is not None:
            self.clock.advance(seconds)
        self.show()
        await self.tick()
        self.show()
        await self.settle()
        await self.record(note)

    async def run(self, steps: int, seconds: float = 10.0, note: str | None = None) -> None:
        for index in range(steps):
            await self.step(seconds, note if index == 0 else None)

    async def start(self, key: str, amps: int = 16) -> None:
        """A plan's window starts the charger, which answers at once; whether it started is in the next row's calls."""
        started = await self.cc(key).async_start(amps, cause="plan_window")
        self.calls.append(["start", self.entry_id(key), amps, started])
        await self.settle()

    async def record(self, note: str | None = None) -> None:
        row = await site_state(self)
        if note is not None:
            row = {"note": note, **row}
        self.trace.append(row)

    def check(self, scenario: str) -> None:
        """The trace against its fixture (written instead with `SPOTNAV_RECORD_GOLDEN=1`)."""
        path = FIXTURES / f"{scenario}.json"
        # One row a line: a change shows as the rows it changed.
        text = "[\n" + ",\n".join(json.dumps(row, sort_keys=True) for row in self.trace) + "\n]\n"
        if RECORD:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        expected = json.loads(path.read_text(encoding="utf-8"))
        actual = json.loads(text)
        for index, (want, got) in enumerate(zip(expected, actual, strict=False)):
            assert got == want, _first_difference(scenario, index, want, got)
        assert len(actual) == len(expected), f"{scenario}: {len(actual)} rows, the fixture has {len(expected)}"


def _first_difference(scenario: str, index: int, want: Any, got: Any, path: str = "") -> str:
    if isinstance(want, dict) and isinstance(got, dict):
        for key in sorted(set(want) | set(got)):
            if want.get(key) != got.get(key):
                return _first_difference(scenario, index, want.get(key), got.get(key), f"{path}.{key}")
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        for position, (a, b) in enumerate(zip(want, got, strict=True)):
            if a != b:
                return _first_difference(scenario, index, a, b, f"{path}[{position}]")
    return f"{scenario} row {index} {path}: fixture {json.dumps(want)[:400]} != now {json.dumps(got)[:400]}"


class SecondsClock:
    """The site's own seconds clock (`_yield_now`), moved with the frozen wall clock."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def build(
    hass: HomeAssistant,
    monkeypatch: Any,
    frozen: Any,
    name: str,
    chargers: list[Charger],
    *,
    fuse_a: float = 20.0,
    margin_a: float = 0.0,
    site_phases: tuple[str, ...] = PHASES,
    house_a: float | dict[str, float] = 2.0,
    battery_w: float | None = None,
    yield_stepping: bool = False,
    solar_priority: str | None = None,
    import_target_kw: float | None = None,
    listeners: bool = False,
    stored: dict[str, Any] | None = None,
    voltage: dict[str, float] | None = None,
    extra_data: dict[str, Any] | None = None,
) -> World:
    """The world above, set up through Home Assistant itself; one trace row for the state right after setup."""
    from custom_components.spotnav.execution.chargers.adapter import ChargerAdapter

    world = World(
        hass=hass,
        name=name,
        frozen=frozen,
        chargers={charger.key: charger for charger in chargers},
        site_phases=site_phases,
        house_a=dict.fromkeys(site_phases, house_a) if isinstance(house_a, float | int) else dict(house_a),
        battery_w=battery_w,
        listeners=listeners,
    )
    if voltage is not None:
        world.voltage.update(voltage)
    monkeypatch.setattr(ChargerAdapter, "vehicle_connected", lambda self: world.plugged)
    from custom_components.spotnav.site.overload_episodes import OverloadEpisodes

    observe = OverloadEpisodes.observe

    def counted(self: OverloadEpisodes, now: datetime, lowering: bool) -> bool:
        began = observe(self, now, lowering)
        world.episodes += int(began)
        return began

    monkeypatch.setattr(OverloadEpisodes, "observe", counted)
    _mock_ocpp(world)
    wiring: dict[str, Any] = {}
    for charger in chargers:
        entry_id = world.entry_id(charger.key)
        hass.states.async_set(f"switch.{entry_id}", "off")
        extra = {} if charger.priority is None else {CONF_CHARGER_PRIORITY: charger.priority}
        if charger.kind == "ocpp":
            world.slots[entry_id] = "1.16"
            entry = make_entry(
                hass,
                entry_id=entry_id,
                charge_control=f"switch.{entry_id}",
                current_limit=f"number.{entry_id}_connector_1_session_current_limit",
                webhook_id=f"webhook-{entry_id}",
                title=charger.key.upper(),
                current_control=CURRENT_CONTROL_CHANGE_CONFIGURATION,
                ocpp_target=(entry_id, 1),
                extra=extra or None,
            )
        else:
            entry = make_entry(
                hass,
                entry_id=entry_id,
                charge_control=f"switch.{entry_id}",
                current_limit=None,
                webhook_id=f"webhook-{entry_id}",
                title=charger.key.upper(),
                extra=extra or None,
            )
        world.entries[charger.key] = entry
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        row: dict[str, Any] = {"phases": charger.phases, "phase": charger.phase, "min_current_a": charger.min_current_a}
        if charger.measured:
            row[CONF_MEASURED_CURRENT_SOURCE] = separate_entities_source(
                f"sensor.{entry_id}_l1", f"sensor.{entry_id}_l2", f"sensor.{entry_id}_l3"
            )
        wiring[entry_id] = row
    site = f"{name}_site"
    derived = {
        phase: {
            "power": f"sensor.{site}_power_{phase.lower()}",
            "reactive_power": f"sensor.{site}_reactive_{phase.lower()}",
            "voltage": f"sensor.{site}_voltage_{phase.lower()}",
        }
        for phase in site_phases
    }
    if battery_w is not None:
        world.battery_entity = f"sensor.{name}_battery_power"
    _mock_switches(world)
    world.show()
    await hass.async_block_till_done()
    data = dict(extra_data or {})
    if import_target_kw is not None:
        data[CONF_IMPORT_TARGET_KW] = import_target_kw
    for key, value in (stored or {}).items():
        await Store(hass, 1, f"{DOMAIN}.{key}.{site}").async_save(value)
    world.site_entry = make_site_entry(
        hass,
        entry_id=site,
        main_fuse_a=fuse_a,
        safety_margin_a=margin_a,
        charger_entry_ids=[world.entry_id(charger.key) for charger in chargers],
        phase_wiring=wiring,
        measurement_mode=MEASUREMENT_MODE_DERIVED,
        derived_entities=derived,
        battery_aggregate_power_entity=world.battery_entity,
        active_control_enabled=True,
        yield_stepping_enabled=yield_stepping,
        solar_priority=solar_priority,
        extra_data=data or None,
    )
    assert await hass.config_entries.async_setup(world.site_entry.entry_id)
    await hass.async_block_till_done()
    wire(world)
    await world.record("set up")
    return world


def wire(world: World) -> None:
    """The site's own clock moved by hand, and (unless the world runs on the site's listeners) explicit passes on whole
    readings only."""
    controller = world.controller
    if not world.listeners:
        if controller._state_listener_cancel is not None:  # noqa: SLF001
            controller._state_listener_cancel()  # noqa: SLF001
            controller._state_listener_cancel = None  # noqa: SLF001
        for cancel in controller._controller_listener_cancels:  # noqa: SLF001
            cancel()
        controller._controller_listener_cancels.clear()  # noqa: SLF001
    # Taken over where the controller's own (frozen) clock stands, so what it noted at setup stays in its time.
    world.clock = SecondsClock(controller._yield_now())  # noqa: SLF001
    controller._yield_now = world.clock  # noqa: SLF001


def _mock_ocpp(world: World) -> None:
    """The OCPP integration's `get_configuration` and `configure`, one `AssignedCurrent` slot per charge point: what
    is configured is what is read back."""

    async def get_configuration(call: ServiceCall) -> dict[str, Any]:
        return {"value": world.slots.get(call.data["devid"], "1.16")}

    async def configure(call: ServiceCall) -> None:
        world.calls.append(["ocpp.configure", call.data["devid"], call.data["value"]])
        world.slots[call.data["devid"]] = call.data["value"]

    world.hass.services.async_register(
        "ocpp", "get_configuration", get_configuration, supports_response=SupportsResponse.ONLY
    )
    world.hass.services.async_register("ocpp", "configure", configure)
    assert rewrite_assigned_current  # the slot's format is the integration's own


def _mock_switches(world: World) -> None:
    """The charge controls answer at once: a turn-on or turn-off sets the switch."""

    def handler(state: str):
        async def answer(call: ServiceCall) -> None:
            entity_ids = call.data.get("entity_id")
            for entity_id in [entity_ids] if isinstance(entity_ids, str) else list(entity_ids or ()):
                world.calls.append([f"switch.turn_{state}", entity_id])
                world.hass.states.async_set(entity_id, state)

        return answer

    world.hass.services.async_register("switch", "turn_on", handler("on"))
    world.hass.services.async_register("switch", "turn_off", handler("off"))


#: The site's diagnostics blocks kept in a trace row: the controller's own that the row does not hold already, never
#: the price data or other parts'.
DIAGNOSTICS_KEYS = (
    "site_activity",
    "capability",
    "grid_power",
    "battery_probe",
    "yield_stepping",
    "solar_surplus",
    "hybrid",
    "start_credit",
    "grid_sign",
    "charger_phase",
    "balancing_resume",
    "measurement_lost",
    "report_cadence",
    "demand",
)


def readings_key(controller: Any) -> list[Any]:
    """`_readings_key` without what differs between runs (object ids)."""
    key = controller._readings_key()  # noqa: SLF001
    _config_id, states, requested, priority, confirmed = key
    return [
        [None if state is None else list(state[:3]) for state in states],
        list(requested),
        list(priority),
        plain(confirmed),
    ]


async def site_state(world: World) -> dict[str, Any]:
    """One trace row: what the site controller holds and shows now."""
    from custom_components.spotnav.api.house_now import async_house_now
    from custom_components.spotnav.diagnostics import entry_diagnostics

    controller = world.controller
    hass = world.hass
    log = controller.regulator_decision_log
    new_log, world._logged = log[world._logged :], len(log)  # noqa: SLF001
    calls, world._called = world.calls[world._called :], len(world.calls)  # noqa: SLF001
    chargers = list(controller.config.get("charger_entry_ids") or [])
    diagnostics = entry_diagnostics(hass, world.site_entry)
    try:
        house = await async_house_now(hass, world.site_entry)
    except Exception as error:  # noqa: BLE001 - a refusal is part of the trace
        house = {"refused": type(error).__name__}
    per_charger = {}
    for charger_entry_id in chargers:
        damper = controller._dampers.get(charger_entry_id)  # noqa: SLF001
        per_charger[charger_entry_id] = {
            "load_balancing_limit": controller.load_balancing_limit(charger_entry_id),
            "balancing_pause": controller.balancing_pause(charger_entry_id),
            "import_target_status": controller.import_target_status(charger_entry_id),
            "import_target_holds": controller.import_target_holds(charger_entry_id),
            "import_target_row": controller.import_target_charger_row(charger_entry_id),
            "active_control_writes": controller.active_control_writes(charger_entry_id),
            "charger_allowed_a": controller.charger_allowed_a(charger_entry_id),
            "reckoned_phases": controller.reckoned_phases(charger_entry_id),
            "followed_phase": controller.followed_phase(charger_entry_id),
            "min_current_a": controller.charger_min_current_a(charger_entry_id),
            "damper_written_a": None if damper is None else damper.last_written_a,
            "written_at": controller._written_at.get(charger_entry_id),  # noqa: SLF001
            "regulated_writes": controller._regulated_writes.get(charger_entry_id),  # noqa: SLF001
            "measured": controller.charger_measured_current(charger_entry_id),
        }
    internals = {
        name: getattr(controller, name)
        for name in (
            "_site_phases",
            "_dead_phases_since",
            "_dead_phases_held",
            "_other_phase_seen_live",
            "_phase_conflict_charger",
            "_start_reservations",
            "_solar_write_reservations",
            "_regulator_write_reservations",
            "_start_credits",
            "_credited_a",
            "_raise_credits",
            "_raise_credited_a",
            "_seen_charging",
            "_resume_ready_since",
            "_resume_times",
            "_resume_backoff_until",
            "_measurement_lost_since",
            "_measurement_lost_stepped",
            "_measurement_unhealthy_since",
            "_direction_at_charge_start",
            "_target_shares",
            "_target_lowered",
            "_target_raise_lock",
            "_target_paused_hour",
            "_target_pause_pending",
            "_target_last_cap",
            "_target_locked",
            "_target_inert",
            "_target_floor_limited",
            "_target_released",
            "_target_auto_released",
            "_target_acknowledged",
            "_target_later",
            "_target_risk",
            "_target_not_applied",
            "_target_logged_state",
            "_failed_switched_pauses",
            "_skipped_while_busy",
            "_battery_samples",
            "_recompute_battery",
            "_probe_checks_due",
            "_probe_timer_due",
        )
    }
    internals["direction_history"] = controller._direction_history  # noqa: SLF001
    return plain(
        {
            "at": controller.demand.now(),
            "calls": calls,
            "readings_key": readings_key(controller),
            "site_phases": controller.site_phases,
            "dead_phases": controller.dead_phases_snapshot(),
            "result": controller.result,
            "decisions": controller.regulator_decisions,
            "decision_log": new_log,
            "evaluation": controller.evaluation,
            "overload_episodes": {
                "last": controller.overload_episodes._last,  # noqa: SLF001
                "began": world.episodes,
            },
            "overload_now": controller._import_overload_now(),  # noqa: SLF001
            "import_target": controller.import_target_snapshot(),
            "import_target_row": controller.import_target_row(),
            "demand_ceiling": controller.demand_ceiling.as_dict(),
            "measurement_problem": controller.measurement_problem,
            "lasting_measurement_problem": controller.lasting_measurement_problem,
            "slow_meters": controller.slow_meters,
            "membership_conflicts": controller.membership_conflicts,
            "chargers": per_charger,
            "internals": internals,
            "house_now": house,
            "diagnostics": {key: diagnostics.get(key) for key in DIAGNOSTICS_KEYS},
        }
    )
