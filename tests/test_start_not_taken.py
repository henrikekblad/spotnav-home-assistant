"""A start the car did not take is said on the card, until the car charges or is unplugged.

A Zaptec Go paused with its final stop reads `connected_finished`; SpotNav's start (`resume_charging`) went out, the car
never drew, and Zaptec then took its switch away, so every later start of the night was `not_executed`, told nowhere.
The card now says the car did not start charging, with what the person can do (`execution/start_not_taken.py`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service, MockConfigEntry

from custom_components.spotnav.api import dashboard as dashboard_api
from custom_components.spotnav.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_CHARGER
from custom_components.spotnav.execution.start_not_taken import NOT_TAKEN_AFTER_S, StartNotTakenWatch
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.planning.status_compose import compose_status, STATUS_CODES
from custom_components.spotnav.runtime import controller_for

from .charger_helpers import detected_config
from .charger_shapes import register_shape, SHAPES
from .test_status_compose import base

pytestmark = pytest.mark.usefixtures("offline_relay")

SWITCH = "switch.zaptec_charger_operation_mode"
STATUS = "sensor.zaptec_charger_operation_mode"
CURRENTS = ("sensor.zaptec_current_phase1", "sensor.zaptec_current_phase2", "sensor.zaptec_current_phase3")
UTCNOW = "custom_components.spotnav.execution.controller.car_refusal.dt_util.utcnow"
T0 = datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)


def test_a_start_that_went_out_is_not_taken_once_the_charger_has_not_charged_since() -> None:
    watch = StartNotTakenWatch()
    watch.note_start(T0, executed=True, finished_at_rest=False)
    soon = T0 + timedelta(seconds=NOT_TAKEN_AFTER_S - 1)
    later = T0 + timedelta(seconds=NOT_TAKEN_AFTER_S)
    assert watch.since(soon, charging=False, connected=True) is None
    assert watch.since(later, charging=False, connected=True) == T0
    # Not with no car known to be there, nor while it charges.
    assert watch.since(later, charging=False, connected=None) is None
    assert watch.since(later, charging=True, connected=True) is None
    # Seen charging: forgotten.
    watch.observe(charging=True, connected=True)
    assert watch.since(later, charging=False, connected=True) is None


def test_a_start_not_sent_to_a_finished_charger_is_said_at_once() -> None:
    watch = StartNotTakenWatch()
    watch.note_start(T0, executed=False, finished_at_rest=False)
    # A charger merely offline is its own fault's.
    assert watch.since(T0, charging=False, connected=True) is None
    watch.note_start(T0, executed=False, finished_at_rest=True)
    assert watch.since(T0, charging=False, connected=True) == T0
    # A later one changes nothing of when it began; a start that went out begins afresh.
    watch.note_start(T0 + timedelta(hours=1), executed=False, finished_at_rest=True)
    assert watch.since(T0 + timedelta(hours=1), charging=False, connected=True) == T0
    watch.note_start(T0 + timedelta(hours=2), executed=True, finished_at_rest=False)
    assert watch.since(T0 + timedelta(hours=2), charging=False, connected=True) is None


def test_a_stop_or_an_unplug_ends_the_watch() -> None:
    watch = StartNotTakenWatch()
    later = T0 + timedelta(seconds=NOT_TAKEN_AFTER_S)
    watch.note_start(T0, executed=True, finished_at_rest=False)
    watch.note_stop()
    assert watch.since(later, charging=False, connected=True) is None
    watch.note_start(T0, executed=False, finished_at_rest=True)
    watch.observe(charging=False, connected=False)
    assert watch.since(later, charging=False, connected=True) is None


def test_the_line_is_a_notice_left_out_beside_another_reason() -> None:
    assert STATUS_CODES["start_not_taken"] == ("notice", ())
    lines = compose_status(base(start_not_taken=True))["lines"]
    assert {"code": "start_not_taken", "params": {}} in lines
    for other in (
        {"charging": True},
        {"held_by_charger": True},
        {"charger_disabled": True},
        {"car_start_state": "refuses"},
        {"car_start_state": "started"},
    ):
        codes = [line["code"] for line in compose_status(base(start_not_taken=True, **other))["lines"]]
        assert "start_not_taken" not in codes, other


async def _zaptec(hass: HomeAssistant) -> MockConfigEntry:
    ids = register_shape(hass, SHAPES["zaptec"])
    found = detect_charger(hass, ids["device_id"])
    assert found is not None
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="det_zaptec",
        title="Zaptec",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER, "webhook_id": "hook-zaptec", **detected_config(found)},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _said(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    """What the dashboard's capture hands the status (prices and the rest are not this test's)."""
    return dashboard_api.capture_dashboard(hass, entry).live.start_not_taken


async def test_a_zaptec_resumed_after_its_final_stop_that_never_charges_is_said(hass: HomeAssistant) -> None:
    entry = await _zaptec(hass)
    controller = controller_for(hass, entry.entry_id)
    assert controller is not None
    async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set(SWITCH, "on")
    hass.states.async_set(STATUS, "connected_charging")
    await hass.async_block_till_done()
    # A person paused it on the card (Zaptec's final stop): the car stays plugged in, the charge reads finished.
    await controller.async_stop(by_person=True)
    for entity_id in CURRENTS:
        hass.states.async_set(entity_id, "0", {"unit_of_measurement": "A", "device_class": "current"})
    hass.states.async_set(SWITCH, "off")
    hass.states.async_set(STATUS, "connected_finished")
    await hass.async_block_till_done()
    assert controller._start_not_taken._sent_at is None  # noqa: SLF001

    assert await controller.async_start(manual=True) is True
    await hass.async_block_till_done()
    sent = controller._start_not_taken._sent_at  # noqa: SLF001
    assert sent is not None
    with patch(UTCNOW, return_value=sent + timedelta(seconds=60)):
        assert controller.start_not_taken_since is None
        assert _said(hass, entry) is False
    with patch(UTCNOW, return_value=sent + timedelta(seconds=NOT_TAKEN_AFTER_S + 1)):
        assert controller.start_not_taken_since == sent
        assert _said(hass, entry) is True

    # Zaptec takes its switch away: the next start is not sent, and it is still said.
    hass.states.async_set(SWITCH, "unavailable")
    await hass.async_block_till_done()
    assert await controller.async_start(manual=True) is False
    with patch(UTCNOW, return_value=sent + timedelta(hours=2)):
        assert controller.start_not_taken_since == sent

    # The car charges after all: gone.
    hass.states.async_set(SWITCH, "on")
    hass.states.async_set(STATUS, "connected_charging")
    await hass.async_block_till_done()
    with patch(UTCNOW, return_value=sent + timedelta(hours=3)):
        assert controller.start_not_taken_since is None
        assert _said(hass, entry) is False


def test_an_app_that_does_not_read_the_line_gets_none_of_it() -> None:
    from custom_components.spotnav.api.webhook import _for_app

    status = {
        "tone": "notice",
        "lines": [{"code": "waiting_for_tomorrow", "params": {}}, {"code": "start_not_taken", "params": {}}],
    }
    older = _for_app({"status": status}, {"reads": []})["status"]
    assert older == {"tone": "normal", "lines": [{"code": "waiting_for_tomorrow", "params": {}}]}
    assert _for_app({"status": status}, {"reads": ["start_not_taken"]})["status"] == status
