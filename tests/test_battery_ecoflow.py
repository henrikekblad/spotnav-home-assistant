"""EcoFlow PowerOcean through `ef_powerocean_tcpmodbus` (MaxGrmm `56331de`) or `ecoflow_energy` (shuette42 `771b646`):
read only, found by the key in the unique id.

MaxGrmm's registry (`<config entry id>_<key>`) is the fixture `ecoflow` in `tests/fixtures/battery/brands.json`;
shuette42's (`<device sn>_<key>`) is built here.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from custom_components.spotnav.battery import commands, gate
from custom_components.spotnav.battery.adapters import ECOFLOW, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for
from custom_components.spotnav.battery.commands import ECOFLOW_CONTROL
from custom_components.spotnav.battery.executor import Executor, RoleRead, StepResult
from custom_components.spotnav.battery.facts import EntityFact, Management, battery_facts

from tests.test_battery_facts import _facts
from tests.battery_control_fakes import T0, TICK, FakeBattery, events, inputs, written
from tests.test_site_detection import Registry

SN = "HJ31ZDH4ABC123"


def _fact(unique_id: str, state: str, unit: str | None = None, domain: str = "sensor", disabled: bool = False,
          platform: str = "ecoflow_energy") -> EntityFact:
    return EntityFact(
        entity_id=f"{domain}.{unique_id.lower()}", platform=platform, unique_id=unique_id, device_id="inverter",
        config_entry_id="entry", disabled=disabled, state=state, unit=unit,
    )


def _energy(extra: list[EntityFact] | None = None):
    entities = [
        _fact(f"{SN}_batt_w", "-800", "W"),
        _fact(f"{SN}_soc_pct", "58", "%"),
        _fact(f"{SN}_batt_charge_energy_kwh", "300.5", "kWh"),
        _fact(f"{SN}_batt_discharge_energy_kwh", "280", "kWh"),
        # Not the system's: a STREAM unit's own level and pack power, and a second inverter's.
        _fact(f"{SN}_unit_soc_pct", "11", "%"),
        _fact(f"{SN}_unit_batt_w", "5", "W"),
        _fact(f"{SN}_inverter_2_soc_pct", "22", "%"),
        _fact(f"{SN}_inverter_2_batt_w", "6", "W"),
        _fact(f"{SN}_max_charge_soc_pct", "90", "%"),
        _fact(f"{SN}_unit_batt_charge_energy_kwh", "1", "kWh"),
        *(extra or []),
    ]
    return entities, battery_facts(entities[0], entities, manufacturer="EcoFlow", power_kw=-0.8)


def test_both_integrations_are_the_ecoflow_adapter_and_only_modbus_has_a_control() -> None:
    assert adapter_for("ef_powerocean_tcpmodbus", "EcoFlow") is ECOFLOW
    assert adapter_for("ecoflow_energy", "EcoFlow") is ECOFLOW
    # The cloud integration is a different adapter-less one (its power rows only).
    assert adapter_for("ecoflow_cloud", "EcoFlow") is None
    control = commands.control_for("ecoflow")
    assert control is commands.ECOFLOW_CONTROL and control.adapter is ECOFLOW
    # The adapter itself reads only; the recipe writes `ef_powerocean_tcpmodbus`'s controls.
    assert ECOFLOW.hold is None and ECOFLOW.grid_charge is None
    assert control.hacs_repo == "MaxGrmm/EF-PowerOcean-TcpModbus"


def test_modbus_reads_level_size_counters_and_the_apps_reserve() -> None:
    facts = _facts("ecoflow")

    assert facts.brand == "ecoflow"
    assert facts.soc_pct == 62.0
    assert facts.capacity_kwh == pytest.approx(10.24)
    assert (facts.charged_total_kwh, facts.discharged_total_kwh) == (812.4, 760.1)
    assert facts.reserve_soc_pct == 10.0
    assert facts.sources["capacity"] == "sensor.ecoflow_powerocean_battery_capacity"
    # The BMS's momentary charge limit is no rating.
    assert facts.rated_charge_kw is None and facts.rated_discharge_kw is None
    assert facts.management.state == "free"


@pytest.mark.parametrize("state, managed", [("self_consumption", False), ("ai", True), ("standby", True)])
def test_modbus_is_free_only_in_self_consumption(state: str, managed: bool) -> None:
    facts = _facts("ecoflow", **{"sensor.ecoflow_powerocean_operating_mode": {"state": state}})

    assert (facts.management.state == "self_managed") is managed


def test_modbus_control_held_by_another_client_is_not_free() -> None:
    facts = _facts("ecoflow", **{"binary_sensor.ecoflow_powerocean_modbus_control": {"state": "on"}})

    assert facts.management.state == "self_managed"
    assert facts.management.reason == "Modbus control:on"


def test_a_zero_level_that_the_integration_marks_unavailable_is_no_reading() -> None:
    facts = _facts("ecoflow", **{"sensor.ecoflow_powerocean_battery_soc": {"state": "unavailable"}})

    assert facts.soc_pct is None


def test_ecoflow_energy_reads_the_systems_level_and_counters_not_a_units() -> None:
    _entities, facts = _energy()

    assert facts.brand == "ecoflow"
    assert facts.soc_pct == 58.0
    assert facts.sources["soc"] == f"sensor.{SN.lower()}_soc_pct"
    assert (facts.charged_total_kwh, facts.discharged_total_kwh) == (300.5, 280.0)
    # No size is an entity there (`batt_remaining_wh` is the energy left).
    entities, _ = _energy([_fact(f"{SN}_batt_remaining_wh", "5000", "Wh")])
    assert battery_facts(entities[0], entities, manufacturer="EcoFlow").capacity_kwh is None


def test_ecoflow_energy_without_a_work_mode_cannot_tell_who_runs_it() -> None:
    _entities, facts = _energy()

    assert facts.management.state == "unknown"


@pytest.mark.parametrize(
    "state, expected", [("self_use", "free"), ("self_powered", "free"), ("ai_schedule", "self_managed"),
                        ("intelligent_plus", "self_managed")],
)
def test_ecoflow_energy_work_mode(state: str, expected: str) -> None:
    entities, _ = _energy([_fact(f"{SN}_work_mode", state, domain="select")])

    facts = battery_facts(entities[0], entities, manufacturer="EcoFlow", power_kw=-0.8)

    assert facts.management.state == expected


def test_ecoflow_energy_modbus_control_switch_on_is_not_free() -> None:
    entities, _ = _energy([
        _fact(f"{SN}_work_mode", "self_use", domain="select"),
        _fact(f"{SN}_modbus_control", "on", domain="switch"),
    ])

    facts = battery_facts(entities[0], entities, manufacturer="EcoFlow", power_kw=-0.8)

    assert facts.management.state == "self_managed"


def _with_house(*, house: str = "1500", sun: str = "300") -> list[EntityFact]:
    from tests.test_battery_facts import BRANDS, _entities  # noqa: PLC0415

    entry = "01JEFPOWEROCEANENTRY0000"
    return [*_entities(BRANDS["ecoflow"]), *(
        EntityFact(entity_id=f"sensor.ecoflow_powerocean_{key}", platform="ef_powerocean_tcpmodbus",
                   unique_id=f"{entry}_{key}", device_id="inv", config_entry_id="entry", disabled=False,
                   device_class="power", state=state, unit="W")
        for key, state in (("house_power", house), ("solar_power", sun), ("solar_surplus", "-1200"))
    )]


def test_modbus_reads_the_plants_own_house_and_sun_in_watts() -> None:
    # `house_power` (40519) and `solar_power` (40523): W, positive for use and production; never `solar_surplus`.
    entities = _with_house()
    battery = next(entity for entity in entities if entity.entity_id == "sensor.ecoflow_powerocean_battery_power")
    facts = battery_facts(battery, entities, manufacturer="EcoFlow", power_kw=-0.8)
    assert (facts.plant_load_kw, facts.plant_pv_kw) == (1.5, 0.3)
    assert facts.sources["plant_load"] == "sensor.ecoflow_powerocean_house_power"
    assert facts.sources["plant_pv"] == "sensor.ecoflow_powerocean_solar_power"
    # The battery's power is not marked DC: no inverter loss is learnt from them.
    assert not facts.power_dc
    # Without them (an older registry, or disabled), nothing is read, as before.
    plain = _facts("ecoflow")
    assert plain.plant_load_kw is None and plain.plant_pv_kw is None
    assert "plant_load" not in plain.sources and "plant_pv" not in plain.sources


def test_an_unavailable_house_or_sun_is_no_reading() -> None:
    entities = _with_house(house="unavailable")
    battery = next(entity for entity in entities if entity.entity_id == "sensor.ecoflow_powerocean_battery_power")
    facts = battery_facts(battery, entities, manufacturer="EcoFlow", power_kw=-0.8)
    assert facts.plant_load_kw is None and "plant_load" not in facts.sources and facts.plant_pv_kw == 0.3


def test_ecoflow_energy_reads_no_plant_house() -> None:
    # Its home power is `home_power`-like, not `house_power`: no house is read, so the hardware test cannot take one.
    _entities_, facts = _energy([_fact(f"{SN}_home_w", "1500", "W")])
    assert facts.plant_load_kw is None and "plant_load" not in facts.sources


# ---- the power, charge-positive on both ------------------------------------------------------------------------


def test_the_battery_power_is_read_as_it_is_on_both_integrations() -> None:
    r = Registry()
    r.device("pm", model="PowerOcean", manufacturer="EcoFlow", entry="mg")
    r.add("ef_powerocean_tcpmodbus", "powerocean_battery_power", "01JMG_battery_power", device_class="power", unit="W", device="pm", entry="mg")
    r.add("ef_powerocean_tcpmodbus", "powerocean_battery_power_setpoint", "01JMG_battery_power_setpoint", device_class="power", unit="W", device="pm", entry="mg")
    [mg] = r.detect().batteries
    assert mg.entity_id == "sensor.powerocean_battery_power" and mg.inverted is False

    r = Registry()
    r.device("se", model="PowerOcean", manufacturer="EcoFlow", entry="se")
    for key in ("batt_w", "unit_batt_w", "inverter_2_batt_w", "home_from_batt_w"):
        r.add("ecoflow_energy", f"ocean_{key}", f"{SN}_{key}", device_class="power", unit="W", device="se", entry="se")
    [se] = r.detect().batteries
    assert se.entity_id == "sensor.ocean_batt_w" and se.inverted is False


def test_the_coexistence_row_names_the_apps_own_modes_and_no_aggregator() -> None:
    row = coexistence_for(platform="ecoflow_energy")

    assert row is not None and row.brand == "ecoflow" and row.aggregators == ()
    assert coexistence_for(platform="ef_powerocean_tcpmodbus") is row


# ---- the control (`commands.ECOFLOW_CONTROL`) ------------------------------------------------------------------------

#: What the integration shows with Modbus Control off: the mode and the two powers are unavailable.
STATES = {
    "modbus_control": "off", "battery_mode": "unavailable", "charge_power": "unavailable",
    "discharge_power": "unavailable",
}


@dataclass
class PowerOcean(FakeBattery):
    """A three-phase PowerOcean behind `ef_powerocean_tcpmodbus` as its source reads (`control.py`): the switch starts
    the heartbeat, the mode and its powers are available only while it holds control, the integration keeps each
    power and sends only the selected mode's, Modbus Control off resets its mode to Automatic and writes nothing, and
    the inverter obeys what it was last sent until `window_s` after the last heartbeat, then runs on the app's own
    settings (self-consumption: the battery covers the house)."""

    now: datetime = T0
    window_s: float = 60.0
    #: The inverter ignores the heartbeat's end (a firmware without the dead-man).
    no_deadman: bool = False
    presets: dict[str, float] = field(default_factory=lambda: {"charge_power": 2000.0, "discharge_power": 2000.0})
    mode: str = "automatic"
    #: What the inverter follows: the mode and its power (W), and the last heartbeat.
    command: tuple[str, float] = ("app", 0.0)
    beat_at: datetime | None = None
    #: The inverter reports mode 7 (`battery_heating` to the integration) while it follows a Modbus command, as
    #: firmware 5.2.38.81 did in a hardware test.
    mode7: bool = False
    #: The operating mode the sensor reads whatever the inverter follows (another client or the inverter itself).
    operating: str | None = None
    #: The integration's binary sensor `modbus_control` (what the adapter's mode rule reads when it is there): on while
    #: the heartbeat still holds control, so for this long (s) after the switch went off. `None`: the switch is read.
    sensor_window_s: float | None = None
    #: `ef_powerocean_tcpmodbus` 2.14.3 and later: mode 7 reads `unknown` (the name `battery_heating` removed).
    unnamed: bool = False
    #: The name the integration gives mode 7, over `unnamed`: `following_setpoint` from 2.14.3-beta.3.
    mode7_name: str | None = None
    #: The Control Status sensor's state and its `in_control` attribute. `None`: as the integration derives them,
    #: `in_control` "enabled and heartbeat written within the window" (Modbus Control on while Home Assistant runs),
    #: and the state `active` with it on, `handing_back` for `status_window_s` after the last heartbeat once it is
    #: off (the inverter may follow for longer: `window_s`), then `no_modbus_control`.
    status: str | None = None
    in_control: bool | None = None
    status_window_s: float = 60.0
    #: How long (s) the mode and its powers stay unavailable after the switch reads on, until the heartbeat holds
    #: control (a hardware test on firmware 5.2.38.81 found them unavailable a moment after the switch's echo).
    wake_s: float = 0.0
    switched_at: datetime | None = None
    #: `set_battery_command`'s timer (2.7.0 and later): when the running command goes back to Automatic unless the
    #: same command comes again (`control.py` `_expire_command`, checked at each poll: here each look), and the modes
    #: it sent back so (`command_expired` events). `renews`: sending the command again moves the time (an
    #: integration that does not is a timer SpotNav cannot rely on).
    expires_at: datetime | None = None
    expired: list[str] = field(default_factory=list)
    renews: bool = True

    def awake(self) -> bool:
        return self.states["modbus_control"] == "on" and (
            self.switched_at is None or (self.now - self.switched_at).total_seconds() >= self.wake_s
        )

    def control_status(self) -> str:
        if self.status is not None:
            return self.status
        if self.states["modbus_control"] == "on":
            return "active"
        if self.beat_at is not None and (self.now - self.beat_at).total_seconds() <= self.status_window_s:
            return "handing_back"
        return "no_modbus_control"

    def _shown(self) -> None:
        on = self.awake()
        self.states["battery_mode"] = self.mode if on else "unavailable"
        for name, value in self.presets.items():
            self.states[name] = f"{value:g}" if on else "unavailable"

    def _send(self) -> None:
        power = {"charge_battery": "charge_power", "discharge_battery": "discharge_power"}.get(self.mode)
        self.command = (self.mode, 0.0 if power is None else self.presets[power])

    def at(self, now: datetime) -> PowerOcean:
        """The clock moves: the heartbeat beats while the switch is on, and a timed command whose time ran out goes
        back to Automatic (Modbus Control stays on)."""
        self.now = now
        if self.states["modbus_control"] == "on":
            self.beat_at = now
        if self.expires_at is not None and now >= self.expires_at:
            self.expired.append(self.mode)
            self.mode, self.expires_at = "automatic", None
            self._send()
        self._shown()
        return self

    def reads(self) -> dict[str, RoleRead]:
        """As `FakeBattery`'s, the timed recipe's `battery_mode` read with its mode's power (`Role.compose`)."""
        out = super().reads()
        for role in self.control.roles:
            if role.compose is not None and role.name in out:
                parts = (self.states.get("charge_power"), self.states.get("discharge_power"))
                out[role.name] = replace(out[role.name], state=role.compose(self.states.get(role.name), parts))
        return out

    def command_call(self, mode: str, power: float | None, expire_in: float | None) -> None:
        """`set_battery_command` (`control.py` `async_set_command`): the mode's power, the mode, and the expiry; the
        same command again only moves the time (unless `renews` is off), Automatic never expires."""
        same = mode == self.mode and self.expires_at is not None
        if power is not None:
            self.presets[{"charge_battery": "charge_power", "discharge_battery": "discharge_power"}[mode]] = power
        self.mode = mode
        if not (same and not self.renews):
            self.expires_at = (
                None if expire_in is None or mode == "automatic" else self.now + timedelta(seconds=expire_in)
            )
        self._send()

    def following(self) -> str:
        if self.beat_at is None or (
            not self.no_deadman and (self.now - self.beat_at).total_seconds() > self.window_s
        ):
            return "app"
        return self.command[0]

    def apply(self, op: Any) -> bool:
        self.writes.append(op)
        if op.role in self.raises:
            return False
        if op.role == "modbus_control":
            on = op.value is True or str(op.value).lower() in ("on", "true")
            self.states["modbus_control"] = "on" if on else "off"
            # On: the integration re-sends its mode (Automatic after a reset). Off: its mode back to Automatic and
            # nothing written; the inverter keeps what it has until the window runs out.
            self.mode = "automatic" if not on else self.mode
            if not on:
                self.expires_at = None
            if on:
                self.beat_at = self.now
                self.switched_at = self.now if self.wake_s > 0 else None
                self._send()
        elif self.states["modbus_control"] != "on":
            return True  # unavailable: Home Assistant calls nothing
        elif not self.awake():
            return False  # still unavailable: the shell refuses the write (`service_failed`)
        elif op.role == "battery_mode" and op.method == "service" and str(op.value) != "automatic":
            # The timed recipe's command (`commands.ecoflow_role_call`): `<mode>[:<W>]` with `expire_in`.
            mode, _, power = str(op.value).partition(":")
            self.command_call(mode, float(power) if power else None, commands.ECOFLOW_EXPIRE_IN_S)
        elif op.role == "battery_mode":
            # The select (Automatic in the timed recipe too): a select change drops the expiry.
            self.mode, self.expires_at = str(op.value), None
            self._send()
        else:
            self.presets[op.role] = float(op.value)
            self._send()
        self._shown()
        return True

    def power_kw(self, action: str | None = None, rate_kw: float = 0.0) -> float:
        mode = self.following()
        if not self.obeys or mode in ("app", "automatic"):
            return self.idle_kw
        if mode == "hold_battery":
            return 0.0
        return (self.command[1] if mode == "charge_battery" else -self.command[1]) / 1000.0

    def management(self) -> Management:
        switch = self.states["modbus_control"]
        if self.sensor_window_s is not None and self.beat_at is not None and (
            (self.now - self.beat_at).total_seconds() <= self.sensor_window_s
        ):
            switch = "on"
        mode7 = self.mode7_name or ("unknown" if self.unnamed else "battery_heating")
        operating = self.operating or (
            mode7 if self.mode7 and self.following() not in ("app", "automatic") else "self_consumption"
        )
        settings = {"operating mode": operating, "Modbus control": switch}
        spec = ECOFLOW.control_held
        assert spec is not None
        status = self.control_status()
        held = self.states["modbus_control"] == "on" if self.in_control is None else self.in_control
        held = held and status not in spec.refused and status not in spec.releasing
        releasing = status in spec.releasing
        # As `facts._management` reads them: a state that is no reading is listed only when nothing is managed.
        unread = [label for label, state in settings.items() if state in ("unknown", "unavailable")]
        managed = [
            f"{label}:{state}" for label, state in settings.items()
            if state not in ("self_consumption", "off") and label not in unread
        ]
        if managed:
            return Management("self_managed", ", ".join(managed), settings, held, releasing)
        if unread:
            return Management(
                "unknown", ", ".join(f"{label}:unavailable" for label in unread), settings, held, releasing
            )
        return Management("free", "self_consumption", settings, held, releasing)


