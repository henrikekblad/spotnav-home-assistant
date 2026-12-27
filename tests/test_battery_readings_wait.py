"""The battery control's wait for the site's phase readings is told in Repairs once it has lasted (#377)."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.spotnav.battery.control.readings_wait import (
    issue_id,
    ReadingsWait,
    WAIT_TOLD_S,
    waits_for_readings,
)
from custom_components.spotnav.const import DOMAIN

T0 = datetime(2026, 12, 26, 2, 0, tzinfo=UTC)
STALE = [{"kind": "not_started", "reason": "stale_data"}]


def _issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id("site"))


def test_only_a_start_held_back_for_the_measurement_counts() -> None:
    assert waits_for_readings(STALE, measurement_ok=False)
    assert not waits_for_readings(STALE, measurement_ok=True), "the battery's own reading is not the site's"
    assert not waits_for_readings([{"kind": "not_started", "reason": "headroom_unknown"}], measurement_ok=False)
    assert not waits_for_readings([], measurement_ok=False), "nothing wanted: nothing waits"


async def test_told_once_it_has_lasted_and_gone_when_the_readings_are_back(hass: HomeAssistant) -> None:
    wait = ReadingsWait()
    wait.look(hass, "site", "Home", T0, True, ["sensor.l1", "sensor.l2"])
    wait.look(hass, "site", "Home", T0 + timedelta(seconds=WAIT_TOLD_S - 10), True, ["sensor.l1", "sensor.l2"])
    assert _issue(hass) is None, "a meter that reconnects is not told"
    wait.look(hass, "site", "Home", T0 + timedelta(seconds=WAIT_TOLD_S), True, ["sensor.l1", "sensor.l2"])
    issue = _issue(hass)
    assert issue is not None and issue.translation_key == "battery_readings_missing"
    assert issue.translation_placeholders == {"site": "Home", "entities": "sensor.l1, sensor.l2", "minutes": "30"}

    wait.look(hass, "site", "Home", T0 + timedelta(seconds=WAIT_TOLD_S + 60), False, [])
    assert _issue(hass) is None
    wait.look(hass, "site", "Home", T0 + timedelta(hours=2), True, [])
    assert _issue(hass) is None, "a new wait counts from its own start"


async def test_the_control_stopping_clears_it(hass: HomeAssistant) -> None:
    wait = ReadingsWait()
    wait.look(hass, "site", "Home", T0, True, [])
    wait.look(hass, "site", "Home", T0 + timedelta(hours=1), True, [])
    assert _issue(hass) is not None
    wait.clear(hass)
    assert _issue(hass) is None


async def test_control_leaving_on_ends_the_wait_and_its_notice(hass: HomeAssistant) -> None:
    """Off, shadow only or a start wait: no step looks at the wait any more, so the notice must go with "on"."""
    wait = ReadingsWait()
    wait.stop(hass)
    assert wait.since is None and not wait.told, "nothing waited: nothing to do"
    wait.look(hass, "site", "Home", T0, True, [])
    wait.look(hass, "site", "Home", T0 + timedelta(hours=1), True, [])
    assert _issue(hass) is not None
    wait.stop(hass)
    assert _issue(hass) is None and wait.since is None and not wait.told
    wait.look(hass, "site", "Home", T0 + timedelta(hours=2), True, [])
    assert _issue(hass) is None, "a wait after control is on again counts from its own start"
