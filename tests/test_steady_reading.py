"""A steady reading of an integration that writes only on change, kept current by a heartbeat of the same poll
(`site/steady_reading.py`): the site's phases and the battery's power agree, a stale heartbeat, an unavailable
reading and the hard cap each end it, other integrations are untouched, and a frozen meter is still caught."""

from __future__ import annotations

import math
from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.site.measurement_source import PhaseMeasurementSource, read_phase_measurement
from custom_components.spotnav.site.meter_cadence import ReportCadence
from custom_components.spotnav.site.meter_freeze import MeterFreezeWatch, MeterLook
from custom_components.spotnav.site.site_capacity import (
    calculate_site_capacity,
    classify_current,
    CONFIRMED_UNCHANGED_MARGIN_A,
    DirectPhaseMeasurement,
    SiteCalculationConfig,
)
from custom_components.spotnav.site.site_capacity_controller.readings import Readings
from custom_components.spotnav.site.steady_reading import (
    heartbeat_entity_ids,
    listen_heartbeats,
    report_age_s,
    STEADY_CAP_S,
    steady_readings,
    sun_below_horizon,
    WRITES_ON_CHANGE_ONLY,
)

EF = "ef_powerocean_tcpmodbus"
MAX_AGE_S = 120.0


_KEYS = (
    "battery_power", "grid_current_l1", "grid_current_l2", "grid_current_l3",
    "voltage_l1", "voltage_l2", "voltage_l3", "grid_voltage_l1", "grid_voltage_l2", "grid_voltage_l3",
)
_READINGS = ("battery_power", "grid_current_l1", "grid_current_l2", "grid_current_l3")


def _listen(hass: HomeAssistant, ids: dict[str, str]) -> None:
    """The site controller's listener, subscribed to the heartbeats of the plant's readings as resolved now."""
    listen_heartbeats(
        hass, "site", {beat for key in _READINGS for beat in heartbeat_entity_ids(hass, ids[key])}
    )