def _ocean(**kwargs: Any) -> tuple[Executor, PowerOcean]:
    return Executor(ECOFLOW_CONTROL), PowerOcean(ECOFLOW_CONTROL, dict(STATES), idle_kw=-2.0, **kwargs)


def _ocean_timed(**kwargs: Any) -> tuple[Executor, PowerOcean]:
    """The timed recipe (`commands.ECOFLOW_EXPIRE_CONTROL`) on the same inverter."""
    control = commands.ECOFLOW_EXPIRE_CONTROL
    return Executor(control), PowerOcean(control, dict(STATES), idle_kw=-2.0, **kwargs)


def _run(executor: Executor, ocean: PowerOcean, start: datetime, looks: int, action: str | None,
         rate_kw: float = 0.0, **overrides: Any) -> tuple[datetime, list[StepResult]]:
    now = start
    results: list[StepResult] = []
    for _ in range(looks):
        result = executor.step(inputs(ocean.at(now), now, action, rate_kw, power_kw=ocean.power_kw(), **overrides))
        results.append(result)
        for op in result.ops:
            ocean.apply(op)
        now += TICK
    return now, results


def test_each_action_writes_modbus_control_on_the_power_and_the_mode() -> None:
    control = commands.control_for("ecoflow")
    assert control is not None
    assert control.wanted("hold", 2.0) == {"modbus_control": True, "battery_mode": "hold_battery"}
    assert control.wanted("grid_charge", 2.35) == {
        "modbus_control": True, "charge_power": 2300.0, "battery_mode": "charge_battery"
    }
    assert control.wanted("discharge_house", 2.0) == {"modbus_control": True, "battery_mode": "automatic"}
    assert control.wanted("export_discharge", 1.0) == {
        "modbus_control": True, "discharge_power": 1000.0, "battery_mode": "discharge_battery"
    }
    # A power that rounds to 0 W would be "no limit" to the inverter: a hold instead.
    assert control.wanted("grid_charge", 0.05) == control.wanted("hold", 0.0)
    assert control.wanted("export_discharge", 0.0) == control.wanted("hold", 0.0)
    # Nothing is snapshot: the hand-back is the brand's normal (Automatic, then the switch off).
    assert control.wanted("self_consume", 0.0) == {}
    assert commands.NORMAL["ecoflow"] == {"modbus_control": False, "battery_mode": "automatic"}
    assert control.restore_order == ("battery_mode", "modbus_control")
    assert control.hold_idle() and not control.export_signed_by_charge() and control.local_readback


def test_the_expiring_command_call_follows_the_actions_schema() -> None:
    # `set_battery_command` (MaxGrmm `services.py`, 2.7.0 to 2.15.0-beta.3): the device always, a power only for a
    # mode with one and never 0, no charge limit, and no expiry on Automatic.
    call = commands.ecoflow_command_call
    assert call("charge_battery", device_id="dev", power_w=2999.6, expire_in_s=90) == (
        "ef_powerocean_tcpmodbus", "set_battery_command",
        {"device_id": "dev", "mode": "charge_battery", "power": 3000, "expire_in": 90},
    )
    assert call("discharge_battery", device_id="dev", power_w=1500.0)[2] == {
        "device_id": "dev", "mode": "discharge_battery", "power": 1500,
    }
    assert call("hold_battery", device_id="dev", expire_in_s=60)[2] == {
        "device_id": "dev", "mode": "hold_battery", "expire_in": 60,
    }
    assert call("automatic", device_id="dev", expire_in_s=90)[2] == {"device_id": "dev", "mode": "automatic"}
    for mode, kwargs in (
        ("charge_battery", {}), ("charge_battery", {"power_w": 0.0}), ("charge_battery", {"power_w": 0.4}),
        ("discharge_battery", {"power_w": float("nan")}), ("hold_battery", {"power_w": 100.0}),
        ("automatic", {"power_w": 100.0}), ("hold_battery", {"expire_in_s": 59}),
        ("hold_battery", {"expire_in_s": 86_401}), ("hold_battery", {"expire_in_s": True}),
        ("export_to_grid", {"power_w": 100.0}), ("bogus", {}),
    ):
        with pytest.raises(ValueError):
            call(mode, device_id="dev", **kwargs)
    with pytest.raises(ValueError):
        call("hold_battery", device_id="")


def test_the_dead_man_is_the_integrations_and_never_lifts_a_cap() -> None:
    expiry = ECOFLOW_CONTROL.expiry
    assert (expiry.kind, expiry.renewer, expiry.window_s, expiry.evidence) == (
        "device_deadman", "integration", 60.0, "measured"
    )
    # Measured on one firmware (hardware tests 2026-12-29), and still never a cap's lift on its own.
    assert expiry.measured_on == frozenset({"5.2.38.81 | ef_powerocean_tcpmodbus 2.14.4 r5"})
    assert expiry.silence == (("modbus_control", False),) and ECOFLOW_CONTROL.watchdog_roles == ()
    assert not gate.expiry_lifts(expiry, measured=True, slow=False, fixed_charge=False)
    assert not gate.expiry_testable(expiry, slow=False, fixed_charge=False)
    # Field-tested (owner, 2026-12-29): no tester sign-up or code, on ef_powerocean_tcpmodbus 2.14.4 or later only.
    assert ECOFLOW_CONTROL.field_tested and not commands.hardware_test_first("ecoflow")
    assert ECOFLOW_CONTROL.grid_charge_phases == 1 and ECOFLOW_CONTROL.import_limit is None
    # A silence is only for a dead-man an integration renews, and only of the control's own roles.
    with pytest.raises(ValueError):
        commands.Expiry("device_deadman", "spotnav", 60.0, ("x",), renew_s=20, silence=(("x", False),))
    with pytest.raises(ValueError):
        replace(ECOFLOW_CONTROL, expiry=replace(ECOFLOW_CONTROL.expiry, silence=(("nothing", False),)))


