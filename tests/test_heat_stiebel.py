"""Stiebel Eltron through its ISG (`stiebel_eltron_isg`, pail23/stiebel_eltron_isg_component `a137ca3`): its SG Ready
inputs offered as SpotNav's SG Ready path, input 2 (the block) as contact A and input 1 (the raise) as B, by a community
Stiebel template; the card marks the path untested on this integration."""

from __future__ import annotations

from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav.heat import paths
from custom_components.spotnav.heat.config import PATH_SG_READY
from custom_components.spotnav.heat.control import HeatControl
from custom_components.spotnav.heat.facts import CapabilityStatus, HeatPumpFacts, find_heat_pumps

from tests.test_heat_facts import _entities

ACTIVE = "switch.wpm_sg_ready_active"
INPUT_1 = "switch.wpm_sg_ready_input_1"
INPUT_2 = "switch.wpm_sg_ready_input_2"


def _pump(*, drop: tuple[str, ...] = ()) -> HeatPumpFacts:
    [pump] = find_heat_pumps([entity for entity in _entities("stiebel_isg") if entity.entity_id not in drop])
    return pump


def test_the_inputs_are_offered_as_the_sg_ready_path_with_input_2_blocking() -> None:
    assert paths.detected_paths(_pump()) == [{"path": PATH_SG_READY, "control_entity": INPUT_2, "control_entity_b": INPUT_1}]


def test_the_activation_switch_is_never_a_contact() -> None:
    offered = paths.detected_paths(_pump())[0]

    assert ACTIVE not in (offered["control_entity"], offered["control_entity_b"])
    # Without it the inputs still are offered: the person turns it on, and a closing without it fails the check.
    assert paths.detected_paths(_pump(drop=(ACTIVE,))) == paths.detected_paths(_pump())


def test_a_missing_input_offers_no_path() -> None:
    assert paths.detected_paths(_pump(drop=(INPUT_1,))) == []
    assert paths.detected_paths(_pump(drop=(INPUT_2,))) == []


def test_only_a_brand_with_its_own_inputs_is_offered_them() -> None:
    def contact(entity_id: str, sg_contact: str) -> CapabilityStatus:
        return CapabilityStatus("sg_ready", entity_id, "switch", enabled=True, available=True, sg_contact=sg_contact)

    other = HeatPumpFacts("x", "ctc_bms", "A pump", "sensor.bt1", capabilities=(contact("switch.a", "a"), contact("switch.b", "b")))
    assert paths.detected_paths(other) == []
    cloud = HeatPumpFacts("x", "stiebel_isg", "A pump", "sensor.bt1", cloud=True, capabilities=other.capabilities)
    assert paths.detected_paths(cloud) == []


def test_two_of_an_input_offers_no_path() -> None:
    pump = _pump()
    doubled = HeatPumpFacts(
        pump.integration, pump.brand, pump.label, pump.anchor_entity_id,
        capabilities=(*pump.capabilities, CapabilityStatus("sg_ready", "switch.other", "switch", True, True, sg_contact="a")),
    )

    assert paths.detected_paths(doubled) == []


async def test_the_card_says_untested_for_the_isgs_switches(hass: HomeAssistant) -> None:
    registry = er.async_get(hass)
    stiebel = registry.async_get_or_create("switch", "stiebel_eltron_isg", "e_sg_ready_input_2", suggested_object_id="wpm_in2")
    relay = registry.async_get_or_create("switch", "shelly", "abc-relay-0", suggested_object_id="relay")
    host = SimpleNamespace(hass=hass)

    assert HeatControl._untested_platform(host, stiebel.entity_id) is True  # type: ignore[arg-type]
    assert HeatControl._untested_platform(host, relay.entity_id) is False  # type: ignore[arg-type]
    assert HeatControl._untested_platform(host, None) is False  # type: ignore[arg-type]
