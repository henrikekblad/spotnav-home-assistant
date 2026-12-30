"""A charger with no status sensor whose charge control is unavailable ends its session when it reads idle.

Such a charger is seen charging by its control alone; a Zaptec stored without its status sensor loses its switch when no
command is valid, and the session then stayed open for hours (`recorder.UNREADABLE_CLOSE_S`). Its own measured current
or power read idle is the charge seen stopped (`sessions/inputs.charging_observation`). A Zaptec read by its status
sensor is judged by that alone, `connected_requesting` with the switch unavailable included.
"""

from __future__ import annotations

from types import SimpleNamespace

from homeassistant.const import ATTR_RESTORED, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav.execution.charger_entities import charge_control_problem
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.sessions.inputs import charging_observation

from .charger_helpers import adapter_for
from .charger_shapes import AMPS, register_shape, SHAPES

SWITCH = "switch.zaptec_charger_operation_mode"
STATUS = "sensor.zaptec_charger_operation_mode"
CURRENTS = ("sensor.zaptec_current_phase1", "sensor.zaptec_current_phase2", "sensor.zaptec_current_phase3")


async def _zaptec(hass: HomeAssistant, *, status: bool):  # noqa: ANN202 - ChargerAdapter
    register_shape(hass, SHAPES["zaptec"])
    control = er.async_get(hass).async_get(SWITCH)
    assert control is not None and control.device_id is not None
    found = detect_charger(hass, control.device_id)
    assert found is not None
    if not status:
        found.charging_state = None
    return adapter_for(hass, found)


def _controller(adapter, *, power: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(adapter=adapter, own_power_entity_id=power, power_entity_id=None)


def _currents(hass: HomeAssistant, value: str) -> None:
    for entity_id in CURRENTS:
        hass.states.async_set(entity_id, value, AMPS)


async def test_an_unavailable_control_and_idle_currents_end_the_charge(hass: HomeAssistant) -> None:
    adapter = await _zaptec(hass, status=False)
    assert not adapter.status_entity_id
    hass.states.async_set(SWITCH, "on")
    _currents(hass, "10")
    # The control says it: charging.
    assert charging_observation(hass, _controller(adapter)) is True
    hass.states.async_set(SWITCH, STATE_UNAVAILABLE)
    # Unavailable while the charger still draws: nothing to say.
    assert charging_observation(hass, _controller(adapter)) is None
    _currents(hass, "0")
    assert charging_observation(hass, _controller(adapter)) is False
    # A current that cannot be read says nothing.
    hass.states.async_set(CURRENTS[1], STATE_UNAVAILABLE)
    assert charging_observation(hass, _controller(adapter)) is None


async def test_a_control_not_loaded_yet_says_nothing(hass: HomeAssistant) -> None:
    adapter = await _zaptec(hass, status=False)
    _currents(hass, "0")
    hass.states.async_set(SWITCH, STATE_UNAVAILABLE, {ATTR_RESTORED: True})
    assert charging_observation(hass, _controller(adapter)) is None


async def test_without_current_sensors_an_idle_power_ends_the_charge(hass: HomeAssistant) -> None:
    adapter = await _zaptec(hass, status=False)
    adapter.current_entity_ids = ()
    hass.states.async_set(SWITCH, STATE_UNAVAILABLE)
    hass.states.async_set("sensor.plug_power", "20", {"unit_of_measurement": "W", "device_class": "power"})
    assert charging_observation(hass, _controller(adapter, power="sensor.plug_power")) is False
    hass.states.async_set("sensor.plug_power", "3500", {"unit_of_measurement": "W", "device_class": "power"})
    assert charging_observation(hass, _controller(adapter, power="sensor.plug_power")) is None
    # Neither a current nor a power: nothing to say.
    assert charging_observation(hass, _controller(adapter)) is None


async def test_a_status_sensor_alone_says_it_requesting_with_the_switch_away_included(hass: HomeAssistant) -> None:
    adapter = await _zaptec(hass, status=True)
    assert adapter.status_entity_id == STATUS
    hass.states.async_set(SWITCH, STATE_UNAVAILABLE)
    _currents(hass, "0")
    hass.states.async_set(STATUS, "connected_requesting")
    # Not charging: the session ends as any stopped charge does.
    assert charging_observation(hass, _controller(adapter)) is False
    # A car that asks for a charge is no rest: the switch away then is still the charge-control fault, once it has
    # lasted (`CONTROL_UNAVAILABLE_S`).
    assert adapter.control_at_rest() is False
    hass.states.async_set(STATUS, "connected_finished")
    assert adapter.control_at_rest() is True
    assert charge_control_problem(hass, SWITCH, at_rest=True) is None
    hass.states.async_set(STATUS, STATE_UNAVAILABLE)
    # An unreadable status is no observation, never the control in its place.
    assert charging_observation(hass, _controller(adapter)) is None