def test_every_role_is_found_by_maxgrmms_key_and_not_ecoflow_energys_select() -> None:
    keys = {
        "modbus_control": ("switch", "01JENTRY_modbus_control"),
        "battery_mode": ("select", "01JENTRY_battery_mode"),
        "charge_power": ("number", "01JENTRY_charge_battery_power"),
        "discharge_power": ("number", "01JENTRY_discharge_battery_power"),
    }
    for role in ECOFLOW_CONTROL.roles:
        domain, unique_id = keys[role.name]
        assert role.match.matches(domain, unique_id), role.name
    assert not ECOFLOW_CONTROL.role("battery_mode").match.matches("select", f"{SN}_local_battery_mode")
    assert not ECOFLOW_CONTROL.role("modbus_control").match.matches("binary_sensor", "01JENTRY_modbus_control")


def test_a_charge_turns_modbus_control_on_then_the_power_then_the_mode_each_read_back() -> None:
    executor, ocean = _ocean()
    now, results = _run(executor, ocean, T0, 8, "grid_charge", 2.0)
    assert written(results) == [("modbus_control", True), ("battery_mode", "charge_battery")], "2000 W was set"
    assert [len(result.ops) for result in results[:3]] == [1, 1, 0], "one write a look, each read back first"
    assert executor.state.phase == "active" and ocean.power_kw() == 2.0
    # A lower rate is the power alone, and the mode keeps running.
    now, results = _run(executor, ocean, now, 4, "grid_charge", 1.2)
    assert written(results) == [("charge_power", 1200.0)] and ocean.power_kw() == 1.2
    # A hold is the mode alone; the charge's power is left where it was (harmless outside its mode).
    now, results = _run(executor, ocean, now, 4, "hold")
    assert written(results) == [("battery_mode", "hold_battery")] and ocean.power_kw() == 0.0
    assert ocean.presets["charge_power"] == 1200.0


def test_the_hand_back_sends_automatic_first_then_turns_modbus_control_off() -> None:
    executor, ocean = _ocean()
    now, _results = _run(executor, ocean, T0, 8, "grid_charge", 3.0)
    now, results = _run(executor, ocean, now, 6, "self_consume")
    assert written(results) == [("battery_mode", "automatic"), ("modbus_control", False)]
    assert all(op.restore for result in results for op in result.ops)
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot
    # The inverter left the charge at the first write, while the heartbeat still held control.
    assert ocean.command[0] == "automatic" and ocean.power_kw() == -2.0
    assert ocean.states == STATES | {"charge_power": "unavailable"}


def test_it_starts_only_with_modbus_control_off_and_the_app_in_self_consumption() -> None:
    executor, ocean = _ocean()
    ocean.states["modbus_control"] = "on"
    ocean._shown()
    _now, results = _run(executor, ocean, T0, 2, "hold")
    assert written(results) == [] and executor.state.phase == "idle"
    assert events(results, "not_started")[0]["reason"] == "self_managed:Modbus control:on"


def test_mode_7_under_spotnavs_own_command_is_its_own_and_the_hold_runs_on() -> None:
    # Firmware 5.2.38.81: the hold took effect and the operating mode read `battery_heating` at that moment; it read
    # self-consumption again after the hand-back.
    executor, ocean = _ocean(mode7=True)
    now, results = _run(executor, ocean, T0, 8, "hold")
    assert written(results) == [("modbus_control", True), ("battery_mode", "hold_battery")]
    assert ocean.management().settings["operating mode"] == "battery_heating" and ocean.power_kw() == 0.0
    now, results = _run(executor, ocean, now, 20, "hold")
    assert written(results) == [] and executor.state.phase == "active"
    assert not any(
        str(event.get("reason", "")).startswith("management_changed") for result in results for event in result.events
    )
    now, results = _run(executor, ocean, now, 6, "self_consume")
    assert written(results) == [("battery_mode", "automatic"), ("modbus_control", False)]
    assert executor.state.phase == "idle"


def test_mode_7_with_modbus_control_off_still_stops_a_start() -> None:
    # With the switch off, mode 7 is another Modbus client's command or the inverter's own: never SpotNav's.
    executor, ocean = _ocean(operating="battery_heating")
    _now, results = _run(executor, ocean, T0, 2, "hold")
    assert written(results) == [] and executor.state.phase == "idle"
    assert events(results, "not_started")[0]["reason"] == "self_managed:operating mode:battery_heating"


# ---- mode 7 read `unknown` (2.14.3): SpotNav's own only while Control Status says in_control ------------------------

_EXCLUDED = ("not_accepted", "inverter_fault", "off_grid", "battery_disconnected", "inconsistent_readings")


def _status(state: str = "active", in_control: Any = True, *, unique_id: str = "01JEFPOWEROCEANENTRY0000_control_status",
            device: str = "inv", disabled: bool = False) -> EntityFact:
    return EntityFact(
        entity_id="sensor.ecoflow_powerocean_control_status", platform="ef_powerocean_tcpmodbus", unique_id=unique_id,
        device_id=device, config_entry_id="entry", disabled=disabled, state=state,
        attributes={} if in_control is None else {"in_control": in_control},
    )


def _with_status(status: EntityFact | None, **changes: dict[str, Any]):
    from tests.test_battery_facts import BRANDS, _entities  # noqa: PLC0415

    brand = BRANDS["ecoflow"]
    entities = _entities(brand, **changes) + ([] if status is None else [status])
    battery = next(entity for entity in entities if entity.entity_id == brand["battery"])
    return battery_facts(battery, entities, manufacturer="EcoFlow", power_kw=-1.0)


_UNKNOWN_UNDER_CONTROL = {
    "sensor.ecoflow_powerocean_operating_mode": {"state": "unknown"},
    "binary_sensor.ecoflow_powerocean_modbus_control": {"state": "on"},
}


def test_control_status_in_control_is_read_from_the_battery_entry() -> None:
    assert _with_status(_status()).management.control_held
    assert ECOFLOW.control_held is not None and set(ECOFLOW.control_held.refused) == set(_EXCLUDED)
    for state in _EXCLUDED:
        assert not _with_status(_status(state)).management.control_held, state
    for state in ("unavailable", "unknown"):
        assert not _with_status(_status(state)).management.control_held, state
    # Only the attribute exactly true; missing, false, a string: no word from the integration.
    for in_control in (False, None, "true", 1):
        assert not _with_status(_status(in_control=in_control)).management.control_held, in_control
    assert not _with_status(None).management.control_held
    assert not _with_status(_status(disabled=True)).management.control_held
    # Another integration's (or another entry's) entity is not the battery's.
    other = replace(_status(), platform="ecoflow_energy", device_id="other")
    assert not _with_status(other).management.control_held
    # The cloud integration has no Control Status: never held.
    _entities, facts = _energy([_fact(f"{SN}_work_mode", "unknown", domain="select")])
    assert not facts.management.control_held
    assert facts.as_dict()["management"]["control_held"] is False


def test_an_unknown_mode_under_control_is_no_problem_only_while_active() -> None:
    from custom_components.spotnav.battery.executor import management_problem  # noqa: PLC0415

    facts = _with_status(_status(), **_UNKNOWN_UNDER_CONTROL)
    assert facts.management.settings["operating mode"] == "unknown" and facts.management.control_held
    assert management_problem(facts, ECOFLOW_CONTROL, active=True) is None
    # Before a start it blocks exactly as before.
    assert management_problem(facts, ECOFLOW_CONTROL, active=False) == "self_managed:Modbus control:on"
    for state in _EXCLUDED:
        refused = _with_status(_status(state), **_UNKNOWN_UNDER_CONTROL)
        assert management_problem(refused, ECOFLOW_CONTROL, active=True) == "unknown", state
    for status in (_status(in_control=False), None):
        lost = _with_status(status, **_UNKNOWN_UNDER_CONTROL)
        assert management_problem(lost, ECOFLOW_CONTROL, active=True) == "unknown"
    # `unavailable` is never covered.
    unavailable = _with_status(_status(), **(
        _UNKNOWN_UNDER_CONTROL | {"sensor.ecoflow_powerocean_operating_mode": {"state": "unavailable"}}
    ))
    assert management_problem(unavailable, ECOFLOW_CONTROL, active=True) == "unknown"
    # A mode of the inverter's own is never SpotNav's, whatever Control Status says.
    ai = _with_status(_status(), **(_UNKNOWN_UNDER_CONTROL | {"sensor.ecoflow_powerocean_operating_mode": {"state": "ai"}}))
    assert management_problem(ai, ECOFLOW_CONTROL, active=True) == "self_managed:operating mode:ai"


def test_handing_back_is_read_apart_from_in_control() -> None:
    releasing = _with_status(_status("handing_back", in_control=False)).management
    assert releasing.control_releasing and not releasing.control_held
    # The integration derives in_control false while it hands back; even a true one is not "held" then.
    assert not _with_status(_status("handing_back")).management.control_held
    assert not _with_status(_status()).management.control_releasing
    assert not _with_status(None).management.control_releasing
    assert _with_status(_status("handing_back", in_control=False)).as_dict()["management"]["control_releasing"] is True


def test_spotnavs_own_silence_covers_an_unknown_mode_whatever_control_status_says() -> None:
    from custom_components.spotnav.battery.executor import management_problem  # noqa: PLC0415

    switch_off = _UNKNOWN_UNDER_CONTROL | {"binary_sensor.ecoflow_powerocean_modbus_control": {"state": "off"}}
    facts = _with_status(_status("handing_back", in_control=False), **switch_off)
    assert management_problem(facts, ECOFLOW_CONTROL, active=True, own_release=True) is None
    # Someone else turned the switch off: no reading, as before.
    assert management_problem(facts, ECOFLOW_CONTROL, active=True) == "unknown"
    # Never before a start, whatever SpotNav did.
    assert management_problem(facts, ECOFLOW_CONTROL, active=False, own_release=True) == (
        "unknown:operating mode:unavailable"
    )
    # The whole silence, past the integration's `handing_back` too: SpotNav writes nothing in it and its grace bounds it.
    for state in ("no_modbus_control", "automatic", *_EXCLUDED):
        other = _with_status(_status(state, in_control=False), **switch_off)
        assert management_problem(other, ECOFLOW_CONTROL, active=True, own_release=True) is None, state
        assert management_problem(other, ECOFLOW_CONTROL, active=True) == "unknown", state
        assert management_problem(other, ECOFLOW_CONTROL, active=False, own_release=True) is not None, state
    unavailable = _with_status(_status("handing_back", in_control=False), **(
        switch_off | {"sensor.ecoflow_powerocean_operating_mode": {"state": "unavailable"}}
    ))
    assert management_problem(unavailable, ECOFLOW_CONTROL, active=True, own_release=True) == "unknown"


def test_handing_back_after_someone_else_turned_modbus_control_off_is_handed_back_after_the_grace() -> None:
    from custom_components.spotnav.battery.executor import MANAGEMENT_GRACE_S  # noqa: PLC0415

    # The inverter keeps following the hold (a long window) while the integration hands back.
    executor, ocean = _ocean(mode7=True, unnamed=True, window_s=200.0)
    now, _results = _run(executor, ocean, T0, 8, "hold")
    assert executor.state.phase == "active" and ocean.control_status() == "active"
    off_at = now
    ocean.at(now).apply(_op("modbus_control", False))
    assert ocean.control_status() == "handing_back"
    now, results = _run(executor, ocean, now, 10, "hold")
    [hand_back] = events(results, "hand_back")
    assert hand_back["reason"] == "management_unknown"
    assert (datetime.fromisoformat(hand_back["at"]) - off_at).total_seconds() >= MANAGEMENT_GRACE_S
    # Nor is a start let through by it.
    reasons = [event["reason"] for event in events(results, "not_started")]
    assert reasons and all(reason == "unknown:operating mode:unavailable" for reason in reasons)