def _plant(
    hass: HomeAssistant, platform: str = EF, *, loaded: bool = True, listen: bool = True, suffix: str = ""
) -> dict[str, str]:
    """An inverter's config entry with its battery power, grid-side currents and both sets of AC voltages, registered
    the way the integration registers them (unique id `<entry id>_<key>`); entity ids by key. The site's heartbeat
    listener subscribed to them unless `listen` is false; `suffix` names the voltages' entities."""
    entry = MockConfigEntry(
        domain=platform, state=ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ids: dict[str, str] = {}
    for key in _KEYS:
        object_id = f"{platform}_{key}" + ("" if key in _READINGS else suffix)
        ids[key] = registry.async_get_or_create(
            "sensor", platform, f"{entry.entry_id}_{key}", config_entry=entry, suggested_object_id=object_id
        ).entity_id
    if listen:
        _listen(hass, ids)
    return ids


def _set(hass: HomeAssistant, entity_id: str, value: str, unit: str) -> None:
    hass.states.async_set(entity_id, value, {"unit_of_measurement": unit})


def _voltages(hass: HomeAssistant, ids: dict[str, str], volts: float, *, grid: bool = True, inverter: bool = True) -> None:
    for phase in ("l1", "l2", "l3"):
        if inverter:
            _set(hass, ids[f"voltage_{phase}"], f"{volts:.2f}", "V")
        if grid:
            _set(hass, ids[f"grid_voltage_{phase}"], f"{volts + 0.3:.2f}", "V")


def _poll(hass: HomeAssistant, freezer, ids: dict[str, str], seconds: float, **kwargs) -> None:
    """The integration polls every 5 s for `seconds`: only the voltages, which jitter, are written."""
    volts = 230.0
    for _ in range(int(seconds // 5)):
        freezer.tick(5.0)
        volts += 0.01
        _voltages(hass, ids, volts, **kwargs)


def test_only_ecoflow_is_listed() -> None:
    assert WRITES_ON_CHANGE_ONLY == frozenset({EF})


async def test_a_steady_zero_battery_power_is_current_on_its_heartbeat(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass)
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    state = hass.states.get(ids["battery_power"])
    assert (dt_util.utcnow() - state.last_reported).total_seconds() >= 175.0
    assert report_age_s(hass, state) == 0.0
    detail = steady_readings(hass, [ids["battery_power"]])[ids["battery_power"]]
    # The battery beats with the inverter's own voltages.
    assert detail["heartbeat"] in {ids["voltage_l1"], ids["voltage_l2"], ids["voltage_l3"]}
    assert detail["heartbeat_age_s"] == 0.0 and detail["value_age_s"] >= 175.0


async def test_the_battery_reading_age_agrees(hass: HomeAssistant, freezer) -> None:
    """The site controller's reading of the battery (what the battery control's age is taken from) uses the same
    report age."""
    ids = _plant(hass)
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    readings = Readings()
    readings.hass = hass  # type: ignore[attr-defined]
    value = readings._power_phase_value(ids["battery_power"])
    assert value.value == 0.0 and value.age_s is not None and value.age_s >= 175.0
    assert value.report_age_s == 0.0


async def test_a_heartbeat_that_stopped_leaves_the_reading_stale(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass)
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 30.0)
    freezer.tick(150.0)  # nothing polled since
    state = hass.states.get(ids["battery_power"])
    age = report_age_s(hass, state)
    assert age is not None and age > MAX_AGE_S
    # The heartbeat's own last move, 150 s ago, is the best it can say: still past the limit.
    assert age == 150.0


async def test_a_heartbeat_no_listener_counts_keeps_nothing_current(hass: HomeAssistant, freezer) -> None:
    """The integration re-added under a new config entry while SpotNav runs on: the reading's entity keeps its id,
    its heartbeats get new ones, which the site's listener (subscribed at SpotNav's start) never counts. They vouch for
    nothing, so the reading ages as it would without them, until SpotNav listens to them (its reload)."""
    old = _plant(hass)
    registry = er.async_get(hass)
    for key in _KEYS:
        registry.async_remove(old[key])
        hass.states.async_remove(old[key])
    ids = _plant(hass, listen=False, suffix="_2")
    assert ids["battery_power"] == old["battery_power"]
    assert ids["voltage_l1"] != old["voltage_l1"]
    _set(hass, ids["battery_power"], "0", "W")
    _set(hass, ids["grid_current_l1"], "1.58", "A")
    _poll(hass, freezer, ids, 180.0)
    for key in ("battery_power", "grid_current_l1"):
        age = report_age_s(hass, hass.states.get(ids[key]))
        assert age is not None and age >= 175.0
    assert steady_readings(hass, [ids["battery_power"], ids["grid_current_l1"]]) == {}
    # SpotNav reloaded: its listener subscribed to the new heartbeats, which vouch again.
    _listen(hass, ids)
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 0.0
    assert report_age_s(hass, hass.states.get(ids["grid_current_l1"])) == 0.0


async def test_an_unavailable_reading_is_never_kept_current(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass)
    hass.states.async_set(ids["battery_power"], "unavailable")
    _poll(hass, freezer, ids, 180.0)
    state = hass.states.get(ids["battery_power"])
    assert report_age_s(hass, state) >= 175.0
    assert steady_readings(hass, [ids["battery_power"]]) == {}


async def test_an_unavailable_heartbeat_keeps_nothing_current(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass)
    _set(hass, ids["battery_power"], "0", "W")
    freezer.tick(180.0)
    # The integration distrusts its voltages (written as unavailable, a write all the same).
    for phase in ("l1", "l2", "l3"):
        hass.states.async_set(ids[f"voltage_{phase}"], "unavailable")
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 180.0


async def test_past_the_hard_cap_a_steady_grid_current_is_stale(hass: HomeAssistant, freezer) -> None:
    """The site meter keeps the cap: a grid current that holds still past it goes stale though its heartbeat moves."""
    ids = _plant(hass)
    _set(hass, ids["grid_current_l1"], "1.58", "A")
    _poll(hass, freezer, ids, STEADY_CAP_S - 5.0)
    assert report_age_s(hass, hass.states.get(ids["grid_current_l1"])) == 0.0
    _poll(hass, freezer, ids, 10.0)
    age = report_age_s(hass, hass.states.get(ids["grid_current_l1"]))
    assert age is not None and age > STEADY_CAP_S


async def test_a_battery_held_at_zero_for_three_hours_stays_current(hass: HomeAssistant, freezer) -> None:
    """The battery's own power has no cap: a hold keeps it at exactly 0 W for hours."""
    ids = _plant(hass)
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 3 * 3600.0)
    state = hass.states.get(ids["battery_power"])
    assert (dt_util.utcnow() - state.last_updated).total_seconds() >= 3 * 3600.0 - 5.0
    assert report_age_s(hass, state) == 0.0
    # Its heartbeat stopping still ends it.
    freezer.tick(150.0)
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 150.0


async def test_an_unloaded_entry_keeps_nothing_current(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass, loaded=False)
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) >= 175.0


