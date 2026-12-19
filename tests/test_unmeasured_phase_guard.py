"""A site on 230 V between phases whose meter does not measure one line (a two-element meter on a network without
neutral: L2 read as 0 V and 0 A though it carries current): its measurement is unusable (load balancing held as for a
lost meter), one Repairs issue names the line and what showed it, and both go once the line reads live again
(`site/site_capacity_controller/unmeasured_phase.py`). A site on 400 V, or a line that is idle while nothing loads it,
is never held."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.spotnav.const import CONF_VOLTAGE_BETWEEN_PHASES_V, DOMAIN
from custom_components.spotnav.site.measurement_problem import UNHEALTHY_STATES, measurement_problem
from custom_components.spotnav.site.site_capacity import (
    PHASES,
    REASON_INVALID,
    REASON_UNMEASURED_PHASE,
    DirectPhaseMeasurement,
    PhaseValue,
    SiteCalculationConfig,
    calculate_site_capacity,
)
from custom_components.spotnav.site.site_capacity_controller.unmeasured_phase import (
    CONFIRM_S,
    RELEASE_S,
    current_sign,
    unmeasured_issue_id,
    voltage_sign,
)

from .helpers import make_site_entry, set_current_sensor
from .test_single_phase_site import _gx_site, _gx_states
from .world import controller_of

_IT = {CONF_VOLTAGE_BETWEEN_PHASES_V: 230}
# A two-element meter: L1 and L3 read against L2, L2 as 0 V and 0 W.
_ARON = {"l1": ("231", "3000"), "l2": ("0", "0"), "l3": ("229", "3000")}
_LIVE = {"l1": ("231", "3000"), "l2": ("230", "1500"), "l3": ("229", "3000")}
_CAR_SOURCE = {"kind": "separate_entities", "entity_ids": {phase: f"sensor.car_{phase.lower()}" for phase in PHASES}}


def _issue(hass: HomeAssistant, entry_id: str) -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, unmeasured_issue_id(entry_id))


def _recompute(site: Any) -> None:
    site._recompute(schedule_apply=False)  # noqa: SLF001


def test_the_signs() -> None:
    assert voltage_sign({"L1": 231.0, "L2": 0.0, "L3": 229.0}) == "L2"
    assert voltage_sign({"L1": 231.0, "L2": 230.0, "L3": 229.0}) is None
    assert voltage_sign({"L1": 231.0, "L2": 0.0, "L3": None}) is None  # unknown is no sign
    assert voltage_sign({"L1": 231.0, "L2": 0.0, "L3": 0.0}) is None  # two lines out: a supply fault, not this
    assert current_sign({"L1": 16.0, "L2": 0.0, "L3": 16.0}) == "L2"
    assert current_sign({"L1": 16.0, "L2": 0.3, "L3": 16.0}) == "L2"
    assert current_sign({"L1": 16.0, "L2": 0.6, "L3": 16.0}) is None
    assert current_sign({"L1": 16.0, "L2": 0.0, "L3": 0.0}) is None
    assert current_sign({"L1": 16.0, "L2": 0.0, "L3": None}) is None


def test_an_unmeasured_line_makes_the_measurement_unusable() -> None:
    value = PhaseValue(10.0, 1.0, report_age_s=1.0)
    config = SiteCalculationConfig(
        main_fuse_a=25.0,
        safety_margin_a=1.0,
        measurement_mode="direct_phase_current",
        max_age_s=120.0,
        direct=DirectPhaseMeasurement(value, PhaseValue(0.0, 1.0, report_age_s=1.0), value),
        unmeasured_phase=True,
    )
    result = calculate_site_capacity(config, [])
    assert (result.state, result.reason) == ("invalid_measurements", REASON_UNMEASURED_PHASE)
    assert all(margin is None for margin in result.measured_margin_a.values())
    assert result.state in UNHEALTHY_STATES
    assert measurement_problem(result, {}) is None  # its own issue says what it is


async def test_a_derived_it_site_reading_0_v_on_one_line_is_held_and_says_so(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    site, clock = await _gx_site(hass, _ARON, extra_data=_IT)
    _recompute(site)
    assert (site.result.state, site.result.reason) == ("invalid_measurements", REASON_UNMEASURED_PHASE)
    issue = _issue(hass, site.entry_id)
    assert issue is not None and issue.translation_key == "unmeasured_phase"
    assert issue.translation_placeholders["phase"] == "L2"
    assert issue.translation_placeholders["entity"] == "sensor.gx_l2_voltage"
    for _ in range(5):
        clock["now"] += 30
        _recompute(site)
    warned = [record for record in caplog.records if "is not measured" in record.getMessage()]
    assert len(warned) == 1 and warned[0].levelname == "WARNING"

    # L2 reads a voltage again: the hold ends only once no sign has been seen for the release time.
    _gx_states(hass, _LIVE)
    clock["now"] += RELEASE_S - 1
    _recompute(site)
    assert site.result.reason == REASON_UNMEASURED_PHASE
    clock["now"] += 2
    _recompute(site)
    assert site.result.state == "observing"
    assert _issue(hass, site.entry_id) is None


async def test_the_same_readings_on_400_v_are_judged_as_before(hass: HomeAssistant) -> None:
    """0 V on a 400 V site is a voltage that cannot be used, as it always was: no new reason, no issue."""
    site, _clock = await _gx_site(hass, _ARON)
    _recompute(site)
    assert (site.result.state, site.result.reason) == ("invalid_measurements", REASON_INVALID)
    assert _issue(hass, site.entry_id) is None


def _direct_site_states(hass: HomeAssistant, site_a: tuple[float, float, float], car_a: tuple[float, float, float]) -> None:
    for phase, amps in zip(("l1", "l2", "l3"), site_a, strict=True):
        set_current_sensor(hass, f"sensor.site_{phase}", amps)
    for phase, amps in zip(("l1", "l2", "l3"), car_a, strict=True):
        set_current_sensor(hass, f"sensor.car_{phase}", amps)


async def _direct_site(hass: HomeAssistant, *, it: bool):
    _direct_site_states(hass, (2.0, 2.0, 2.0), (0.0, 0.0, 0.0))
    entry = make_site_entry(
        hass, entry_id="site", main_fuse_a=25.0, charger_entry_ids=["car"],
        phase_wiring={"car": {"phases": 3, "phase": None, "measured_current_source": _CAR_SOURCE}},
        extra_data=_IT if it else None,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    site = controller_of(hass, entry.entry_id)
    clock = {"now": 1000.0}
    site._yield_now = lambda: clock["now"]  # noqa: SLF001
    return site, clock


async def test_a_three_phase_charge_shows_a_line_the_meter_reads_as_nothing(hass: HomeAssistant) -> None:
    site, clock = await _direct_site(hass, it=True)
    _recompute(site)
    assert site.result.state == "observing"
    # The car draws 16 A on all three lines; the meter reads 16 / 0 / 16 A.
    _direct_site_states(hass, (16.0, 0.0, 16.0), (16.0, 16.0, 16.0))
    _recompute(site)
    assert site.result.state == "observing"  # a moment is no sign
    clock["now"] += CONFIRM_S - 1
    _recompute(site)
    assert site.result.state == "observing"
    clock["now"] += 2
    _recompute(site)
    assert (site.result.state, site.result.reason) == ("invalid_measurements", REASON_UNMEASURED_PHASE)
    issue = _issue(hass, site.entry_id)
    assert issue is not None and issue.translation_key == "unmeasured_phase_charger"
    assert issue.translation_placeholders == {"site": "Site", "phase": "L2", "charger": "car"}

    # The charge ends: no sign now, but L2 never read live, so the hold stays however long.
    _direct_site_states(hass, (2.0, 0.0, 2.0), (0.0, 0.0, 0.0))
    clock["now"] += 10 * RELEASE_S
    _recompute(site)
    assert site.result.reason == REASON_UNMEASURED_PHASE

    # L2 reads a current: the hold ends once no sign has been seen for the release time (long past here).
    _direct_site_states(hass, (2.0, 3.0, 2.0), (0.0, 0.0, 0.0))
    _recompute(site)
    assert site.result.state == "observing"
    assert _issue(hass, site.entry_id) is None


async def test_a_sign_that_breaks_starts_its_wait_again(hass: HomeAssistant) -> None:
    site, clock = await _direct_site(hass, it=True)
    _direct_site_states(hass, (16.0, 0.0, 16.0), (16.0, 16.0, 16.0))
    _recompute(site)
    clock["now"] += CONFIRM_S - 10
    _direct_site_states(hass, (16.0, 2.0, 16.0), (16.0, 16.0, 16.0))
    _recompute(site)
    _direct_site_states(hass, (16.0, 0.0, 16.0), (16.0, 16.0, 16.0))
    clock["now"] += 20
    _recompute(site)
    assert site.result.state == "observing"
    clock["now"] += CONFIRM_S
    _recompute(site)
    assert site.result.reason == REASON_UNMEASURED_PHASE


async def test_a_normal_400_v_site_with_the_same_readings_is_never_held(hass: HomeAssistant) -> None:
    site, clock = await _direct_site(hass, it=False)
    _direct_site_states(hass, (16.0, 0.0, 16.0), (16.0, 16.0, 16.0))
    for _ in range(10):
        clock["now"] += CONFIRM_S
        _recompute(site)
        assert site.result.state == "observing"
    assert _issue(hass, site.entry_id) is None


async def test_an_idle_line_with_no_charger_on_it_is_no_sign(hass: HomeAssistant) -> None:
    """On 230 V a load between L1 and L3 alone leaves L2 at 0 A for real: never held without a three-phase draw."""
    site, clock = await _direct_site(hass, it=True)
    _direct_site_states(hass, (10.0, 0.0, 10.0), (0.0, 0.0, 0.0))
    for _ in range(10):
        clock["now"] += CONFIRM_S
        _recompute(site)
        assert site.result.state == "observing"
    # A three-phase charge read on every line of the meter: no sign either.
    _direct_site_states(hass, (16.0, 15.0, 16.0), (16.0, 16.0, 16.0))
    for _ in range(3):
        clock["now"] += CONFIRM_S
        _recompute(site)
        assert site.result.state == "observing"
    assert _issue(hass, site.entry_id) is None