def test_no_other_recipe_reads_an_unknown_mode_as_its_own() -> None:
    from custom_components.spotnav.battery.adapters import ADAPTERS  # noqa: PLC0415

    assert [control.brand for control in (*commands.CONTROLS, *commands.EXPORT_CONTROLS)
            if control.unread_own] == ["ecoflow"]
    assert [adapter.brand for adapter in ADAPTERS if adapter.control_held is not None] == ["ecoflow"]
    assert ECOFLOW_CONTROL.unread_own == {"operating mode": frozenset({"unknown", "following_setpoint"})}
    # Never `unavailable` or empty, never a free state or one already its own, never without the integration's word,
    # never a label the adapter does not read.
    for states in ({"unavailable"}, {"Unavailable"}, {""}, {" unknown"}, set(), {"self_consumption"},
                   {"battery_heating"}):
        with pytest.raises(ValueError):
            replace(ECOFLOW_CONTROL, unread_own={"operating mode": frozenset(states)})
    with pytest.raises(ValueError):
        replace(ECOFLOW_CONTROL, adapter=replace(ECOFLOW, control_held=None))
    with pytest.raises(ValueError):
        replace(ECOFLOW_CONTROL, unread_own={"work mode": frozenset({"unknown"})})


def test_mode_7_read_unknown_under_control_status_is_its_own_and_the_hold_runs_on() -> None:
    executor, ocean = _ocean(mode7=True, unnamed=True)
    now, results = _run(executor, ocean, T0, 8, "hold")
    assert written(results) == [("modbus_control", True), ("battery_mode", "hold_battery")]
    assert ocean.management().settings["operating mode"] == "unknown" and ocean.power_kw() == 0.0
    now, results = _run(executor, ocean, now, 20, "hold")
    assert written(results) == [] and executor.state.phase == "active"
    assert not events(results, "hand_back")
    # Counted in memory and shown in the diagnostics, never stored: a look that changes nothing else writes nothing.
    looks = executor.state.unread_own_looks
    assert looks >= 20 and executor.as_dict()["state"]["unread_own_looks"] == looks
    assert executor.as_dict()["state"]["unread_own_at"] == executor.state.unread_own_at.isoformat()
    stored = executor.state.as_dict()
    assert "unread_own_looks" not in stored and "unread_own_at" not in stored
    now, results = _run(executor, ocean, now, 3, "hold")
    assert written(results) == [] and executor.state.unread_own_looks == looks + 3
    assert executor.state.as_dict() == stored
    now, results = _run(executor, ocean, now, 6, "self_consume")
    assert written(results) == [("battery_mode", "automatic"), ("modbus_control", False)]
    assert executor.state.phase == "idle"


def test_following_setpoint_under_control_status_is_its_own_and_the_hold_runs_on() -> None:
    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint")
    now, results = _run(executor, ocean, T0, 8, "hold")
    assert written(results) == [("modbus_control", True), ("battery_mode", "hold_battery")]
    assert ocean.management().settings["operating mode"] == "following_setpoint" and ocean.power_kw() == 0.0
    now, results = _run(executor, ocean, now, 20, "hold")
    assert written(results) == [] and executor.state.phase == "active"
    assert not events(results, "hand_back")
    assert executor.state.unread_own_looks >= 20
    now, results = _run(executor, ocean, now, 6, "self_consume")
    assert written(results) == [("battery_mode", "automatic"), ("modbus_control", False)]
    assert executor.state.phase == "idle"


@pytest.mark.parametrize(
    "overrides", [{"status": state} for state in _EXCLUDED] + [{"in_control": False}],
    ids=[*_EXCLUDED, "not_in_control"],
)
def test_following_setpoint_without_control_status_is_someone_elses_and_handed_back(
    overrides: dict[str, Any],
) -> None:
    # Another party drives the battery (another Modbus client, or the inverter charging to the app's reserve): no
    # grace, as any mode of someone else's.
    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", **overrides)
    now, results = _run(executor, ocean, T0, 3, "hold")
    _now, more = _run(executor, ocean, now, 3, "hold")
    [hand_back] = events([*results, *more], "hand_back")
    assert hand_back["reason"] == "management_changed:self_managed:operating mode:following_setpoint"
    assert executor.state.management_unknown_since is None and executor.state.unread_own_looks == 0


def test_following_setpoint_is_no_problem_only_while_active_and_held() -> None:
    from custom_components.spotnav.battery.executor import management_problem  # noqa: PLC0415

    following = _UNKNOWN_UNDER_CONTROL | {"sensor.ecoflow_powerocean_operating_mode": {"state": "following_setpoint"}}
    facts = _with_status(_status(), **following)
    assert facts.management.control_held
    assert management_problem(facts, ECOFLOW_CONTROL, active=True) is None
    assert management_problem(facts, ECOFLOW_CONTROL, active=False) == (
        "self_managed:operating mode:following_setpoint, Modbus control:on"
    )
    for status in (*(_status(state) for state in _EXCLUDED), _status(in_control=False), None):
        lost = _with_status(status, **following)
        assert management_problem(lost, ECOFLOW_CONTROL, active=True) == (
            "self_managed:operating mode:following_setpoint"
        )
    # Handing back covers it in SpotNav's own silence only.
    switch_off = following | {"binary_sensor.ecoflow_powerocean_modbus_control": {"state": "off"}}
    releasing = _with_status(_status("handing_back", in_control=False), **switch_off)
    assert management_problem(releasing, ECOFLOW_CONTROL, active=True, own_release=True) is None
    assert management_problem(releasing, ECOFLOW_CONTROL, active=True) == (
        "self_managed:operating mode:following_setpoint"
    )


def test_following_setpoint_never_lets_a_start_through_whatever_control_status_says() -> None:
    for switch in ("on", "off"):
        executor, ocean = _ocean(operating="following_setpoint", in_control=True)
        ocean.states["modbus_control"] = switch
        ocean._shown()
        _now, results = _run(executor, ocean, T0, 3, "hold")
        assert written(results) == [] and executor.state.phase == "idle", switch
        reason = events(results, "not_started")[0]["reason"]
        assert reason.startswith("self_managed:") and "operating mode:following_setpoint" in reason, reason


def test_the_2_14_2_name_counts_nothing_and_stores_nothing_new() -> None:
    executor, ocean = _ocean(mode7=True)
    _now, _results = _run(executor, ocean, T0, 28, "hold")
    assert executor.state.phase == "active" and executor.state.unread_own_looks == 0
    assert "unread_own_looks" not in executor.as_dict()["state"]


@pytest.mark.parametrize(
    "overrides", [{"status": state} for state in _EXCLUDED] + [{"in_control": False}],
    ids=[*_EXCLUDED, "not_in_control"],
)
def test_mode_7_read_unknown_without_control_status_is_handed_back_after_the_grace(overrides: dict[str, Any]) -> None:
    executor, ocean = _ocean(mode7=True, unnamed=True, **overrides)
    from custom_components.spotnav.battery.executor import MANAGEMENT_GRACE_S  # noqa: PLC0415

    now, results = _run(executor, ocean, T0, 3, "hold")
    assert executor.state.phase == "active", "the start itself never needed the mode read"
    first = executor.state.management_unknown_since
    assert first is not None and ocean.management().settings["operating mode"] == "unknown"
    _now, results = _run(executor, ocean, now, 12, "hold")
    [hand_back] = events(results, "hand_back")
    assert hand_back["reason"] == "management_unknown"
    # Only after the grace from the first look that read it.
    assert (datetime.fromisoformat(hand_back["at"]) - first).total_seconds() >= MANAGEMENT_GRACE_S
    assert executor.state.unread_own_looks == 0


def test_an_unavailable_mode_under_control_status_is_handed_back_after_the_grace() -> None:
    executor, ocean = _ocean()
    now, _results = _run(executor, ocean, T0, 8, "hold")
    ocean.operating = "unavailable"
    _now, results = _run(executor, ocean, now, 12, "hold")
    assert [event["reason"] for event in events(results, "hand_back")] == ["management_unknown"]


def test_an_unknown_mode_never_lets_a_start_through_whatever_control_status_says() -> None:
    for switch in ("on", "off"):
        executor, ocean = _ocean(operating="unknown", in_control=True)
        ocean.states["modbus_control"] = switch
        ocean._shown()
        _now, results = _run(executor, ocean, T0, 3, "hold")
        assert written(results) == [] and executor.state.phase == "idle", switch
        reason = events(results, "not_started")[0]["reason"]
        assert reason == ("self_managed:Modbus control:on" if switch == "on" else "unknown:operating mode:unavailable")


def test_turning_modbus_control_off_alone_leaves_the_command_until_the_inverters_window() -> None:
    # What Home Assistant stopping does, and what the hardware test's silence does: the heartbeat ends.
    executor, ocean = _ocean()
    now, _results = _run(executor, ocean, T0, 8, "grid_charge", 1.0)
    ocean.at(now).apply(_op("modbus_control", False))
    assert ocean.states["battery_mode"] == "unavailable" and ocean.power_kw() == 1.0
    assert ocean.at(now + timedelta(seconds=50)).power_kw() == 1.0
    assert ocean.at(now + timedelta(seconds=70)).power_kw() == -2.0


def _op(role: str, value: Any) -> Any:
    from custom_components.spotnav.battery.executor import Op  # noqa: PLC0415

    return Op(role, "switch", f"switch.ecoflow_{role}", value)


# ---- live writes only after the site's own hardware test --------------------------------------------------------------

def _report(**outcomes: str) -> dict[str, Any]:
    modes = {"hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"} | outcomes
    return {"modes": {mode: {"mode": mode, "outcome": outcome} for mode, outcome in modes.items()}}


def test_a_hardware_test_passes_only_with_the_hold_the_charge_and_the_hand_back_passed() -> None:
    assert gate.hardware_test_passed(_report())
    assert not gate.hardware_test_passed(None) and not gate.hardware_test_passed({})
    # A discharge that could not be judged (a battery near empty) is no failure; the hold, the charge (its sign) and
    # the hand-back must pass, and nothing may fail or stop.
    assert gate.hardware_test_passed(_report(discharge_house="not_judgeable:battery_empty"))
    assert not gate.hardware_test_passed(_report(charge="not_judgeable:soc_high"))
    assert not gate.hardware_test_passed(_report(discharge_house="ignored"))
    assert not gate.hardware_test_passed(_report(normal="aborted:test_stopped"))
    assert not gate.hardware_test_passed(_report(hold="aborted:fuse_headroom"))
    # The dead-man step passed or could not be judged; one the inverter ignored, or stopped, is no pass.
    assert gate.hardware_test_passed(_report(expiry="obeyed"))
    assert gate.hardware_test_passed(_report(expiry="not_judgeable:charge_in_silence"))
    assert not gate.hardware_test_passed(_report(expiry="ignored"))
    assert not gate.hardware_test_passed(_report(expiry="aborted:fuse_headroom"))
    assert not gate.hardware_test_passed(_report(**{"expiry:1": "skipped"}))
    # The charge skipped counts only for a recipe that has none (`supported` without it).
    assert not gate.hardware_test_passed(_report(charge="skipped"))
    assert gate.hardware_test_passed(_report(charge="skipped"), {"hold", "discharge_house"})


