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


# ---- Home Assistant's country


async def _direct_site(hass: HomeAssistant) -> tuple[Any, dict[str, float]]:
    """A direct site (per-phase current, no voltage read anywhere)."""
    from .helpers import make_site_entry, set_current_sensor
    from .world import controller_of

    for phase in ("l1", "l2", "l3"):
        set_current_sensor(hass, f"sensor.dc_{phase}", 6.0)
    entry = make_site_entry(hass, entry_id="dc", main_fuse_a=100.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    site = controller_of(hass, entry.entry_id)
    clock = {"now": 1000.0}
    site._yield_now = lambda: clock["now"]  # noqa: SLF001
    return site, clock


@pytest.mark.parametrize("country", ["US", "CA", "MX", "JP", "TW", "PR", "us"])
async def test_a_split_phase_country_holds_a_site_that_reads_no_voltage(hass: HomeAssistant, country: str) -> None:
    hass.config.country = country
    site, _clock = await _direct_site(hass)
    _recompute(site)
    assert (site.result.state, site.result.reason) == ("invalid_measurements", REASON_SPLIT_PHASE)
    issue = _issue(hass, site.entry_id)
    assert issue is not None and issue.translation_key == "split_phase_not_supported_country"
    assert issue.translation_placeholders["country"] == country.upper()


@pytest.mark.parametrize("country", ["SE", None])
async def test_another_country_or_none_changes_nothing(hass: HomeAssistant, country: str | None) -> None:
    hass.config.country = country
    site, _clock = await _direct_site(hass)
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE and site.result.state not in UNHEALTHY_STATES
    assert _issue(hass, site.entry_id) is None


async def test_the_country_changed_back_clears_the_hold_and_the_issue_at_once(hass: HomeAssistant) -> None:
    hass.config.country = "US"
    site, clock = await _direct_site(hass)
    _recompute(site)
    assert site.result.reason == REASON_SPLIT_PHASE and _issue(hass, site.entry_id) is not None
    hass.config.country = "SE"
    clock["now"] += 30
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE and site.result.state not in UNHEALTHY_STATES
    assert _issue(hass, site.entry_id) is None


async def test_legs_reading_240_v_do_not_lift_the_country_s_hold(hass: HomeAssistant) -> None:
    """A split-phase pair reads 240 V between its legs, which a meter may report per leg: no proof of 230/400 V."""
    hass.config.country = "US"
    site, clock = await _gx_site(hass, {"l1": ("240", "1800"), "l2": ("241", "900"), "l3": ("239", "0")})
    _recompute(site)
    assert site.result.reason == REASON_SPLIT_PHASE
    clock["now"] += 2 * SPLIT_RELEASE_S
    _recompute(site)
    assert site.result.reason == REASON_SPLIT_PHASE
    assert _issue(hass, site.entry_id).translation_key == "split_phase_not_supported_country"


async def test_a_120_v_reading_names_the_sensor_and_the_country_takes_over_after_it(hass: HomeAssistant) -> None:
    hass.config.country = "US"
    site, clock = await _gx_site(hass, _SPLIT)
    _recompute(site)
    assert _issue(hass, site.entry_id).translation_key == "split_phase_not_supported"
    _gx_states(hass, {"l1": ("240", "1800"), "l2": ("241", "900"), "l3": ("239", "0")})
    clock["now"] += SPLIT_RELEASE_S + 1
    _recompute(site)
    assert site.result.reason == REASON_SPLIT_PHASE
    assert _issue(hass, site.entry_id).translation_key == "split_phase_not_supported_country"


# ---- the voltage hint only where 120 V legs can mean split-phase


async def test_133_v_legs_on_a_230_v_it_site_are_never_split_phase(hass: HomeAssistant) -> None:
    """An IT network (230 V between phases) reads about 133 V from each phase to earth: no split-phase hold."""
    from custom_components.spotnav.const import CONF_VOLTAGE_BETWEEN_PHASES_V

    site, clock = await _gx_site(
        hass, {"l1": ("133", "1800"), "l2": ("133", "900"), "l3": ("133", "400")},
        extra_data={CONF_VOLTAGE_BETWEEN_PHASES_V: 230},
    )
    for _ in range(3):
        clock["now"] += 30
        _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE and site.result.state not in UNHEALTHY_STATES
    assert _issue(hass, site.entry_id) is None


async def test_133_v_legs_in_an_it_network_country_are_never_split_phase(hass: HomeAssistant) -> None:
    hass.config.country = "NO"
    site, clock = await _gx_site(hass, {"l1": ("133", "1800"), "l2": ("133", "900"), "l3": ("133", "400")})
    clock["now"] += 30
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE
    assert _issue(hass, site.entry_id) is None


async def test_a_lost_phase_beside_230_v_legs_is_no_split_phase(hass: HomeAssistant) -> None:
    """230/230/115 V is a phase lost or a meter's fault on a 230/400 V site, not a split-phase supply (which reads
    about 120/120 V and no third leg)."""
    site, clock = await _gx_site(hass, {"l1": ("230", "1800"), "l2": ("230", "900"), "l3": ("115", "0")})
    clock["now"] += 30
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE
    assert _issue(hass, site.entry_id) is None


def test_a_120_v_leg_is_split_phase_only_with_no_other_leg_at_200_v_or_more() -> None:
    assert reads_split_phase({"L1": 120.0, "L2": 121.0, "L3": None}) == "L1"
    assert reads_split_phase({"L1": 230.0, "L2": 230.0, "L3": 115.0}) is None
    assert reads_split_phase({"L1": 115.0, "L2": 199.0}) == "L1"


@pytest.mark.parametrize("entry", [{"main_fuse_a": None}, {"measurement_mode": "none"}])
async def test_a_site_that_does_not_load_balance_gets_no_country_hold_or_issue(
    hass: HomeAssistant, entry: dict[str, Any]
) -> None:
    from .helpers import make_site_entry, set_current_sensor
    from .world import controller_of

    hass.config.country = "US"
    for phase in ("l1", "l2", "l3"):
        set_current_sensor(hass, f"sensor.nb_{phase}", 6.0)
    site_entry = make_site_entry(hass, entry_id="nb", **{"main_fuse_a": 100.0, **entry})
    assert await hass.config_entries.async_setup(site_entry.entry_id)
    await hass.async_block_till_done()
    site = controller_of(hass, site_entry.entry_id)
    _recompute(site)
    assert site.result.reason != REASON_SPLIT_PHASE
    assert site._split_country is None  # noqa: SLF001 - no hold counted
    assert _issue(hass, site.entry_id) is None
