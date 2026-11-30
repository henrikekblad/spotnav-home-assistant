"""The safety notices on a real site (`SiteCapacityController.safety_notice`): every control is asked, the heat answer's
notes and the battery's status carry what stands in the words the phones got, and a charger held by the unread rule is
a case of its own for the phones that follow it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.api.heat import heat_answer
from custom_components.spotnav.notifications.safety import CASE_BATTERY_STOP, CASE_CHARGER_UNREAD, CASE_SPA_FROST, SafetyCase
from custom_components.spotnav.runtime import site_controller_for
from custom_components.spotnav.site.site_capacity_controller.unread import Unread

from .test_demand_site import pilot_site

pytestmark = pytest.mark.usefixtures("offline_relay")


async def test_every_control_is_asked_and_the_card_reads_what_stands(hass: HomeAssistant, freezer: Any) -> None:
    site = await pilot_site(hass, freezer)
    controller = site_controller_for(hass, site.entry_id)
    assert controller is not None
    notice = controller.safety_notice
    assert set(notice._sources) == {"heat control", "water heater", "pool and spa control", "battery control", "load balancing"}  # noqa: SLF001
    now = dt_util.utcnow()
    notice.update(now)
    assert notice.view() == [], "a site where all is well tells nothing"
    assert [note for note in (await heat_answer(hass, site, writable=True))["notes"] if note["code"] == "safety"] == []
    assert controller.battery_control.status()["safety"] == []
    # A spa's floor and a battery's stop stand.
    notice._sources["pool and spa control"] = lambda _now: [SafetyCase(CASE_SPA_FROST, "Hot tub")]  # noqa: SLF001
    notice._sources["battery control"] = lambda _now: [SafetyCase(CASE_BATTERY_STOP)]  # noqa: SLF001
    notice.update(now)
    await hass.async_block_till_done()
    notes = [note for note in (await heat_answer(hass, site, writable=True))["notes"] if note["code"] == "safety"]
    assert sorted(note["params"]["case"] for note in notes) == ["battery_stop", "spa_frost"], "every case of the site"
    notes.sort(key=lambda note: note["params"]["case"], reverse=True)
    assert set(notes[0]["params"]) == {"case", "key", "title", "message", "since", "told_at", "urgent"}
    assert "Hot tub" in notes[0]["params"]["message"]
    assert [item["case"] for item in controller.battery_control.status()["safety"]] == ["battery_stop"]


def test_a_charger_the_unread_rule_holds_is_a_case_for_the_phones_that_follow_it() -> None:
    entries = {"garage": SimpleNamespace(title="Garage")}
    site = SimpleNamespace(
        _unread_held={"garage", "gone"},
        hass=SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=entries.get)),
    )
    cases = Unread.unread_safety_cases(site, dt_util.utcnow())  # type: ignore[arg-type]
    assert cases == [
        SafetyCase(CASE_CHARGER_UNREAD, "Garage", key="garage", charger="garage"),
        SafetyCase(CASE_CHARGER_UNREAD, "gone", key="gone", charger="gone"),
    ]
    site._unread_held.clear()
    assert Unread.unread_safety_cases(site, dt_util.utcnow()) == []  # type: ignore[arg-type]
