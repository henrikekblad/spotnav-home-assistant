"""A charge point with several connectors (a Charge Amps HALO's Type 2 and socket): the charger's own readings are its
control's connector's, at detection and for a charger stored before that was so (`execution/connector_currents.py`)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.const import (
    CONF_CHARGER_CURRENT_ENTITIES,
    CONF_CHARGER_ENTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_PHASE_WIRING,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    ENTRY_TYPE_SITE,
)
from custom_components.spotnav.execution.charger_entities import unique_id_scope
from custom_components.spotnav.execution.charger_profiles import profile_for
from custom_components.spotnav.execution.connector_currents import (
    async_move_to_own_connector,
    own_connector_currents,
)
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.site.charger_current_offer import own_current_sensors
from custom_components.spotnav.vehicles.discovery import discover_charger_current_sources

from .charger_helpers import detected_config
from .charger_shapes import _e, AMPS, ENERGY_KWH, NUMBER_A, register_shape, Shape

#: Connector 1 (Type 2) is driven; connector 2 (the socket) registers its current sensors first, so the first match on
#: the device is the socket's (SN-SEZV: control on connector_1, currents read from connector_2, 0 A through a charge).
TWO_CONNECTORS = Shape(
    "chargeamps",
    "HALO7",
    (
        _e("switch", "chargeamps_HALO7_1_enable", "enable", "on"),
        _e("number", "chargeamps_HALO7_1_max_current", "max_current", "16", NUMBER_A),
        _e("sensor", "chargeamps_HALO7_1_status", "status", "Charging"),
        _e("sensor", "chargeamps_HALO7_total_energy", "total_energy", "301.5", ENERGY_KWH),
        _e("sensor", "chargeamps_HALO7_2_l1_current", "l1_current", "0", AMPS),
        _e("sensor", "chargeamps_HALO7_2_l2_current", "l2_current", "0", AMPS),
        _e("sensor", "chargeamps_HALO7_2_l3_current", "l3_current", "0", AMPS),
        _e("sensor", "chargeamps_HALO7_1_l1_current", "l1_current", "10", AMPS),
        _e("sensor", "chargeamps_HALO7_1_l2_current", "l2_current", "10", AMPS),
        _e("sensor", "chargeamps_HALO7_1_l3_current", "l3_current", "10", AMPS),
    ),
    {},
)


def _uid(hass: HomeAssistant, entity_id: str) -> str:
    entry = er.async_get(hass).async_get(entity_id)
    assert entry is not None
    return entry.unique_id


def test_the_scope_is_the_control_unique_id_before_its_key() -> None:
    profile = profile_for("chargeamps")
    assert profile is not None
    assert unique_id_scope("chargeamps_HALO7_1_enable", profile) == "chargeamps_halo7_1_"
    assert unique_id_scope("chargeamps_HALO7_2_status", profile) == "chargeamps_halo7_2_"
    # A key that is the whole id, or no key of the profile at all, tells no connector.
    assert unique_id_scope("enable", profile) is None
    assert unique_id_scope("something_else", profile) is None


async def test_detection_reads_the_currents_of_the_controls_own_connector(hass: HomeAssistant) -> None:
    ids = register_shape(hass, TWO_CONNECTORS)
    found = detect_charger(hass, ids["device_id"])
    assert found is not None and found.charge_control is not None
    assert _uid(hass, found.charge_control) == "chargeamps_HALO7_1_enable"
    assert [_uid(hass, e) for e in found.current_entities] == [
        "chargeamps_HALO7_1_l1_current",
        "chargeamps_HALO7_1_l2_current",
        "chargeamps_HALO7_1_l3_current",
    ]
    # The charge point's own energy register, under no connector, is still found.
    assert found.energy_register is not None
    assert _uid(hass, found.energy_register) == "chargeamps_HALO7_total_energy"


async def test_the_sites_discovery_and_offer_read_the_controls_own_connector(hass: HomeAssistant) -> None:
    ids = register_shape(hass, TWO_CONNECTORS)
    found = detect_charger(hass, ids["device_id"])
    assert found is not None
    own = {_uid(hass, e) for e in found.current_entities}
    candidates = discover_charger_current_sources(
        hass, charger_device_id=ids["device_id"], charge_control=found.charge_control
    )
    profile_candidates = [c for c in candidates if c.mapping.kind == "separate_entities"]
    assert profile_candidates
    assert {_uid(hass, e) for e in profile_candidates[0].mapping.entity_ids.values()} == own
    offer = own_current_sensors(hass, ids["device_id"], charge_control=found.charge_control)
    assert offer is not None
    assert {_uid(hass, e) for e in offer.entity_ids} == own


async def _stored_on_the_socket(hass: HomeAssistant) -> tuple[MockConfigEntry, MockConfigEntry, list[str], list[str]]:
    """A charger detected before the fix: its entry and its site read the socket's currents."""
    ids = register_shape(hass, TWO_CONNECTORS)
    found = detect_charger(hass, ids["device_id"])
    assert found is not None
    own = list(found.current_entities)
    registry = er.async_get(hass)
    socket = [
        registry.async_get_entity_id("sensor", "chargeamps", f"chargeamps_HALO7_2_{key}")
        for key in ("l1_current", "l2_current", "l3_current")
    ]
    assert all(socket)
    data = {CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER, "webhook_id": "hook", **detected_config(found)}
    data[CONF_CHARGER_CURRENT_ENTITIES] = list(socket)
    charger = MockConfigEntry(domain=DOMAIN, entry_id="halo", title="HALO", data=data)
    charger.add_to_hass(hass)
    site = MockConfigEntry(
        domain=DOMAIN,
        entry_id="site",
        title="Site",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_SITE,
            CONF_CHARGER_ENTRY_IDS: ["halo"],
            CONF_PHASE_WIRING: {
                "halo": {
                    "phases": 3,
                    "phase": None,
                    CONF_MEASURED_CURRENT_SOURCE: {
                        "kind": "separate_entities",
                        "entity_ids": dict(zip(("L1", "L2", "L3"), socket)),
                    },
                }
            },
        },
    )
    site.add_to_hass(hass)
    return charger, site, [s for s in socket if s], own


