"""A site whose legs read 120 V (North American split-phase), which SpotNav does not model yet: its measurement is
unusable (load balancing held as for a lost meter, nothing from the grid for the battery or the loads), one Repairs
issue says so, and both go by themselves once no leg has read 120 V for the release time
(`site/site_capacity_controller/split_phase.py`)."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.spotnav.const import DOMAIN
from custom_components.spotnav.site.measurement_problem import UNHEALTHY_STATES, measurement_problem
from custom_components.spotnav.site.site_capacity import (
    REASON_SPLIT_PHASE,
    DirectPhaseMeasurement,
    PhaseValue,
    SiteCalculationConfig,
    calculate_site_capacity,
)
from custom_components.spotnav.site.site_capacity_controller.split_phase import (
    SPLIT_RELEASE_S,
    reads_split_phase,
    split_phase_issue_id,
)

from .test_single_phase_site import _gx_site, _gx_states

_SPLIT = {"l1": ("120.4", "1800"), "l2": ("119.8", "900"), "l3": ("0", "0")}
_EUROPE = {"l1": ("231", "1800"), "l2": ("229", "900"), "l3": ("230", "400")}


def _issue(hass: HomeAssistant, entry_id: str) -> Any:
    return ir.async_get(hass).async_get_issue(DOMAIN, split_phase_issue_id(entry_id))


def _recompute(site: Any) -> None:
    site._recompute(schedule_apply=False)  # noqa: SLF001


def test_a_leg_reads_split_phase_between_100_and_135_v() -> None:
    assert reads_split_phase({"L1": 120.0, "L2": 0.0}) == "L1"
    assert reads_split_phase({"L1": 231.0, "L2": 240.0, "L3": None}) is None
    assert reads_split_phase({"L1": 99.0, "L2": 136.0}) is None


def test_a_split_phase_site_s_measurement_is_unusable() -> None:
    value = PhaseValue(10.0, 1.0, report_age_s=1.0)
    config = SiteCalculationConfig(
        main_fuse_a=100.0,
        safety_margin_a=2.0,
        measurement_mode="direct_phase_current",
        max_age_s=120.0,
        direct=DirectPhaseMeasurement(value, value, value),
        split_phase=True,
    )
    result = calculate_site_capacity(config, [])
    assert (result.state, result.reason) == ("invalid_measurements", REASON_SPLIT_PHASE)
    assert all(margin is None for margin in result.measured_margin_a.values())


async def test_legs_reading_120_v_hold_the_site_and_say_so_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    site, clock = await _gx_site(hass, _SPLIT)
    _recompute(site)
    assert (site.result.state, site.result.reason) == ("invalid_measurements", REASON_SPLIT_PHASE)
    assert site.result.state in UNHEALTHY_STATES  # the battery's and the loads' gates: nothing from the grid
    # Not shown as a phase without a value: the issue says what it is.
    assert measurement_problem(site.result, {}) is None
    issue = _issue(hass, site.entry_id)
    assert issue is not None and issue.translation_key == "split_phase_not_supported"
    assert issue.translation_placeholders["entity"] == "sensor.gx_l1_voltage"
    for _ in range(5):
        clock["now"] += 30
        _recompute(site)
    warned = [record for record in caplog.records if "120 V leg" in record.getMessage()]
    assert len(warned) == 1 and warned[0].levelname == "WARNING"
    assert site.result.reason == REASON_SPLIT_PHASE

    # The legs read 230 V again: held for the release time, then the site runs and the issue goes.
    _gx_states(hass, _EUROPE)
    clock["now"] += SPLIT_RELEASE_S - 1
    _recompute(site)
    assert site.result.reason == REASON_SPLIT_PHASE and _issue(hass, site.entry_id) is not None
    clock["now"] += 2
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE and site.result.state not in UNHEALTHY_STATES
    assert _issue(hass, site.entry_id) is None


async def test_a_230_v_site_is_never_held(hass: HomeAssistant) -> None:
    site, clock = await _gx_site(hass, _EUROPE)
    for _ in range(3):
        clock["now"] += 30
        _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE and site.result.state not in UNHEALTHY_STATES
    assert _issue(hass, site.entry_id) is None


async def test_an_issue_left_by_a_run_before_goes_at_the_first_judgement(hass: HomeAssistant) -> None:
    ir.async_create_issue(
        hass, DOMAIN, split_phase_issue_id("gx"), is_fixable=False, severity=ir.IssueSeverity.ERROR,
        translation_key="split_phase_not_supported", translation_placeholders={"site": "gx", "entity": "x"},
    )
    site, _clock = await _gx_site(hass, _EUROPE)
    _recompute(site)
    assert _issue(hass, site.entry_id) is None
