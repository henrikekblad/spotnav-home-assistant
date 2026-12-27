"""An OCPP charger that does not follow a lower AssignedCurrent: the second stop for it in one plug-in offers, once,
the switch to the connector's session current limit number in Repairs, and the fix saves it as Configure does."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.const import (
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENTRY_TYPE,
    CONF_IDLE_POWER_W,
    CONF_MODE,
    CONF_POWER_ENTITY,
    CONF_SESSION_NUMBER_OFFERED,
    CURRENT_CONTROL_CHANGE_CONFIGURATION,
    CURRENT_CONTROL_NUMBER,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    MODE_OCPP,
)
from custom_components.spotnav.repairs import async_create_fix_flow, async_sync_resolution_repairs
from custom_components.spotnav.site.assigned_current_follow import (
    follow_diagnostics,
    follow_issue_id,
    note_not_followed_stop,
)

from .helpers import make_ocpp_config_entry
from .world import CPID, ocpp_entity, station_device

PLUG_IN = datetime(2026, 12, 26, 8, 0, tzinfo=timezone.utc)
NOW = PLUG_IN + timedelta(hours=1)


def _charger(hass: HomeAssistant, *, session_number: bool = True, control: str = CURRENT_CONTROL_CHANGE_CONFIGURATION) -> MockConfigEntry:
    owner = make_ocpp_config_entry(hass, entry_id="ocpp_owner")
    device_id = station_device(hass, owner, CPID)
    shared = {"owner": owner, "device_id": device_id, "cpid": CPID}
    charge_control = ocpp_entity(hass, **shared, domain="switch", key="charge_control", connector=1, state="on")
    number = ""
    if session_number:
        number = ocpp_entity(
            hass,
            **shared,
            domain="number",
            key="session_current_limit",
            connector=1,
            state="16",
            attributes={"unit_of_measurement": "A", "min": 6, "max": 16},
        )
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="luna_entry",
        title="Luna",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER,
            CONF_MODE: MODE_OCPP,
            CONF_CHARGE_CONTROL: charge_control,
            CONF_CURRENT_LIMIT: number if control == CURRENT_CONTROL_NUMBER else "",
            CONF_CURRENT_CONTROL: control,
            CONF_ENERGY_REGISTER_ENTITY: "",
        },
    )
    entry.add_to_hass(hass)
    return entry


def _issue(hass: HomeAssistant, entry: MockConfigEntry) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, follow_issue_id(entry.entry_id))


def _stop(hass: HomeAssistant, entry: MockConfigEntry, plug_in: datetime | None = PLUG_IN) -> None:
    note_not_followed_stop(hass, entry.entry_id, plug_in=plug_in, now=NOW)


async def test_one_stop_raises_nothing_and_a_second_in_the_plug_in_raises_the_issue(hass: HomeAssistant) -> None:
    entry = _charger(hass)

    _stop(hass, entry)
    assert _issue(hass, entry) is None

    _stop(hass, entry)
    issue = _issue(hass, entry)
    assert issue is not None and issue.is_fixable and issue.translation_key == "assigned_current_not_followed"
    assert issue.translation_placeholders == {"charger": "Luna"}
    assert entry.data[CONF_SESSION_NUMBER_OFFERED] is True
    facts = follow_diagnostics(hass, entry)
    assert facts["not_followed_stops"] == 2 and facts["this_plug_in"] == 2 and facts["session_number_offered"]


async def test_stops_in_two_plug_ins_raise_nothing(hass: HomeAssistant) -> None:
    entry = _charger(hass)

    _stop(hass, entry)
    _stop(hass, entry, plug_in=PLUG_IN + timedelta(hours=5))

    assert _issue(hass, entry) is None
    assert follow_diagnostics(hass, entry)["not_followed_stops"] == 2


async def test_without_a_session_number_there_is_no_issue(hass: HomeAssistant) -> None:
    entry = _charger(hass, session_number=False)

    for _ in range(3):
        _stop(hass, entry)

    assert _issue(hass, entry) is None
    assert CONF_SESSION_NUMBER_OFFERED not in entry.data
    assert follow_diagnostics(hass, entry)["not_followed_stops"] == 3


async def test_a_charger_on_its_number_never_gets_the_issue(hass: HomeAssistant) -> None:
    entry = _charger(hass, control=CURRENT_CONTROL_NUMBER)

    for _ in range(3):
        _stop(hass, entry)

    assert _issue(hass, entry) is None


async def test_an_ignored_issue_is_not_raised_again(hass: HomeAssistant) -> None:
    entry = _charger(hass)
    _stop(hass, entry)
    _stop(hass, entry)
    ir.async_ignore_issue(hass, DOMAIN, follow_issue_id(entry.entry_id), True)
    # Gone from the registry altogether (deleted by hand, a registry lost): the entry remembers the offer.
    ir.async_delete_issue(hass, DOMAIN, follow_issue_id(entry.entry_id))

    for _ in range(3):
        _stop(hass, entry, plug_in=PLUG_IN + timedelta(days=1))

    assert _issue(hass, entry) is None


async def test_the_sync_keeps_the_issue_while_assigned_current_and_drops_it_after(hass: HomeAssistant) -> None:
    entry = _charger(hass)
    _stop(hass, entry)
    _stop(hass, entry)

    await async_sync_resolution_repairs(hass)
    assert _issue(hass, entry) is not None

    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CURRENT_CONTROL: ""})
    await async_sync_resolution_repairs(hass)
    assert _issue(hass, entry) is None


async def _fix_flow(hass: HomeAssistant, entry: MockConfigEntry):
    flow = await async_create_fix_flow(hass, follow_issue_id(entry.entry_id), None)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.flow_id = "fix"
    return flow


async def test_the_fix_switches_the_charger_to_its_session_number(hass: HomeAssistant) -> None:
    entry = _charger(hass)
    _stop(hass, entry)
    _stop(hass, entry)
    flow = await _fix_flow(hass, entry)

    form = await flow.async_step_init()
    assert form["type"] == FlowResultType.FORM and form["step_id"] == "confirm"
    assert form["description_placeholders"]["number"] == f"number.{CPID}_connector_1_session_current_limit"
    done = await flow.async_step_confirm({})

    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_CURRENT_CONTROL] == CURRENT_CONTROL_NUMBER
    assert entry.data[CONF_CURRENT_LIMIT] == f"number.{CPID}_connector_1_session_current_limit"
    assert entry.data[CONF_SESSION_NUMBER_OFFERED] is True
    assert _issue(hass, entry) is None
    # On its number now: further stops raise nothing.
    _stop(hass, entry)
    _stop(hass, entry)
    assert _issue(hass, entry) is None


async def test_the_fix_keeps_the_chargers_own_power_sensor_and_idle_power(hass: HomeAssistant) -> None:
    entry = _charger(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_POWER_ENTITY: "sensor.luna_power", CONF_IDLE_POWER_W: 40}
    )
    _stop(hass, entry)
    _stop(hass, entry)
    flow = await _fix_flow(hass, entry)
    await flow.async_step_init()
    await flow.async_step_confirm({})
    assert entry.data[CONF_CURRENT_CONTROL] == CURRENT_CONTROL_NUMBER
    assert entry.data[CONF_POWER_ENTITY] == "sensor.luna_power" and entry.data[CONF_IDLE_POWER_W] == 40


async def test_an_offer_that_could_not_be_raised_is_not_counted_as_made(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _charger(hass)

    def fail(*_args, **_kwargs):
        raise RuntimeError("issue registry not ready")

    monkeypatch.setattr(ir, "async_create_issue", fail)
    _stop(hass, entry)
    _stop(hass, entry)
    assert not entry.data.get(CONF_SESSION_NUMBER_OFFERED)
    monkeypatch.undo()
    _stop(hass, entry)
    assert _issue(hass, entry) is not None and entry.data[CONF_SESSION_NUMBER_OFFERED] is True


async def test_the_fix_aborts_when_the_charger_no_longer_sets_assigned_current(hass: HomeAssistant) -> None:
    entry = _charger(hass)
    _stop(hass, entry)
    _stop(hass, entry)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CURRENT_CONTROL: ""})
    flow = await _fix_flow(hass, entry)

    result = await flow.async_step_init()

    assert result["type"] == FlowResultType.ABORT and result["reason"] == "session_number_not_needed"
    assert _issue(hass, entry) is None


@pytest.mark.parametrize("lang", ["en", "sv", "da", "nb", "de", "nl", "fr", "es", "fi"])
def test_every_language_has_the_issue(lang: str) -> None:
    import json
    import pathlib

    issues = json.loads(
        pathlib.Path(f"custom_components/spotnav/translations/{lang}.json").read_text(encoding="utf-8")
    )["issues"]
    issue = issues["assigned_current_not_followed"]
    assert "{charger}" in issue["title"]
    assert "{number}" in issue["fix_flow"]["step"]["confirm"]["description"]
    assert set(issue["fix_flow"]["abort"]) == {
        "session_number_not_needed",
        "session_number_missing",
        "session_number_not_saved",
    }