async def test_a_charger_stored_with_the_other_connectors_currents_moves_to_its_own(hass: HomeAssistant) -> None:
    charger, site, socket, own = await _stored_on_the_socket(hass)
    assert own_connector_currents(hass, dict(charger.data)) == dict(zip(socket, own))
    assert async_move_to_own_connector(hass, charger) is True
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == own
    source = site.data[CONF_PHASE_WIRING]["halo"][CONF_MEASURED_CURRENT_SOURCE]
    assert source["entity_ids"] == dict(zip(("L1", "L2", "L3"), own))
    assert site.data[CONF_PHASE_WIRING]["halo"]["phases"] == 3
    # Once moved, nothing more to do.
    assert async_move_to_own_connector(hass, charger) is False


async def test_a_site_source_a_person_chose_is_kept(hass: HomeAssistant) -> None:
    charger, site, _socket, own = await _stored_on_the_socket(hass)
    chosen = {"kind": "separate_entities", "entity_ids": {"L1": "sensor.my_clamp_l1", "L2": "sensor.my_clamp_l2", "L3": "sensor.my_clamp_l3"}}
    hass.config_entries.async_update_entry(
        site, data={**site.data, CONF_PHASE_WIRING: {"halo": {"phases": 3, CONF_MEASURED_CURRENT_SOURCE: chosen}}}
    )
    assert async_move_to_own_connector(hass, charger) is True
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == own
    assert site.data[CONF_PHASE_WIRING]["halo"][CONF_MEASURED_CURRENT_SOURCE] == chosen


