"""A price area this release does not know, stored by a later release (3.0's Tibber and easyEnergy areas): the charger
still loads, without prices, and load balancing controls it under the fuse as ever. The stored choice is left as it
was, so going forward to 3.0 again finds it."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.execution.controller import ChargingController
from custom_components.spotnav.runtime import preview_for
from custom_components.spotnav.site.site_capacity_controller import SITE_RECOMPUTE_INTERVAL_S

from .test_price_device import add_price
from .world import measured_site_world, set_derived_site_entities, setup_charger

LATER_AREAS = ("SE-TIBBER", "NO-TIBBER", "DE-TIBBER", "NL-TIBBER", "NL-EASYENERGY")


@pytest.fixture(autouse=True)
def _chargers_take_a_current(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ChargingController, "is_switch_only", property(lambda self: False))


@pytest.mark.parametrize("area", LATER_AREAS)
async def test_a_charger_on_an_unknown_area_loads_and_is_lowered_under_the_fuse(hass: HomeAssistant, area: str) -> None:
    price = await add_price(hass, area=area)
    stored = dict(price.data)
    # A car at 16 A and the house at 13 A behind a 20 A fuse: 29 A on every phase.
    charger, _controller, _site, site_controller, _derived = await measured_site_world(
        hass, "later", start_amps=16, delivered_a=16, site_watts=29 * 230.0, main_fuse_a=20.0
    )
    assert charger.state is ConfigEntryState.LOADED
    assert price.state is ConfigEntryState.LOADED
    preview = preview_for(hass, charger.entry_id)
    assert preview is not None and preview.snapshot().proposal is None, "no prices, so no plan"

    for _ in range(4):
        set_derived_site_entities(hass, "later_site", 29 * 230.0)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SITE_RECOMPUTE_INTERVAL_S + 1))
        await hass.async_block_till_done()
    decision = site_controller.regulator_decisions[charger.entry_id]
    assert decision.proposed_current_a is not None and decision.proposed_current_a <= 8.0, decision
    assert dict(price.data) == stored, "the stored choice is kept for a later release"


@pytest.mark.usefixtures("offline_relay")
async def test_every_answer_on_an_unknown_area_fails_softly(
    hass: HomeAssistant, hass_client_no_auth, hass_ws_client, caplog: pytest.LogCaptureFixture
) -> None:
    """The price device, its sensors, the card's and the webhook's answers: none of them raises on the area."""
    price = await add_price(hass, area="SE-TIBBER")
    stored = dict(price.data)
    charger = await setup_charger(hass)
    assert charger.state is ConfigEntryState.LOADED and price.state is ConfigEntryState.LOADED
    snapshot = preview_for(hass, "entry_a").snapshot()
    assert (snapshot.state, snapshot.reason) == ("incomplete_settings", "settings_missing"), "the settings notice"
    assert hass.states.async_all("sensor"), "the price device's sensors are there"

    client = await hass_client_no_auth()
    answers = {}
    for action in ("dashboard", "settings", "price_days"):
        response = await client.post(
            "/api/webhook/webhook-a", json={"version": 1, "action": action, "api_version": 1}
        )
        answers[action] = (response.status, (await response.json()).get("error"))
    assert answers["dashboard"] == (200, None)
    assert answers["price_days"] == (400, "spotnav_unknown_price_area"), "a refusal the app knows"
    assert answers["settings"][0] == 400, "no settings were sent: refused as ever"

    socket = await hass_ws_client(hass)
    for number, message in enumerate(
        (
            {"type": "spotnav/get_dashboard", "charger_id": "entry_a"},
            {"type": "spotnav/get_settings", "charger_id": "entry_a"},
            {"type": "spotnav/get_market_options", "charger_id": "entry_a"},
            {"type": "spotnav/plan_preview", "charger_id": "entry_a", "settings": {}},
            {"type": "spotnav/get_card_info"},
        ),
        start=1,
    ):
        await socket.send_json({"id": number, "api_version": 1, **message})
        reply = await socket.receive_json()
        assert reply.get("success"), (message, reply)
    await hass.async_block_till_done()
    assert not [r for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")], [
        r.getMessage() for r in caplog.records if r.levelname in ("ERROR", "CRITICAL")
    ]
    assert dict(price.data) == stored