@pytest.mark.usefixtures("offline_relay")
async def test_control_waits_as_shadow_only_until_the_sites_hardware_test_passed(
    hass: Any, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    from tests import battery_patch  # noqa: PLC0415
    from custom_components.spotnav.battery.control import NEED_HARDWARE_TEST_FIRST, BatteryControl  # noqa: PLC0415
    from tests.test_battery_control import _on, _site  # noqa: PLC0415

    site, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    waiting = replace(commands.SIGENERGY_CONTROL, hardware_test_first=True, field_tested=False)
    battery_patch.patch(monkeypatch, "control_for", lambda brand, variant=None: waiting.with_hold(variant))
    control = BatteryControl(hass, controller, plan_source=lambda _now: ("hold", 0.0, None))
    await control.async_start()
    _on(hass, site, control)

    # Opted in, shadow only stored off, the routine passed: still only watching, and the checklist says why.
    assert control.options().shadow_only and control.state() == "shadow_only"
    status = control.status()
    assert status["options"]["battery_control_shadow_only"] is False, "the switch shows what the person chose"
    assert "tester_signup" in status["needs"] and status["tester"]["stage"] == "none"
    assert control.hardware_test_refusal() == "tester_signup"
    # Signed up as a tester: the test is what it waits for, never refused for it. Sigenergy's has no dead-man step.
    from tests.test_battery_control import _sign_up  # noqa: PLC0415

    await _sign_up(hass, control)
    assert NEED_HARDWARE_TEST_FIRST in control.status()["needs"]
    assert control.hardware_test_refusal() is None and not control.hardware_test_deadman()

    # The plant passed a hardware test with the brand once (and the routine passed on the key now), and the
    # developer's control code was entered: control runs.
    control.hardware_brands = ["sigenergy"]
    assert control.state() == "shadow_only" and "control_code" in control.status()["needs"]
    control.control_codes = {"sigenergy": {"brand": "sigenergy", "entered_at": "2026-11-25T12:00:00+01:00"}}
    assert not control.options().shadow_only and control.state() == "on"
    assert NEED_HARDWARE_TEST_FIRST not in control.status()["needs"]
    # A later test that failed on this key holds it back again.
    control.hardware_failed = [control.firmware_key()]
    assert control.state() == "shadow_only"
    # A field-tested recipe never waits.
    battery_patch.patch(
        monkeypatch, "control_for", lambda brand, variant=None: replace(waiting, field_tested=True).with_hold(variant)
    )
    assert control.state() == "on"
    await control.async_shutdown()


# ---- the hardware test times the inverter's own dead-man ---------------------------------------------------------------


def _test_run(ocean: PowerOcean, executor: Executor, *, looks: int = 150, house_kw: float = 2.0,
              headroom_a: float = 20.0, until_silenced: bool = False,
              before_look: Any = None, grid_read: bool = True,
              plant_house: bool = False) -> tuple[Any, list[StepResult], datetime]:
    """The hardware test's battery part (`Timing.quick`, `stop_on_fail`) with the dead-man step, as
    `BatteryControl.async_hardware_test_start` builds it, on the fake's own clock. `grid_read` false: a site that
    measures only the grid-side currents (no grid power, so no house from the grid); `plant_house`: the plant's own
    house load and solar power read (`house_kw` and no sun), as the shell passes them (`verify_driver`)."""
    from custom_components.spotnav.battery.control.verify_driver import _house_deficit_kw  # noqa: PLC0415
    from custom_components.spotnav.battery.monitor import Capability  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import (  # noqa: PLC0415
        TEST_CHARGE_SOC_MAX_PCT, Sample, Timing, Verification,
    )

    assert gate.deadman_testable(ECOFLOW_CONTROL.expiry, slow=False, fixed_charge=False)
    verification = Verification(
        executor, T0, firmware="V5.1.37.13", modes=(*gate.BATTERY_MODES, gate.MODE_EXPIRY), timing=Timing.quick(),
        stop_on_fail=True, charge_soc_max_pct=TEST_CHARGE_SOC_MAX_PCT, expiry=ECOFLOW_CONTROL.expiry,
        expiry_first=True,
    )
    capability = Capability(rated_charge_kw=10.0, rated_discharge_kw=10.0)
    now = T0
    results: list[StepResult] = []
    for _ in range(looks):
        if before_look is not None:
            before_look(verification, ocean)
        power = ocean.at(now).power_kw()
        grid = house_kw + power if grid_read else None
        house_net = house_kw if plant_house else None
        from_grid = house_kw if grid_read else None
        sample = Sample(
            power, 5.0, ocean.soc_pct, _house_deficit_kw(from_grid, house_net), grid_kw=grid, headroom_a=headroom_a,
            house_net_kw=house_net,
        )
        action, rate = verification.command(now, sample, 10.0)
        result = executor.step(inputs(
            ocean, now, action, rate, power_kw=power, house_deficit_kw=from_grid, headroom_a=headroom_a,
            grid_import_kw=None if grid is None else max(grid, 0.0), expiry_probe=verification.expiry_probe(),
        ))
        results.append(result)
        for op in result.ops:
            ocean.apply(op)
        verification.after(now, result, sample, capability)
        now += TICK
        if verification.done and executor.state.phase in ("idle", "blocked") and not result.ops:
            break
        if until_silenced and events([result], "silenced"):
            break
    return verification, results, now


def _hand_back(executor: Executor, ocean: PowerOcean, now: datetime, **overrides: Any) -> list[StepResult]:
    """Looks with nothing asked of the plant but the hand-back (`stopping` or the fuse), the silence no longer
    probed: what the executor writes by itself."""
    results = []
    for _ in range(30):
        result = executor.step(inputs(ocean.at(now), now, None, power_kw=ocean.power_kw(), **overrides))
        results.append(result)
        for op in result.ops:
            ocean.apply(op)
        now += TICK
    return results


@pytest.mark.parametrize("end", ["stop", "fuse", "restart"])
def test_every_end_of_the_silence_takes_the_plant_back_before_the_hand_back(end: str) -> None:
    # A firmware without the dead-man: the inverter keeps Hold Battery after Modbus Control off. Stopped, handed back
    # for the fuse, or restarted in the silence, the plant is taken back (the switch on, Automatic sent with the
    # heartbeat running) and only then handed back: Hold never stands.
    executor, ocean = _ocean(no_deadman=True)
    _verification, results, now = _test_run(ocean, executor, until_silenced=True)
    assert events(results, "silenced") and ocean.states["modbus_control"] == "off"
    assert ocean.command[0] == "hold_battery" and executor.state.retake
    if end == "restart":
        from custom_components.spotnav.battery.executor import ExecState, Ledger, Monitor  # noqa: PLC0415

        # As the shell loads a stored executor (`BatteryControl.async_start`).
        stored = executor.as_dict()
        executor = Executor(
            ECOFLOW_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
            state=ExecState.from_dict(stored["state"]),
        )
        assert executor.state.retake
    overrides = {"headroom_a": 0.5} if end == "fuse" else {"stopping": "stop"}
    after = _hand_back(executor, ocean, now, **overrides)
    assert events(after, "retaken")
    writes = written(after)
    # The switch on before anything else; the mode, unavailable in the silence, never counted as handed back.
    assert writes[0] == ("modbus_control", True) and writes[-1] == ("modbus_control", False)
    assert ocean.command[0] == "automatic" and ocean.states["modbus_control"] == "off"
    assert executor.state.phase in ("idle", "blocked") and not executor.state.retake


def test_a_hand_back_with_no_silence_standing_is_the_plain_one() -> None:
    executor, ocean = _ocean()
    now, _results = _run(executor, ocean, T0, 8, "hold")
    assert executor.state.phase == "active" and not executor.state.retake
    after = _hand_back(executor, ocean, now, stopping="stop")
    assert not events(after, "retaken")
    assert [role for role, _value in written(after)] == ["battery_mode", "modbus_control"]


def test_the_dead_man_step_turns_modbus_control_off_alone_and_times_the_inverters_fallback() -> None:
    executor, ocean = _ocean()
    verification, results, end = _test_run(ocean, executor)

    report = verification.report()
    outcomes = {mode: row["outcome"] for mode, row in report["modes"].items()}
    assert outcomes == {
        "hold": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "expiry": "obeyed", "normal": "restored"
    }
    row = report["modes"]["expiry"]
    # The fake inverter obeys 60 s after its last heartbeat, seen at the next look.
    assert row["scope"] == "hold" and row["window_s"] == 60.0 and 60.0 <= row["fallback_s"] <= 70.0
    # The silence is the switch off alone, in the hold; then the plant is taken back (the switch on, the inverter's
    # own self-consumption) and handed back as ever.
    silenced = events(results, "silenced")
    assert len(silenced) == 1 and silenced[0]["reason"] == "modbus_control"
    # The dead-man step's writes: the hold (the switch on, Hold Battery), the silence (the switch off alone: the mode
    # is never written while it is unavailable), the plant taken back (the switch on: the integration sends
    # Automatic) and the hand-back (the switch off).
    # It comes right after the hold, before the charge.
    assert list(outcomes) == ["hold", "expiry", "charge", "discharge_house", "normal"]
    first, last = (
        int((datetime.fromisoformat(report["modes"][mode]["commanded_at"]) - T0) / TICK) for mode in ("expiry", "charge")
    )
    assert written(results[first:last]) == [
        ("modbus_control", True), ("battery_mode", "hold_battery"), ("modbus_control", False),
        ("modbus_control", True), ("modbus_control", False),
    ]
    assert any(reading.get("retake") == "done" for reading in row["readings"])
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot
    assert ocean.states["modbus_control"] == "off" and ocean.command[0] == "automatic"
    assert end - T0 <= timedelta(minutes=15)


def test_a_site_with_only_grid_currents_is_judged_on_the_plants_own_house_and_sun() -> None:
    """A site that measures only the grid-side currents (no grid power): the plant's own house load and solar power
    stand in for the grid's, so the dead-man step and the discharge for the house are judged as on a site with a grid
    power meter, with the same outcomes and the same writes."""
    executor, ocean = _ocean()
    verification, results, _end = _test_run(ocean, executor, grid_read=False, plant_house=True)
    report = verification.report()
    outcomes = {mode: row["outcome"] for mode, row in report["modes"].items()}
    assert outcomes == {
        "hold": "obeyed", "expiry": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
    }
    row = report["modes"]["expiry"]
    assert row["scope"] == "hold" and 60.0 <= row["fallback_s"] <= 70.0
    # The house the step held steady is the plant's own (the grid not read).
    readings = [reading for reading in row["readings"] if "house_kw" in reading]
    assert readings and all(reading["house_kw"] == 2.0 and reading["grid_kw"] is None for reading in readings)
    reference_executor, reference_ocean = _ocean()
    _reference, reference_results, _end = _test_run(reference_ocean, reference_executor)
    assert written(results) == written(reference_results)


def test_without_the_grid_or_the_plants_house_nothing_is_judged_as_before() -> None:
    # Up to now on such a site: the dead-man step cannot tell the house (`readings_stale`), the discharge for the
    # house its deficit (`house_deficit_unknown`); neither a pass nor a failure, and the plant handed back.
    executor, ocean = _ocean()
    verification, _results, _end = _test_run(ocean, executor, grid_read=False)
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["expiry"] == "not_judgeable:readings_stale"
    assert outcomes["discharge_house"] == "not_judgeable:house_deficit_unknown"
    assert outcomes["hold"] == "obeyed" and outcomes["normal"] == "restored"
    assert executor.state.phase == "idle" and ocean.states["modbus_control"] == "off"


def test_the_plants_house_never_overrides_a_grid_that_is_read() -> None:
    # The grid read: its import is the one judged, whatever the plant's own house says; without it, the plant's house
    # plus the battery's charge; without the battery's power, nothing.
    from custom_components.spotnav.battery.verify import Sample, _site_import_kw  # noqa: PLC0415

    assert _site_import_kw(Sample(0.0, 5.0, grid_kw=1.0, house_net_kw=5.0)) == 1.0
    assert _site_import_kw(Sample(0.5, 5.0, house_net_kw=2.0)) == 2.5
    assert _site_import_kw(Sample(None, None, house_net_kw=2.0)) is None
    assert _site_import_kw(Sample(0.5, 5.0)) is None
    # The same for the house's deficit, never below 0.
    from custom_components.spotnav.battery.control.verify_driver import _house_deficit_kw  # noqa: PLC0415

    assert _house_deficit_kw(1.0, 5.0) == 1.0 and _house_deficit_kw(0.0, 5.0) == 0.0
    assert _house_deficit_kw(None, 1.7) == 1.7 and _house_deficit_kw(None, -1.0) == 0.0
    assert _house_deficit_kw(None, None) is None


def test_a_sun_surplus_on_the_plants_own_readings_is_not_judged() -> None:
    # The sun above the house (a negative house less sun): nothing for the battery to cover, never a pass; the same
    # outcomes as on a site whose grid power is read.
    found = []
    for kwargs in ({"grid_read": False, "plant_house": True}, {}):
        executor, ocean = _ocean()
        verification, _results, _end = _test_run(ocean, executor, house_kw=-1.0, **kwargs)
        found.append({mode: row["outcome"] for mode, row in verification.report()["modes"].items()})
    assert found[0] == found[1]
    assert found[0]["expiry"] == "not_judgeable:battery_not_discharging"
    assert found[0]["discharge_house"] == "not_judgeable:too_small_to_judge"


def _night_house_net_kw(hass: Any, freezer: Any, at: str) -> float | None:
    """On 2.14.2 (writes only on change) at the home at `at`: the solar power at exactly 0 W and not written for two
    hours, the house load moving, the inverter's voltages beating; the plant's house less sun as the shell reads it for
    the hardware test (`VerifyDriver._plant_house_net_kw`)."""
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from custom_components.spotnav.battery.control.verify_driver import VerifyDriver  # noqa: PLC0415
    from tests.test_steady_reading import _home, _house_and_sun, _plant, _poll, _set  # noqa: PLC0415

    _home(hass)
    freezer.move_to(at)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    _set(hass, plant["solar_power"], "0", "W")
    for index in range(2 * 60):
        _set(hass, plant["house_power"], str(2000 + index % 2), "W")
        _poll(hass, freezer, ids, 60.0)
    _set(hass, plant["house_power"], "2000", "W")
    facts = replace(_facts("ecoflow"), plant_load_kw=2.0, plant_pv_kw=0.0,
                    sources={"plant_load": plant["house_power"], "plant_pv": plant["solar_power"]})
    return VerifyDriver._plant_house_net_kw(  # type: ignore[arg-type]
        SimpleNamespace(hass=hass), facts, dt_util.utcnow()
    )


async def test_after_dark_on_2_14_2_the_hardware_test_is_judged_on_a_steady_zero_sun(hass: Any, freezer: Any) -> None:
    """A site with only grid currents, the integration at 2.14.2, after dark: the solar power has sat at 0 W for two
    hours, past the steady reading's cap, and still counts (`site/steady_reading.py`'s night rule), so the dead-man step
    and the discharge for the house are judged."""
    house = _night_house_net_kw(hass, freezer, "2026-12-25T22:00:00+00:00")
    assert house == 2.0
    executor, ocean = _ocean()
    verification, _results, _end = _test_run(ocean, executor, grid_read=False, plant_house=True, house_kw=house)
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["expiry"] == "obeyed" and outcomes["discharge_house"] == "obeyed"


async def test_in_daylight_a_steady_zero_sun_past_the_cap_is_still_stale(hass: Any, freezer: Any) -> None:
    # The same two hours at 0 W with the sun up (a broken string, a stuck register): stale, nothing judged.
    assert _night_house_net_kw(hass, freezer, "2026-12-25T11:00:00+00:00") is None


def _not_started(results: list[StepResult]) -> list[tuple[datetime, str]]:
    return [
        (datetime.fromisoformat(event["at"]), event["reason"])
        for result in results for event in result.events if event["kind"] == "not_started"
    ]


def test_the_dead_man_step_waits_while_modbus_control_still_reads_spotnavs_own_heartbeat() -> None:
    # Firmware 5.2.38.81: the binary sensor stays on until the inverter's 60 s heartbeat window runs out after the
    # hold's hand-back turned the switch off. That is SpotNav's own state lingering: the next step waits it out.
    executor, ocean = _ocean(sensor_window_s=60.0)
    verification, results, end = _test_run(ocean, executor, looks=200)

    refused = _not_started(results)
    assert refused and {reason for _at, reason in refused} == {"self_managed:Modbus control:on"}
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes == {
        "hold": "obeyed", "expiry": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
    }
    assert end - T0 <= timedelta(minutes=15)


def test_spotnavs_own_state_that_does_not_clear_within_the_bound_still_ends_the_step() -> None:
    from custom_components.spotnav.battery.verify import own_leftover_wait_s  # noqa: PLC0415

    assert own_leftover_wait_s(ECOFLOW_CONTROL) == 90.0
    executor, ocean = _ocean(sensor_window_s=400.0)
    verification, results, _end = _test_run(ocean, executor, looks=200)

    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["hold"] == "obeyed" and outcomes["expiry"] == "aborted:self_managed:Modbus control:on"
    assert outcomes["charge"] == "skipped" and outcomes["discharge_house"] == "skipped"
    refused = _not_started(results)
    waited = (refused[-1][0] - refused[0][0]).total_seconds()
    assert 80.0 <= waited <= 100.0


@pytest.mark.parametrize("name", ["battery_heating", "unknown", "following_setpoint"])
def test_the_hardware_test_passes_with_mode_7_by_any_name(name: str) -> None:
    # 2.14.3 betas 1-2 read mode 7 `unknown`, beta 3 on `following_setpoint`: under the integration's in_control
    # either is SpotNav's own as `battery_heating` was; in the dead-man step's silence (Modbus Control off, so not in
    # control) the integration reads `handing_back`, SpotNav's own silence.
    unnamed = name != "battery_heating"
    executor, ocean = _ocean(mode7=True, mode7_name=name, sensor_window_s=60.0)
    verification, results, _end = _test_run(ocean, executor)

    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes == {
        "hold": "obeyed", "expiry": "obeyed", "charge": "obeyed", "discharge_house": "obeyed", "normal": "restored"
    }
    assert "management_unknown" not in [event["reason"] for event in events(results, "hand_back")]
    assert (executor.state.unread_own_looks > 0) is unnamed


@pytest.mark.parametrize("window_s", [66.0, 70.0, 75.0])
def test_a_dead_man_window_past_the_grace_ends_the_same_by_either_name(window_s: float) -> None:
    # In the silence Modbus Control is off (not in control) and the integration reads `handing_back` for its 60 s
    # while the inverter may follow the hold longer: SpotNav's own silence, so 2.14.3's `unknown` is its own then.
    reports = []
    for unnamed in (False, True):
        executor, ocean = _ocean(mode7=True, unnamed=unnamed, window_s=window_s)
        verification, results, _end = _test_run(ocean, executor, looks=250)
        assert "management_unknown" not in [event["reason"] for event in events(results, "hand_back")]
        reports.append(verification.report())
    named, unnamed_report = ({mode: row["outcome"] for mode, row in report["modes"].items()} for report in reports)
    assert unnamed_report == named and unnamed_report["normal"] == "restored"
    assert unnamed_report["expiry"] in ("obeyed", "not_judgeable:late_look")
    assert gate.hardware_test_passed(reports[1])


@pytest.mark.parametrize("window_s", [50.0, 60.0, 66.0])
def test_following_setpoint_in_the_dead_man_steps_handing_back_is_its_own(window_s: float) -> None:
    # The inverter lets go within the integration's `handing_back`: SpotNav's own silence covers the name as `unknown`.
    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", window_s=window_s)
    verification, results, _end = _test_run(ocean, executor, looks=250)
    reasons = [event["reason"] for event in events(results, "hand_back")]
    assert not any(reason.startswith("management_") for reason in reasons), reasons
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["expiry"] in ("obeyed", "not_judgeable:late_look") and outcomes["normal"] == "restored"
    assert gate.hardware_test_passed(verification.report())


def _after_silence(results: list[StepResult]) -> list[tuple[str, Any]]:
    """What was written from the silence on."""
    first = next(index for index, result in enumerate(results) if events([result], "silenced"))
    return written(results[first:])


@pytest.mark.parametrize("window_s", [70.0, 75.0])
def test_a_dead_man_window_past_handing_back_ends_the_same_by_the_missing_names(window_s: float) -> None:
    # The inverter follows past the integration's `handing_back` (no_modbus_control): still SpotNav's own silence, so
    # mode 7 read by its old name or as a missing reading (`unknown`) is its own for the whole of it.
    outcomes = []
    for name in ("battery_heating", "unknown"):
        executor, ocean = _ocean(mode7=True, mode7_name=name, window_s=window_s)
        verification, results, _end = _test_run(ocean, executor, looks=250)
        reasons = [event["reason"] for event in events(results, "hand_back")]
        assert not any(reason.startswith("management_") for reason in reasons), (name, reasons)
        report = verification.report()
        assert gate.hardware_test_passed(report), name
        outcomes.append({mode: row["outcome"] for mode, row in report["modes"].items()})
    assert outcomes[0] == outcomes[1] and outcomes[0]["normal"] == "restored"


@pytest.mark.parametrize("window_s", [70.0, 75.0])
def test_following_setpoint_past_handing_back_is_someone_elses_even_in_the_silence(window_s: float) -> None:
    # A named state is evidence someone drives the battery: past the integration's `handing_back` the silence no longer
    # covers it, so an inverter that follows SpotNav's hold that long reads as someone else's (the trade-off taken):
    # handed back at once, never a pass, and Modbus Control is not turned on again to take the battery back.
    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", window_s=window_s)
    verification, results, _end = _test_run(ocean, executor, looks=250)
    reason = "management_changed:self_managed:operating mode:following_setpoint"
    assert reason in [event["reason"] for event in events(results, "hand_back")]
    report = verification.report()
    assert report["modes"]["expiry"]["outcome"] == f"aborted:{reason}"
    assert not gate.hardware_test_passed(report)
    assert _after_silence(results) == [("modbus_control", False)]
    assert not events(results, "retaken") and ocean.states["modbus_control"] == "off"


def test_an_app_charge_in_the_silence_after_handing_back_is_handed_back_at_once() -> None:
    # The inverter fell back within its window; the integration's `handing_back` is over while the step still watches.
    # The person then forces a charge from the (unlocked) app: the inverter follows a setpoint again, which is theirs.
    # SpotNav hands back at once and never turns Modbus Control on again (that would take the battery from them).
    forced: list[datetime] = []

    def app_charge(verification: Any, ocean: PowerOcean) -> None:
        if executor.silenced and ocean.control_status() == "no_modbus_control" and ocean.operating is None:
            ocean.operating = "following_setpoint"
            forced.append(ocean.now)

    for name in ("following_setpoint", "unknown"):
        forced.clear()
        executor, ocean = _ocean(mode7=True, mode7_name=name, window_s=50.0)
        verification, results, _end = _test_run(ocean, executor, looks=250, before_look=app_charge)
        assert forced, name
        reason = "management_changed:self_managed:operating mode:following_setpoint"
        assert reason in [event["reason"] for event in events(results, "hand_back")], name
        assert verification.report()["modes"]["expiry"]["outcome"] == f"aborted:{reason}"
        assert _after_silence(results) == [("modbus_control", False)], name
        assert not events(results, "retaken") and executor.state.phase in ("idle", "blocked")


def test_the_silence_covers_following_setpoint_only_while_handing_back() -> None:
    from custom_components.spotnav.battery.executor import management_problem  # noqa: PLC0415

    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", window_s=75.0)
    _verification, _results, now = _test_run(ocean, executor, until_silenced=True)
    assert executor.silenced
    # Within the integration's `handing_back`: the silence covers the named mode.
    ocean.at(now + timedelta(seconds=30))
    assert ocean.control_status() == "handing_back"
    assert ocean.management().settings["operating mode"] == "following_setpoint"
    facts = inputs(ocean, ocean.now, "hold", 0.0).facts
    assert management_problem(facts, ECOFLOW_CONTROL, active=True, own_release=True) is None
    assert management_problem(facts, ECOFLOW_CONTROL, active=True) == "self_managed:operating mode:following_setpoint"
    # Past it: the named mode is someone else's, silence or not; a missing reading (`unknown`) is still covered.
    ocean.at(now + timedelta(seconds=65))
    assert ocean.control_status() == "no_modbus_control"
    facts = inputs(ocean, ocean.now, "hold", 0.0).facts
    assert management_problem(facts, ECOFLOW_CONTROL, active=True, own_release=True) == (
        "self_managed:operating mode:following_setpoint"
    )
    unnamed = replace(facts, management=replace(
        facts.management, settings=facts.management.settings | {"operating mode": "unknown"}
    ))
    assert management_problem(unnamed, ECOFLOW_CONTROL, active=True, own_release=True) is None

    # The silence over (the plant taken back, the test's next step running): without the integration's word the named
    # mode is someone else's at once, nothing of the silence left.
    seen: list[str] = []

    def lose_the_word(verification: Any, ocean: PowerOcean) -> None:
        current = verification.current
        if (current is not None and current.mode == "charge" and executor.state.phase == "active"
                and not executor.silenced and not executor.state.retake):
            seen.append(ocean.management().settings["operating mode"])
            ocean.in_control = False

    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", window_s=60.0)
    verification, results, _now = _test_run(ocean, executor, looks=250, before_look=lose_the_word)
    assert seen and "following_setpoint" in seen
    reason = "management_changed:self_managed:operating mode:following_setpoint"
    assert reason in [event["reason"] for event in events(results, "hand_back")]
    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["expiry"] in ("obeyed", "not_judgeable:late_look") and outcomes["charge"] == f"aborted:{reason}"


def test_following_setpoint_after_someone_else_turned_modbus_control_off_is_handed_back_at_once() -> None:
    # Not SpotNav's silence: `handing_back` and the inverter still following the hold cover nothing.
    executor, ocean = _ocean(mode7=True, mode7_name="following_setpoint", window_s=200.0)
    now, _results = _run(executor, ocean, T0, 8, "hold")
    assert executor.state.phase == "active"
    ocean.at(now).apply(_op("modbus_control", False))
    assert ocean.control_status() == "handing_back"
    _now, results = _run(executor, ocean, now, 3, "hold")
    [hand_back] = events(results, "hand_back")
    assert hand_back["reason"] == "management_changed:self_managed:operating mode:following_setpoint"


def test_a_mode_rule_reading_someone_elses_state_after_the_hand_back_ends_the_step_at_once() -> None:
    def foreign(verification: Any, ocean: PowerOcean) -> None:
        current = verification.current
        if current is not None and current.mode == gate.MODE_EXPIRY:
            ocean.operating = "ai"

    executor, ocean = _ocean(sensor_window_s=60.0)
    verification, results, _end = _test_run(ocean, executor, before_look=foreign)

    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    # The plant's whole list: SpotNav's own state lingering beside someone else's is no reason to wait.
    reason = "self_managed:operating mode:ai, Modbus control:on"
    assert outcomes["hold"] == "obeyed" and outcomes["expiry"] == f"aborted:{reason}"
    assert [why for _at, why in _not_started(results)] == [reason]


def test_only_spotnavs_own_states_are_its_leftover() -> None:
    from custom_components.spotnav.battery.verify import own_leftover  # noqa: PLC0415

    assert own_leftover(ECOFLOW_CONTROL, "self_managed:Modbus control:on")
    assert own_leftover(ECOFLOW_CONTROL, "self_managed:operating mode:battery_heating, Modbus control:on")
    assert not own_leftover(ECOFLOW_CONTROL, "self_managed:operating mode:ai")
    assert not own_leftover(ECOFLOW_CONTROL, "self_managed:operating mode:ai, Modbus control:on")
    assert not own_leftover(ECOFLOW_CONTROL, "externally_controlled:Modbus control:on")
    # The integration's word carries `following_setpoint` too, never without it.
    following = _UNKNOWN_UNDER_CONTROL | {"sensor.ecoflow_powerocean_operating_mode": {"state": "following_setpoint"}}
    reason = "self_managed:operating mode:following_setpoint, Modbus control:on"
    assert own_leftover(ECOFLOW_CONTROL, reason, _with_status(_status(), **following).management)
    assert not own_leftover(ECOFLOW_CONTROL, reason, _with_status(_status(in_control=False), **following).management)
    assert not own_leftover(ECOFLOW_CONTROL, reason)
    # Mode 7 read `unknown` (2.14.3): own only with the same look's management, while Control Status says in control.
    unread = "unknown:operating mode:unavailable"

    def management(mode: str, held: bool, switch: str = "off") -> Management:
        return Management("unknown", "operating mode:unavailable", {"operating mode": mode, "Modbus control": switch}, held)

    assert own_leftover(ECOFLOW_CONTROL, unread, management("unknown", True))
    # After the run's own hand-back the integration may still be handing back: that is SpotNav's own release.
    releasing = replace(management("unknown", False), control_releasing=True)
    assert own_leftover(ECOFLOW_CONTROL, unread, releasing)
    assert not own_leftover(ECOFLOW_CONTROL, unread, replace(releasing, settings={
        "operating mode": "unavailable", "Modbus control": "off"
    }))
    assert own_leftover(ECOFLOW_CONTROL, "self_managed:Modbus control:on", management("unknown", True, "on"))
    assert not own_leftover(ECOFLOW_CONTROL, unread)
    assert not own_leftover(ECOFLOW_CONTROL, unread, management("unknown", False))
    assert not own_leftover(ECOFLOW_CONTROL, unread, management("unavailable", True))
    assert not own_leftover(ECOFLOW_CONTROL, "self_managed:operating mode:ai", management("ai", True))
    assert not own_leftover(ECOFLOW_CONTROL, "externally_controlled:outside", management("unknown", True))
    # Nothing of SpotNav's own standing (all free) is no leftover.
    assert not own_leftover(ECOFLOW_CONTROL, unread, management("self_consumption", True))


def test_a_firmware_without_the_dead_man_fails_the_step_and_is_still_taken_back() -> None:
    executor, ocean = _ocean(no_deadman=True)
    verification, _results, _end = _test_run(ocean, executor)

    outcomes = {mode: row["outcome"] for mode, row in verification.report()["modes"].items()}
    assert outcomes["expiry"] == "ignored" and outcomes["normal"] == "restored"
    assert gate.mode_verdict(outcomes["expiry"]) == "fail"
    # The hold the inverter kept was ended by taking the plant back: Automatic sent with the heartbeat running.
    assert ocean.command[0] == "automatic" and ocean.states["modbus_control"] == "off"


def test_the_card_shows_the_dead_man_step_after_the_hold_only_where_it_runs() -> None:
    from custom_components.spotnav.hardware_test import DEADMAN_STEP, battery_steps  # noqa: PLC0415

    plain = {"modes": {"hold": {"outcome": "obeyed"}, "normal": {"outcome": "restored"}}}
    assert [row["step"] for row in battery_steps(plain, None, False)] == ["hold", "charge", "discharge", "hand_back"]
    timed = {"modes": {**plain["modes"], "expiry": {"outcome": "obeyed"}}}
    rows = battery_steps(timed, "expiry", True)
    assert [row["step"] for row in rows] == ["hold", DEADMAN_STEP[0], "charge", "discharge", "hand_back"]
    assert rows[1]["status"] == "passed"
    assert battery_steps({"modes": {"expiry": {"outcome": None}}}, "expiry", True)[1]["status"] == "running"


def test_shadow_only_shows_what_it_would_write_and_hand_back_and_writes_nothing() -> None:
    from custom_components.spotnav.battery.executor import preview  # noqa: PLC0415

    _executor, ocean = _ocean()
    seen = preview(ECOFLOW_CONTROL, inputs(ocean, T0, "grid_charge", 3.0, power_kw=ocean.power_kw()))
    assert seen.blocker is None
    assert [(op.role, op.value) for op in seen.writes] == [
        ("modbus_control", True), ("charge_power", 3000.0), ("battery_mode", "charge_battery")
    ]
    assert [(op.role, op.value) for op in seen.restores] == [("battery_mode", "automatic"), ("modbus_control", False)]
    assert ocean.writes == [] and ocean.states == STATES


# --- the mode wakes a moment after the switch (hardware test, firmware 5.2.38.81) ------------------------------------


def test_a_hold_waits_for_the_mode_to_wake_after_the_switch_instead_of_failing() -> None:
    """The switch echoes on at once, while the mode stays unavailable until the integration's heartbeat holds control:
    written then, Home Assistant skips it and the hold was handed back (`write_not_taken:battery_mode:service_failed`).
    The executor waits for the mode to wake (`IDLE_WAKE_S`) and writes it then."""
    executor, ocean = _ocean(wake_s=12.0)
    _now, results = _run(executor, ocean, T0, 12, "hold")
    assert events(results, "hand_back") == [] and events(results, "not_taken") == []
    modes = [op for result in results for op in result.ops if op.role == "battery_mode"]
    assert len(modes) == 1, "the mode written once, once awake"
    assert executor.state.phase == "active" and ocean.mode == "hold_battery" and ocean.power_kw() == 0.0


def test_a_charge_waits_for_its_power_to_wake_too() -> None:
    executor, ocean = _ocean(wake_s=12.0)
    _now, results = _run(executor, ocean, T0, 14, "grid_charge", 2.0)
    assert events(results, "hand_back") == []
    assert ocean.mode == "charge_battery" and ocean.presets["charge_power"] == 2000.0


def test_a_mode_that_never_wakes_is_written_after_the_wait_and_handed_back() -> None:
    from custom_components.spotnav.battery.executor.const import IDLE_WAKE_S

    executor, ocean = _ocean(wake_s=10_000.0)
    looks = int(IDLE_WAKE_S / TICK.total_seconds()) + 8
    _now, results = _run(executor, ocean, T0, looks, "hold")
    handed = events(results, "hand_back")
    assert handed and handed[0]["reason"].startswith("write_not_taken:battery_mode:")


# --- the rating from the integration's range (#373) ------------------------------------------------------------------


def test_the_power_numbers_range_is_the_rating_the_hardware_test_judges_a_discharge_by() -> None:
    """No rating is read on a PowerOcean, so the hardware test never judged its discharge (`rating_unknown`). The
    integration bounds its Charge and Discharge Battery powers by the battery's modules and the inverter's rating:
    that maximum is the rating, unless it is its own 30 kW for a ceiling it does not know."""
    from custom_components.spotnav.battery.executor import RoleRead  # noqa: PLC0415

    def reads(charge: float | None, discharge: float | None) -> dict[str, RoleRead]:
        return {
            "charge_power": RoleRead(entity_id="number.c", state="2000", found=True, enabled=True, maximum=charge),
            "discharge_power": RoleRead(entity_id="number.d", state="2000", found=True, enabled=True, maximum=discharge),
        }

    control = ECOFLOW_CONTROL
    assert control.range_rating_kw("discharge", reads(5000.0, 10000.0)) == 10.0
    assert control.range_rating_kw("charge", reads(5000.0, 10000.0)) == 5.0
    for unknown in (30000.0, 0.0, None, float("nan")):
        assert control.range_rating_kw("discharge", reads(5000.0, unknown)) is None
    assert control.range_rating_kw("discharge", {}) is None
    assert control.range_rating_kw("sale", reads(5000.0, 10000.0)) is None
    # Other recipes read their rating elsewhere: no range stands in for it.
    assert all(
        not other.rating_roles for other in commands.CONTROLS if other is not ECOFLOW_CONTROL
    )


# --- the timed command: `set_battery_command` with `expire_in` (#370) -----------------------------------------------

TIMED = commands.ECOFLOW_EXPIRE_CONTROL


def test_the_timed_recipe_runs_only_on_the_releases_whose_action_was_read() -> None:
    own = ECOFLOW_CONTROL
    assert own.recipe == "" and TIMED.recipe == commands.ECOFLOW_EXPIRE_RECIPE == "expire_in"
    for version in ("2.7.0", "2.14.4", "2.15.0-beta.3", "2.15.9"):
        assert own.recipe_for(version) == "expire_in", version
        assert TIMED.recipe_for(version) == "expire_in", version
    # Fail closed: a release not read, older, a beta of 2.7.0 (its field was `timeout`), or 2.16 and later.
    for version in (None, "", "garbage", "2.6.9", "2.7.0b2", "2.16.0", "2.16.0b1", "3.0.0"):
        assert own.recipe_for(version) == "", version
    assert own.with_recipe("expire_in") is TIMED and TIMED.with_recipe("expire_in") is TIMED
    assert TIMED.with_recipe("") is own and TIMED.with_recipe(None) is own and TIMED.with_recipe("unknown") is own
    assert commands.control_for("ecoflow") is own
    # The same roles, revision and hold: a snapshot written by either is handed back by either.
    assert {role.name for role in TIMED.roles} == {role.name for role in own.roles}
    assert TIMED.recipe_rev == own.recipe_rev == 5 and TIMED.variant_names() == own.variant_names()
    assert TIMED.field_tested and TIMED.restore_order == own.restore_order
    # No other brand has a variant.
    assert [control.brand for control in commands.CONTROLS if control.recipe_variants] == ["ecoflow"]


def test_a_recipe_variant_is_the_brands_own_recipe_written_another_way() -> None:
    other_roles = replace(TIMED, roles=TIMED.roles[:-1] + (replace(TIMED.roles[-1], name="other"),),
                          enter_order=("modbus_control", "other"), restore_order=("other", "modbus_control"),
                          states={}, expiry=commands.NO_EXPIRY)
    for variant in (other_roles, replace(TIMED, recipe_rev=4), replace(TIMED, recipe="")):
        with pytest.raises(ValueError, match="recipe variant"):
            replace(commands.ECOFLOW_ENTITY_CONTROL, recipe_variants=(
                commands.RecipeVariant("expire_in", lambda _version: True, variant),
            ))


def test_the_timed_recipe_sends_each_mode_with_its_power_and_expiry_in_one_call() -> None:
    assert TIMED.wanted("hold", 2.0) == {"modbus_control": True, "battery_mode": "hold_battery"}
    assert TIMED.wanted("grid_charge", 2.35) == {"modbus_control": True, "battery_mode": "charge_battery:2300"}
    assert TIMED.wanted("discharge_house", 2.0) == {"modbus_control": True, "battery_mode": "automatic"}
    assert TIMED.wanted("export_discharge", 1.0) == {"modbus_control": True, "battery_mode": "discharge_battery:1000"}
    # A power that rounds to 0 W is a hold, as in the brand's own recipe; nothing is snapshot.
    assert TIMED.wanted("grid_charge", 0.05) == TIMED.wanted("hold", 0.0) == TIMED.wanted("export_discharge", 0.0)
    assert TIMED.wanted("self_consume", 0.0) == {}
    role = TIMED.role("battery_mode")
    assert role.method == "service" and role.call is commands.ecoflow_role_call and not role.restored

    def call(value: Any, device_id: str | None = "dev") -> tuple[str, str, dict[str, Any]]:
        return commands.service_call(
            role.method, "select.ecoflow_battery_mode", value, device_id=device_id, services=role.services,
            call=role.call,
        )

    service = ("ef_powerocean_tcpmodbus", "set_battery_command")
    assert call("hold_battery") == (*service, {"device_id": "dev", "mode": "hold_battery", "expire_in": 60})
    assert call("charge_battery:2300") == (
        *service, {"device_id": "dev", "mode": "charge_battery", "power": 2300, "expire_in": 60},
    )
    assert call("discharge_battery:1000") == (
        *service, {"device_id": "dev", "mode": "discharge_battery", "power": 1000, "expire_in": 60},
    )
    # Automatic (a hand-back, the discharge to the house, a hold's peak cover) on the select, as before.
    assert call("automatic", None) == (
        "select", "select_option", {"entity_id": "select.ecoflow_battery_mode", "option": "automatic"},
    )
    for value in ("charge_battery:0", "charge_battery", "charge_battery:x", "hold_battery:100", "automatic:100",
                  "boost", 1.0, True):
        with pytest.raises(ValueError):
            call(value)
    with pytest.raises(ValueError):
        call("hold_battery", None)  # no device to name
    assert commands.ECOFLOW_EXPIRE_IN_S == 60 and commands.ECOFLOW_RENEW_S == 20


def test_the_timed_recipes_mode_is_read_with_the_power_the_integration_keeps_for_it() -> None:
    read = TIMED.role("battery_mode").compose
    assert read is not None
    assert read("charge_battery", ("2300.0", "1000")) == "charge_battery:2300"
    assert read("discharge_battery", ("2300", "1000.0")) == "discharge_battery:1000"
    assert read("hold_battery", (None, None)) == "hold_battery"
    assert read("automatic", ("unavailable", "unavailable")) == "automatic"
    assert read("unavailable", ("unavailable", "unavailable")) == "unavailable"
    assert read(None, ("1", "2")) is None
    for power in ("unavailable", None, "nan", "x"):
        assert read("charge_battery", (power, "1000")) is None


def test_a_timed_command_is_renewed_every_20_s_and_runs_on_while_it_is() -> None:
    executor, ocean = _ocean_timed()
    _now, results = _run(executor, ocean, T0, 30, "grid_charge", 2.0)
    sent = [op for result in results for op in result.ops if op.role == "battery_mode"]
    assert {op.value for op in sent} == {"charge_battery:2000"} and {op.method for op in sent} == {"service"}
    # About one every two looks, none counted against the day's writes.
    assert 13 <= len(sent) <= 16 and executor.state.setpoint_writes_today == 1
    assert not ocean.expired and ocean.following() == "charge_battery" and executor.state.phase == "active"
    assert ocean.expires_at is not None and ocean.expires_at - ocean.now >= timedelta(seconds=40)
    assert executor.state.recipe == "expire_in"


def test_spotnav_stalled_the_integration_ends_the_command_by_its_lease_and_it_is_handed_back() -> None:
    executor, ocean = _ocean_timed()
    now, _results = _run(executor, ocean, T0, 6, "grid_charge", 2.0)
    # SpotNav stops looking while Home Assistant (and the integration) run: within a minute and a poll the
    # integration sends Automatic, with Modbus Control on: the grid charge stops.
    stalled = now + timedelta(seconds=70)
    ocean.at(stalled)
    assert ocean.expired == ["charge_battery"] and ocean.following() == "automatic"
    assert ocean.states["modbus_control"] == "on" and ocean.power_kw() == ocean.idle_kw
    now, results = _run(executor, ocean, stalled, 4, "grid_charge", 2.0)
    # The lease did what it is for (SpotNav renewed nothing for its minute): no command not obeyed, but the
    # Automatic found is not SpotNav's, so it hands back and starts nothing again by itself.
    assert not events(results, "lease_lapsed")
    assert events(results, "hand_back")[0]["reason"] == "changed_outside_spotnav:battery_mode"
    assert written(results) == [("modbus_control", False)]
    _now, later = _run(executor, ocean, now, 12, "grid_charge", 2.0)
    assert written(later) == [] and executor.state.phase == "blocked"


def test_a_command_that_ends_while_spotnav_renews_it_counts_as_not_obeyed() -> None:
    executor, ocean = _ocean_timed()
    now, _results = _run(executor, ocean, T0, 6, "grid_charge", 2.0)
    # The integration sends Automatic well inside the minute SpotNav's last renewal asked for.
    ocean.expired.append(ocean.mode)
    ocean.mode, ocean.expires_at = "automatic", None
    ocean._send()
    now, results = _run(executor, ocean, now, 4, "grid_charge", 2.0)
    assert [event["reason"] for event in events(results, "lease_lapsed")] == ["battery_mode"]
    assert events(results, "hand_back")[0]["reason"] == "not_obeyed:grid_charge:expired"
    assert executor.state.phase == "blocked" and executor.state.blocked == "not_obeyed:grid_charge:expired"
    # Automatic already stands: the hand-back turns the switch off only, and nothing is started again.
    assert written(results) == [("modbus_control", False)]
    _now, later = _run(executor, ocean, now, 12, "grid_charge", 2.0)
    assert written(later) == [] and executor.state.phase == "blocked"


def test_the_integrations_word_that_the_command_expired_is_not_obeyed_outside_the_expiry_test() -> None:
    executor, ocean = _ocean_timed()
    now, _results = _run(executor, ocean, T0, 4, "hold")
    # In the expiry test the lapse is the test's own.
    probe = executor.step(inputs(ocean.at(now), now, "hold", power_kw=0.0, lease_lapsed=True, expiry_probe=True))
    assert not events([probe], "lease_lapsed") and executor.state.phase == "active"
    now += TICK
    result = executor.step(inputs(ocean.at(now), now, "hold", power_kw=0.0, lease_lapsed=True))
    assert [event["reason"] for event in events([result], "lease_lapsed")] == ["integration"]
    assert executor.state.blocked == "not_obeyed:hold:expired"
    # The brand's own recipe has no such timer: the word changes nothing there.
    own, plant = _ocean()
    now, _results = _run(own, plant, T0, 4, "hold")
    own.step(inputs(plant.at(now), now, "hold", power_kw=0.0, lease_lapsed=True))
    assert own.state.phase == "active"


def test_a_select_change_from_outside_is_someone_elses_not_a_lapse() -> None:
    executor, ocean = _ocean_timed()
    now, _results = _run(executor, ocean, T0, 4, "hold")
    ocean.mode, ocean.expires_at = "charge_battery", None  # the owner picks Charge Battery on the select
    _now, results = _run(executor, ocean, now, 12, "hold")
    assert not events(results, "lease_lapsed")
    assert executor.state.blocked is not None and executor.state.blocked.startswith("changed_outside_spotnav")


def test_a_hand_back_writes_automatic_on_the_select_then_the_switch_off() -> None:
    executor, ocean = _ocean_timed()
    now, _results = _run(executor, ocean, T0, 4, "export_discharge", 1.5)
    _now, results = _run(executor, ocean, now, 4, "self_consume")
    ops = [op for result in results for op in result.ops]
    assert [(op.role, op.method, op.value, op.restore) for op in ops] == [
        ("battery_mode", "service", "automatic", True), ("modbus_control", "switch", False, True),
    ]
    assert commands.service_call(ops[0].method, "select.x", ops[0].value, call=TIMED.role("battery_mode").call)[:2] == (
        "select", "select_option",
    )
    assert ocean.mode == "automatic" and ocean.expires_at is None and executor.state.phase == "idle"


def test_the_discharge_to_the_house_sends_no_timed_command_and_renews_nothing() -> None:
    executor, ocean = _ocean_timed()
    _now, results = _run(executor, ocean, T0, 12, "discharge_house")
    assert written(results) == [("modbus_control", True)] and not events(results, "renew")
    assert ocean.expires_at is None and executor.state.phase == "active"


def test_a_stored_state_hands_back_with_the_recipe_it_was_written_with() -> None:
    from custom_components.spotnav.battery.executor import ExecState  # noqa: PLC0415

    executor, ocean = _ocean_timed()
    _run(executor, ocean, T0, 4, "hold")
    stored = ExecState.from_dict(executor.state.as_dict())
    assert stored.recipe == "expire_in"
    again = Executor(ECOFLOW_CONTROL, state=stored)
    assert again.control is TIMED
    assert not again.use_recipe("") and again.control is TIMED  # it holds a command
    # The brand's own recipe stores nothing (a state from before variants reads the same).
    fresh = Executor(ECOFLOW_CONTROL)
    assert fresh.state.recipe is None and "recipe" not in fresh.state.as_dict()
    assert fresh.use_recipe("expire_in") and fresh.control is TIMED and fresh.state.recipe == "expire_in"
    assert fresh.use_recipe("") and fresh.control is ECOFLOW_CONTROL and fresh.state.recipe is None
    assert fresh.use_recipe("") and not fresh.use_recipe("unknown") and fresh.control is ECOFLOW_CONTROL


def test_the_ha_down_cap_lifts_only_once_both_timers_were_measured() -> None:
    expiry = TIMED.expiry
    assert expiry.kind == "device_lease" and expiry.renewer == "spotnav" and expiry.window_s == 60.0
    assert expiry.renew_s == 20 and expiry.renewed_roles == ("battery_mode",)
    assert expiry.backstop == commands.ECOFLOW_ENTITY_CONTROL.expiry and expiry.lapse_not_obeyed
    # As shipped the heartbeat is measured on one firmware (owner decision 2026-12-30) and the lease is not: the cap
    # stays until the routine has timed the lease on the plant.
    assert expiry.evidence == "stated" and expiry.backstop.evidence == "measured"
    assert expiry.backstop.measured_on == frozenset({"5.2.38.81 | ef_powerocean_tcpmodbus 2.14.4 r5"})
    key = "5.2.38.81 | ef_powerocean_tcpmodbus 2.14.4 r5"
    assert gate.expiry_measured(expiry.backstop, key) and not gate.expiry_measured(expiry.backstop, key.replace("2.14.4", "2.15.0"))
    assert not gate.expiry_measured(expiry, key)

    def lifts(measured: bool, backstop: bool) -> bool:
        return gate.expiry_lifts(expiry, measured=measured, slow=False, fixed_charge=False, backstop_measured=backstop)

    assert not lifts(False, False) and not lifts(True, False) and not lifts(False, True) and lifts(True, True)
    # The routine tries the timer only once the heartbeat under it was measured: before, a pass would lift nothing.
    assert not gate.expiry_testable(expiry, slow=False, fixed_charge=False)
    assert gate.expiry_testable(expiry, slow=False, fixed_charge=False, backstop_measured=True)
    # The heartbeat alone never lifts, measured or not; a backstop longer than a minute never does either.
    assert not gate.expiry_lifts(
        ECOFLOW_CONTROL.expiry, measured=True, slow=False, fixed_charge=False, backstop_measured=True
    )
    slow_backstop = replace(expiry, backstop=replace(expiry.backstop, window_s=120.0))
    assert not gate.expiry_lifts(slow_backstop, measured=True, slow=False, fixed_charge=False, backstop_measured=True)
    # Home Assistant down: the longer of the two windows bounds what a charge may still take.
    assert gate.expiry_energy_kwh(expiry, 3.6) == pytest.approx(0.06)
    assert gate.expiry_energy_kwh(slow_backstop, 3.6) == pytest.approx(0.12)
    assert gate.expiry_note(expiry, measured=False) == "lease stated, not measured"


def test_a_backstop_and_a_lapse_not_obeyed_are_for_a_command_spotnav_renews() -> None:
    heartbeat = commands.ECOFLOW_ENTITY_CONTROL.expiry
    with pytest.raises(ValueError, match="backstop"):
        replace(heartbeat, backstop=heartbeat)
    with pytest.raises(ValueError, match="backstop"):
        replace(TIMED.expiry, backstop=TIMED.expiry)
    with pytest.raises(ValueError, match="lapse"):
        replace(TIMED.expiry, fallback_values=())
    with pytest.raises(ValueError, match="lapse"):
        replace(TIMED.expiry, lapse_not_obeyed=False)
    with pytest.raises(ValueError, match="service role"):
        replace(TIMED.role("modbus_control"), call=commands.ecoflow_role_call)