async def test_currents_a_person_chose_or_the_controls_own_are_left_alone(hass: HomeAssistant) -> None:
    charger, _site, socket, own = await _stored_on_the_socket(hass)
    # Already the control's own connector.
    assert own_connector_currents(hass, {**charger.data, CONF_CHARGER_CURRENT_ENTITIES: own}) is None
    # One sensor of another device (a person's clamp) among them.
    mixed = [socket[0], socket[1], "sensor.my_clamp_l3"]
    assert own_connector_currents(hass, {**charger.data, CONF_CHARGER_CURRENT_ENTITIES: mixed}) is None
    # A charger set up from plain entities is never touched.
    assert own_connector_currents(hass, {**charger.data, "mode": "entities"}) is None


#: The socket (connector 2) registers all its entities, its enable switch included, before the Type 2 cable.
SOCKET_FIRST = Shape(
    "chargeamps",
    "HALO8",
    (
        _e("switch", "chargeamps_HALO8_2_enable", "enable", "off"),
        _e("number", "chargeamps_HALO8_2_max_current", "max_current", "10", NUMBER_A),
        _e("sensor", "chargeamps_HALO8_2_status", "status", "Available"),
        _e("sensor", "chargeamps_HALO8_2_l1_current", "l1_current", "0", AMPS),
        _e("sensor", "chargeamps_HALO8_2_l2_current", "l2_current", "0", AMPS),
        _e("sensor", "chargeamps_HALO8_2_l3_current", "l3_current", "0", AMPS),
        _e("switch", "chargeamps_HALO8_1_enable", "enable", "on"),
        _e("number", "chargeamps_HALO8_1_max_current", "max_current", "16", NUMBER_A),
        _e("sensor", "chargeamps_HALO8_1_status", "status", "Charging"),
        _e("sensor", "chargeamps_HALO8_1_l1_current", "l1_current", "10", AMPS),
        _e("sensor", "chargeamps_HALO8_1_l2_current", "l2_current", "10", AMPS),
        _e("sensor", "chargeamps_HALO8_1_l3_current", "l3_current", "10", AMPS),
    ),
    {},
)


async def test_detection_suggests_connector_one_whatever_registered_first(hass: HomeAssistant) -> None:
    ids = register_shape(hass, SOCKET_FIRST)
    found = detect_charger(hass, ids["device_id"])
    assert found is not None and found.charge_control is not None
    assert _uid(hass, found.charge_control) == "chargeamps_HALO8_1_enable"
    assert found.current_limit is not None and _uid(hass, found.current_limit) == "chargeamps_HALO8_1_max_current"
    assert found.charging_state is not None
    assert _uid(hass, found.charging_state["entity_id"]) == "chargeamps_HALO8_1_status"
    assert [_uid(hass, e) for e in found.current_entities] == [
        "chargeamps_HALO8_1_l1_current",
        "chargeamps_HALO8_1_l2_current",
        "chargeamps_HALO8_1_l3_current",
    ]


def test_a_connector_number_is_read_only_from_a_numbered_scope() -> None:
    from custom_components.spotnav.execution.charger_entities import connector_number

    profile = profile_for("chargeamps")
    assert profile is not None
    assert connector_number("chargeamps_HALO8_1_enable", profile) == 1
    assert connector_number("chargeamps_HALO8_2_enable", profile) == 2
    assert connector_number("chargeamps_HALO8_enable", profile) is None


async def test_a_disabled_own_connector_sensor_leaves_the_stored_ones(hass: HomeAssistant) -> None:
    charger, _site, _socket, own = await _stored_on_the_socket(hass)
    er.async_get(hass).async_update_entity(own[1], disabled_by=er.RegistryEntryDisabler.USER)
    assert own_connector_currents(hass, dict(charger.data)) is None