async def test_other_integrations_are_unchanged(hass: HomeAssistant, freezer) -> None:
    ids = _plant(hass, platform="sigen")
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) >= 175.0
    # An entity in no registry at all.
    _set(hass, "sensor.loose_power", "0", "W")
    freezer.tick(10.0)
    assert report_age_s(hass, hass.states.get("sensor.loose_power")) == 10.0


async def test_the_grid_currents_beat_only_with_the_meters_own_voltages(hass: HomeAssistant, freezer) -> None:
    """The external meter's currents and voltages come from the same meter: the inverter's own voltages moving say
    nothing of it."""
    ids = _plant(hass)
    _set(hass, ids["grid_current_l1"], "1.58", "A")
    _poll(hass, freezer, ids, 180.0, grid=False)
    assert report_age_s(hass, hass.states.get(ids["grid_current_l1"])) >= 175.0
    _poll(hass, freezer, ids, 5.0, inverter=False)
    assert report_age_s(hass, hass.states.get(ids["grid_current_l1"])) == 0.0


#: At the home (`_home`): the sun 11 degrees up at 11:00 UTC on 25 December, 55 down at 22:00, 1.5 down at 07:30 on
#: the 26th and 4 up at 08:30.
DAY = "2026-12-25T11:00:00+00:00"
NIGHT = "2026-12-25T22:00:00+00:00"


def _home(hass: HomeAssistant, lat: float | None = 55.7, lon: float | None = 13.2) -> None:
    hass.config.latitude, hass.config.longitude = lat, lon  # type: ignore[assignment]


def _house_and_sun(hass: HomeAssistant, ids: dict[str, str]) -> dict[str, str]:
    """The plant's own house load and solar power, on the inverter's config entry."""
    registry = er.async_get(hass)
    entry = hass.config_entries.async_get_entry(registry.async_get(ids["battery_power"]).config_entry_id)
    return {
        key: registry.async_get_or_create(
            "sensor", EF, f"{entry.entry_id}_{key}", config_entry=entry, suggested_object_id=f"{EF}_{key}"
        ).entity_id
        for key in ("house_power", "solar_power")
    }


async def test_the_plants_house_and_sun_beat_with_the_inverters_voltages_under_the_cap(
    hass: HomeAssistant, freezer
) -> None:
    """The plant's own house load and solar power (the adapter's `plant_load_power`, `plant_pv_power`, which the
    hardware test reads where the site's grid power is not read) beat with the inverter's own voltages, as every
    reading but the grid currents, and keep the cap: only the battery's power is uncapped. The site's listener needs
    nothing new: the battery's power already has the same heartbeats. In daylight a steady 0 W of solar power keeps
    the cap too."""
    _home(hass)
    freezer.move_to(DAY)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    inverter = {ids["voltage_l1"], ids["voltage_l2"], ids["voltage_l3"]}
    for entity_id in plant.values():
        assert set(heartbeat_entity_ids(hass, entity_id)) == inverter
    _set(hass, ids["battery_power"], "0", "W")
    _set(hass, plant["house_power"], "1500", "W")
    _set(hass, plant["solar_power"], "0", "W")
    _poll(hass, freezer, ids, STEADY_CAP_S - 5.0)
    for entity_id in plant.values():
        assert report_age_s(hass, hass.states.get(entity_id)) == 0.0
    _poll(hass, freezer, ids, 10.0)
    for entity_id in plant.values():
        age = report_age_s(hass, hass.states.get(entity_id))
        assert age is not None and age > STEADY_CAP_S
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 0.0


async def test_a_nights_steady_zero_solar_power_stays_current_past_the_cap(hass: HomeAssistant, freezer) -> None:
    """After dark the plant's solar power sits at exactly 0 W for hours, which an integration that writes only on
    change never re-reports: on its heartbeat it stays current past the cap while the sun is below the horizon, and
    goes back under the cap once the sun is up. The house load keeps the cap all night."""
    _home(hass)
    freezer.move_to(NIGHT)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    _set(hass, plant["solar_power"], "0", "W")
    _set(hass, plant["house_power"], "1500", "W")
    _poll(hass, freezer, ids, 2 * 3600.0)
    sun = hass.states.get(plant["solar_power"])
    assert (dt_util.utcnow() - sun.last_updated).total_seconds() >= 2 * 3600.0 - 5.0
    assert report_age_s(hass, sun) == 0.0
    assert steady_readings(hass, [plant["solar_power"]])[plant["solar_power"]]["heartbeat_age_s"] == 0.0
    assert report_age_s(hass, hass.states.get(plant["house_power"])) > STEADY_CAP_S
    # Its heartbeat stopping still ends it.
    freezer.tick(150.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) == 150.0
    # Sunrise (1.5 degrees down at 07:30, 4 up at 08:30): current until the sun is up, then the cap again.
    freezer.move_to("2026-12-26T07:30:00+00:00")
    _poll(hass, freezer, ids, 10.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) == 0.0
    freezer.move_to("2026-12-26T08:30:00+00:00")
    _poll(hass, freezer, ids, 10.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) > STEADY_CAP_S


