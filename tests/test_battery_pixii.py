"""Pixii Home, read only, through the community `pixiihome_controller` (lemehavit/pixiihome-controller-hacs `655328c`,
0.5.36, beta): unique ids `<gateway serial>_<key>`, the level `raw_soc`, the charge-positive `battery_power`, and the
integration's own controllers and the gateway's running service as the mode. The integration is itself a controller
with a price optimiser, so its being set up marks the battery as run by someone else.

The registry is the fixture `pixii` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import PIXII, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for, outside_integrations

from tests.test_battery_facts import _facts
from tests.test_site_detection import Registry

SERIAL = "PX2405A0123"
GW = "pixii_gateway_px2405a0123"


def test_the_route_is_read_only() -> None:
    assert adapter_for("pixiihome_controller", "Pixii") is PIXII
    assert all(control.brand != "pixii" for control in commands.CONTROLS)
    assert PIXII.hold is None and PIXII.grid_charge is None and PIXII.reserves == ()


def test_the_level_is_the_batterys_own_and_the_size_and_ratings_are_learnt() -> None:
    facts = _facts("pixii")

    assert facts.brand == "pixii"
    # The native level, not the usable window's (52 %, calculated from limits that may change).
    assert facts.soc_pct == 58.0 and facts.sources["soc"] == f"sensor.{GW}_raw_battery_soc"
    # `stored_energy` is what is stored now, not the size.
    assert facts.capacity_kwh is None
    assert facts.rated_charge_kw is None and facts.rated_discharge_kw is None


def test_with_every_controller_off_and_the_gateway_idle_the_battery_is_free() -> None:
    facts = _facts("pixii")

    assert facts.management.state == "free"
    assert facts.management.settings["running service"] == "Idle"


@pytest.mark.parametrize(
    ("entity_id", "state", "reason"),
    [
        (f"switch.price_optimization_px2405a0123_automatic_price_optimization", "on", "price optimization:on"),
        (f"switch.{GW}_production_control_authority", "on", "production-control authority:on"),
        (f"switch.adaptive_peak_shaving_px2405a0123_adaptive_peak_shaving", "on", "adaptive peak shaving:on"),
        (f"sensor.{GW}_current_service", "Target SoC", "running service:Target SoC"),
        (f"sensor.{GW}_current_service", "Frequency Regulation FCR-N", "running service:Frequency Regulation FCR-N"),
    ],
)
def test_a_controller_of_the_integrations_or_a_service_of_the_gateways_runs_it(
    entity_id: str, state: str, reason: str
) -> None:
    facts = _facts("pixii", **{entity_id: {"state": state}})

    assert facts.management.state == "self_managed"
    assert facts.management.reason == reason


def test_without_the_running_service_the_mode_is_unknown() -> None:
    facts = _facts("pixii", **{f"sensor.{GW}_current_service": {"state": "unavailable"}})

    assert facts.management.state == "unknown"


def test_the_battery_power_is_charge_positive() -> None:
    r = Registry()
    r.device("gw", model="Gateway", manufacturer="Pixii", entry="px")
    for key in ("battery_power", "meter_power", "building_power"):
        r.add("pixiihome_controller", f"{GW}_{key}", f"{SERIAL}_{key}", device_class="power", unit="W", device="gw",
              entry="px")

    [battery] = r.detect().batteries

    assert battery.entity_id == f"sensor.{GW}_battery_power"
    assert battery.inverted is False and battery.discharge_entity_id is None


def test_the_integration_is_an_outside_controller_and_its_row_names_its_platform() -> None:
    row = coexistence_for(brand="pixii")
    assert row is not None and coexistence_for(platform="pixiihome_controller") is row
    assert row.platforms == ("pixiihome_controller",) and "price optimiser" in row.own_optimiser
    assert [found.strength for found in outside_integrations({"pixiihome_controller"})] == ["runs"]