async def test_a_loaded_site_is_reloaded_to_read_the_moved_sensors(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntryState

    charger, site, _socket, _own = await _stored_on_the_socket(hass)
    site.mock_state(hass, ConfigEntryState.LOADED)
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        assert async_move_to_own_connector(hass, charger) is True
        await hass.async_block_till_done()
    reload.assert_called_once_with(site.entry_id)


async def test_a_site_still_setting_up_is_reloaded_to_read_the_moved_sensors(hass: HomeAssistant) -> None:
    """At HA start the charger's setup can run while the site's own is in progress (SN-SEZV): reload it once."""
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntryState

    charger, site, _socket, _own = await _stored_on_the_socket(hass)
    site.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
        assert async_move_to_own_connector(hass, charger) is True
        await hass.async_block_till_done()
        reload.assert_called_once_with(site.entry_id)
        # Once moved, a second setup of the charger finds nothing to move and does not reload again.
        site.mock_state(hass, ConfigEntryState.LOADED)
        assert async_move_to_own_connector(hass, charger) is False
        await hass.async_block_till_done()
    reload.assert_called_once_with(site.entry_id)


async def test_a_site_not_loaded_yet_is_not_reloaded(hass: HomeAssistant) -> None:
    """A site that has not set up reads the moved sensors when it does."""
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntryState

    charger, site, _socket, own = await _stored_on_the_socket(hass)
    for state in (ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_RETRY, ConfigEntryState.SETUP_ERROR):
        site.mock_state(hass, state)
        hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_CURRENT_ENTITIES: _socket})
        source = site.data[CONF_PHASE_WIRING]["halo"][CONF_MEASURED_CURRENT_SOURCE]
        hass.config_entries.async_update_entry(
            site,
            data={
                **site.data,
                CONF_PHASE_WIRING: {
                    "halo": {
                        **site.data[CONF_PHASE_WIRING]["halo"],
                        CONF_MEASURED_CURRENT_SOURCE: {**source, "entity_ids": dict(zip(("L1", "L2", "L3"), _socket))},
                    }
                },
            },
        )
        with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
            assert async_move_to_own_connector(hass, charger) is True
            await hass.async_block_till_done()
        reload.assert_not_called()
        moved = site.data[CONF_PHASE_WIRING]["halo"][CONF_MEASURED_CURRENT_SOURCE]["entity_ids"]
        assert moved == dict(zip(("L1", "L2", "L3"), own))


async def test_a_site_removed_before_its_reload_runs_is_skipped(hass: HomeAssistant) -> None:
    """The site entry can be deleted between the move and the reload task: no unhandled UnknownEntry."""
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntryState, UnknownEntry

    charger, site, _socket, _own = await _stored_on_the_socket(hass)
    site.mock_state(hass, ConfigEntryState.LOADED)
    # Removed while the reload waits for the site's lock: the reload itself finds no entry.
    with patch.object(hass.config_entries, "async_reload", side_effect=UnknownEntry(site.entry_id)) as reload:
        assert async_move_to_own_connector(hass, charger) is True
        await hass.async_block_till_done()
    reload.assert_called_once_with(site.entry_id)
    # Removed before the task starts: no reload is tried at all.
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_CURRENT_ENTITIES: _socket})
    hass.config_entries.async_update_entry(
        site,
        data={
            **site.data,
            CONF_PHASE_WIRING: {
                "halo": {
                    **site.data[CONF_PHASE_WIRING]["halo"],
                    CONF_MEASURED_CURRENT_SOURCE: {
                        "kind": "separate_entities",
                        "entity_ids": dict(zip(("L1", "L2", "L3"), _socket)),
                    },
                }
            },
        },
    )
    real_get = hass.config_entries.async_get_entry
    with (
        patch.object(hass.config_entries, "async_reload", return_value=True) as reload,
        patch.object(hass.config_entries, "async_schedule_reload") as scheduled,
        patch.object(
            hass.config_entries,
            "async_get_entry",
            lambda entry_id: None if entry_id == site.entry_id else real_get(entry_id),
        ),
    ):
        # HA starts the task eagerly, so the entry is gone from the move on.
        assert async_move_to_own_connector(hass, charger) is True
        await hass.async_block_till_done()
    scheduled.assert_not_called()
    reload.assert_not_called()