async def test_a_nights_steady_solar_power_that_is_not_zero_keeps_the_cap(hass: HomeAssistant, freezer) -> None:
    _home(hass)
    freezer.move_to(NIGHT)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    _set(hass, plant["solar_power"], "3", "W")
    _poll(hass, freezer, ids, STEADY_CAP_S + 10.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) > STEADY_CAP_S


async def test_without_the_homes_location_a_steady_zero_solar_power_keeps_the_cap(hass: HomeAssistant, freezer) -> None:
    # The sun's elevation cannot be told: the night is never assumed.
    _home(hass, None, None)
    freezer.move_to(NIGHT)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    _set(hass, plant["solar_power"], "0", "W")
    _poll(hass, freezer, ids, STEADY_CAP_S + 10.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) > STEADY_CAP_S
    assert not sun_below_horizon(hass, dt_util.utcnow())
    _home(hass, math.nan, 13.2)
    assert not sun_below_horizon(hass, dt_util.utcnow())
    _home(hass)
    assert sun_below_horizon(hass, dt_util.utcnow())


async def test_the_night_rule_is_only_for_the_plants_solar_power(hass: HomeAssistant, freezer) -> None:
    # A grid current or any other reading at exactly 0 after dark keeps the cap: the site meter's fuse readings never
    # take it.
    _home(hass)
    freezer.move_to(NIGHT)
    ids = _plant(hass)
    _set(hass, ids["grid_current_l1"], "0", "A")
    _poll(hass, freezer, ids, STEADY_CAP_S + 10.0)
    assert report_age_s(hass, hass.states.get(ids["grid_current_l1"])) > STEADY_CAP_S
    # The same key on another integration: no heartbeat at all.
    other = _plant(hass, platform="sigen")
    _set(hass, other["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 30.0)
    assert report_age_s(hass, hass.states.get(other["battery_power"])) >= 25.0


def _site_result(hass: HomeAssistant, ids: dict[str, str]):
    source = PhaseMeasurementSource(
        kind="separate_entities",
        entity_ids={phase: ids[f"grid_current_{phase.lower()}"] for phase in ("L1", "L2", "L3")},
    )
    values = read_phase_measurement(hass, source, classify_current)
    return calculate_site_capacity(
        SiteCalculationConfig(
            main_fuse_a=20.0,
            safety_margin_a=0.0,
            measurement_mode="direct_phase_current",
            max_age_s=MAX_AGE_S,
            direct=DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"]),
        ),
        [],
    )


async def test_the_site_meter_pattern_of_the_report(hass: HomeAssistant, freezer) -> None:
    """The hardware test's site: the grid-side currents unchanged for 45, 90 and 135 s while the integration polled
    every 5 s. They are kept as `confirmed_unchanged`, with its headroom discount, never as fresh; without a
    heartbeat the site's measurement was stale."""
    ids = _plant(hass)
    _set(hass, ids["grid_current_l3"], "2.06", "A")
    _poll(hass, freezer, ids, 45.0, grid=False)
    _set(hass, ids["grid_current_l2"], "1.72", "A")
    _poll(hass, freezer, ids, 45.0, grid=False)
    _set(hass, ids["grid_current_l1"], "1.58", "A")
    _poll(hass, freezer, ids, 135.0, grid=False)
    stale = _site_result(hass, ids)
    assert stale.state == "stale_measurements"

    _poll(hass, freezer, ids, 5.0)
    result = _site_result(hass, ids)
    assert result.state == "observing"
    assert set(result.phase_liveness.values()) == {"confirmed_unchanged"}
    assert result.phase_headroom_a["L1"] == 20.0 - 1.58 - CONFIRMED_UNCHANGED_MARGIN_A
    assert result.confidence == "guarded"


async def test_a_frozen_meter_is_still_caught_on_its_heartbeat(hass: HomeAssistant, freezer) -> None:
    """SpotNav's own loads move by 3 kW while the meter's current holds still and the integration polls on: the
    frozen-meter rule counts the heartbeat's reports as the meter's and takes it for frozen. On the meter's own
    reports alone (it writes none while it holds still) it never could."""
    ids = _plant(hass)
    meter = ids["grid_current_l1"]
    _set(hass, meter, "12.00", "A")
    _poll(hass, freezer, ids, 5.0)
    readings = Readings()
    readings.hass = hass  # type: ignore[attr-defined]
    readings._cadence = ReportCadence()  # type: ignore[attr-defined]
    heartbeats = [ids["grid_voltage_l1"], ids["grid_voltage_l2"], ids["grid_voltage_l3"]]

    def observe() -> None:
        for entity_id in (meter, *heartbeats):
            state = hass.states.get(entity_id)
            readings._cadence.observe(entity_id, state.last_reported)

    def look(own_w: float, *, with_heartbeat: bool) -> MeterLook:
        changed, reports = readings.reading_instants([meter])
        if not with_heartbeat:
            reports = {meter: readings._cadence.reports(meter)}
        return MeterLook(changed_at=changed, reports=reports, own_w=own_w, own_shape="car")

    for with_heartbeat in (False, True):
        watch = MeterFreezeWatch()
        observe()
        watch.observe(dt_util.utcnow(), look(0.0, with_heartbeat=with_heartbeat))
        frozen = False
        for _ in range(12):
            _poll(hass, freezer, ids, 5.0)
            observe()
            frozen = watch.observe(dt_util.utcnow(), look(3000.0, with_heartbeat=with_heartbeat))
        assert frozen is with_heartbeat
        # Still kept current by the heartbeat: only the frozen rule takes it away.
        assert report_age_s(hass, hass.states.get(meter)) == 0.0
    assert dt_util.utcnow() - hass.states.get(meter).last_updated >= timedelta(seconds=60)


def _release(monkeypatch, version: str | None) -> None:
    """The EcoFlow integration loaded at `version` (`None`: not loaded, its version cannot be read)."""
    from custom_components.spotnav.site import steady_reading  # noqa: PLC0415

    monkeypatch.setattr(
        steady_reading, "_integration_version", lambda hass, domain: version if domain == EF else None
    )


async def test_ecoflow_2_14_2_keeps_a_steady_reading_current_on_its_heartbeat(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    _release(monkeypatch, "2.14.2")
    ids = _plant(hass)
    assert heartbeat_entity_ids(hass, ids["battery_power"])
    _set(hass, ids["battery_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 0.0


async def test_ecoflow_2_14_3_writes_on_every_poll_and_needs_no_heartbeat(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    for version in ("2.14.3", "2.14.3b1", "2.14.3-beta.1"):
        _release(monkeypatch, version)
        ids = _plant(hass, suffix=version)
        assert heartbeat_entity_ids(hass, ids["battery_power"]) == ()
        assert heartbeat_entity_ids(hass, ids["grid_current_l1"]) == ()
        _set(hass, ids["battery_power"], "0", "W")
        _poll(hass, freezer, ids, 180.0)
        # The reading ages on its own reports: here the integration did not write it, so it is stale.
        age = report_age_s(hass, hass.states.get(ids["battery_power"]))
        assert age is not None and age >= 175.0
        assert steady_readings(hass, [ids["battery_power"]]) == {}


async def test_an_ecoflow_release_that_cannot_be_read_keeps_the_heartbeat(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    for version in (None, "dev"):
        _release(monkeypatch, version)
        ids = _plant(hass, suffix=str(version))
        assert heartbeat_entity_ids(hass, ids["battery_power"])
        _set(hass, ids["battery_power"], "0", "W")
        _poll(hass, freezer, ids, 180.0)
        assert report_age_s(hass, hass.states.get(ids["battery_power"])) == 0.0


async def test_ecoflow_2_14_3_has_no_night_rule_either(hass: HomeAssistant, freezer, monkeypatch) -> None:
    # From 2.14.3 the integration writes every poll: no heartbeat at all, so a solar power it stopped writing ages as
    # any reading, at night too.
    _release(monkeypatch, "2.14.3")
    _home(hass)
    freezer.move_to(NIGHT)
    ids = _plant(hass)
    plant = _house_and_sun(hass, ids)
    assert heartbeat_entity_ids(hass, plant["solar_power"]) == ()
    _set(hass, plant["solar_power"], "0", "W")
    _poll(hass, freezer, ids, 180.0)
    assert report_age_s(hass, hass.states.get(plant["solar_power"])) >= 175.0
