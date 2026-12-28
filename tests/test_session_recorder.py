"""The session lifecycle: start, stop, pause, unplug, restart; energy sources; costing as it accrues."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.const import CONF_ENERGY_REGISTER_ENTITY, DOMAIN
from custom_components.spotnav.planning.planner import FiscalChoice
from custom_components.spotnav.sessions.model import (
    ChargeSession,
    SOURCE_ESTIMATED,
    SOURCE_INTEGRATED,
    SOURCE_REGISTER,
    STARTED_HYBRID,
    STARTED_MANUAL,
    STARTED_OTHER,
    STARTED_PLAN_WINDOW,
    STARTED_SOLAR,
)
from custom_components.spotnav.sessions.recorder import (
    END_DEBOUNCE_S,
    HINT_CHARGER_OWN,
    PriceBook,
    SessionFacts,
    SessionRecorder,
    started_by,
    UNREADABLE_CLOSE_S,
)
from custom_components.spotnav.sessions.store import MAX_PER_CHARGER, RETENTION_DAYS, SessionStore

from .sessions_helpers import day_intervals, session, STOCKHOLM, UTC

CHARGER = "entry_a"
DAY = date(2026, 9, 22)
MIDNIGHT = datetime(2026, 9, 22, tzinfo=STOCKHOLM).astimezone(UTC)


def at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return MIDNIGHT + timedelta(hours=hour, minutes=minute, seconds=second)


class World:
    """What the recorder reads, set by the test, with the recorder wired to it."""

    def __init__(self, hass: HomeAssistant, store: SessionStore, *, prices: list[float] | None = None) -> None:
        self.facts = SessionFacts(
            charging=False, connected=True, register_kwh=100.0, register_integrated=False,
            estimate_kw=None, strategy="cheapest", vehicle_id="car", vehicle_name="Car",
            solar_share=None,
        )
        self.cause: str | None = None
        self.clock = MIDNIGHT
        self.book: PriceBook | None = PriceBook(
            tuple(day_intervals(DAY, prices if prices is not None else [100.0] * 24)), "SE3", "SEK", "kr", "öre"
        )
        self.store = store
        self.recorder = self.build(hass)

    def build(self, hass: HomeAssistant) -> SessionRecorder:
        return SessionRecorder(
            hass, CHARGER, self.store,
            facts=lambda: self.facts, prices=lambda now: self.book,
            consume_cause=self._consume, now=lambda: self.clock,
        )

    def _consume(self) -> str | None:
        cause, self.cause = self.cause, None
        return cause

    def set(self, **changes) -> None:
        self.facts = replace(self.facts, **changes)

    def at(self, moment: datetime, **changes) -> None:
        self.clock = moment
        if changes:
            self.set(**changes)
        self.recorder.evaluate(moment)


@pytest.fixture(autouse=True)
def stop_recorders(monkeypatch: pytest.MonkeyPatch):
    """Every recorder a test starts is shut down at its end, so no interval timer outlives the test."""
    started: list[SessionRecorder] = []
    original = SessionRecorder.async_start

    def tracked(self: SessionRecorder) -> None:
        started.append(self)
        original(self)

    monkeypatch.setattr(SessionRecorder, "async_start", tracked)
    yield
    for recorder in started:
        recorder.async_shutdown()


@pytest.fixture
async def store(hass: HomeAssistant) -> SessionStore:
    sessions = SessionStore(hass)
    sessions.set_fiscal_resolver(lambda charger_id, area_id: FiscalChoice())
    await sessions.async_load()
    return sessions


async def test_a_charge_from_start_to_stop_is_one_session_with_energy_and_cost(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store, prices=[100.0] * 8 + [40.0] * 4 + [100.0] * 12)
    world.cause = "manual"

    world.at(at(8), charging=True)
    world.at(at(9), register_kwh=103.0)
    world.at(at(10), register_kwh=106.0)
    world.at(at(10, 5), charging=False, register_kwh=106.2)
    assert store.closed(CHARGER) == (), "a stop is not the end until it has lasted"
    world.at(at(10, 5) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.start == at(8) and done.end == at(10, 5)
    assert done.energy_kwh == pytest.approx(6.2)
    assert done.energy_source == SOURCE_REGISTER
    assert done.started_by == STARTED_MANUAL
    assert done.vehicle_name == "Car" and done.strategy == "cheapest"
    assert done.currency == "SEK" and done.minor_unit == "öre"
    assert done.cost_minor == pytest.approx(6.2 * 40.0)
    assert done.average_price_minor_per_kwh == pytest.approx(40.0)
    assert store.open_session(CHARGER) is None and world.recorder.session is None


async def test_a_price_change_inside_a_session_prices_each_part_where_it_was_delivered(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store, prices=[100.0] * 8 + [40.0] + [100.0] * 15)

    world.at(at(8, 30), charging=True)
    world.at(at(9, 30), register_kwh=106.0)  # one sample straddles the 09:00 boundary
    world.at(at(9, 30), charging=False)
    world.at(at(9, 30) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.cost_minor == pytest.approx(3.0 * 40.0 + 3.0 * 100.0)
    assert done.reference_cost_minor == pytest.approx(6.0 * (40.0 + 23 * 100.0) / 24)


async def test_fifteen_minute_data_is_priced_the_same_way(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.book = PriceBook(
        tuple(day_intervals(DAY, [10.0 * (i // 4) for i in range(96)], minutes=15)), "SE3", "SEK", "kr", "öre"
    )

    world.at(at(1, 45), charging=True)
    world.at(at(2, 15), register_kwh=102.0)
    world.at(at(2, 15), charging=False)
    world.at(at(2, 15) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    # 15 minutes at 10 (01:45-02:00), then 15 minutes at 20 (02:00-02:15), one kWh each.
    assert done.cost_minor == pytest.approx(10.0 + 20.0)


async def test_a_short_pause_is_the_same_session(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.at(at(8, 30, 1), charging=False)
    world.at(at(8, 31), charging=True, register_kwh=103.1)
    world.at(at(9), register_kwh=106.0)
    world.at(at(9, 1), charging=False)
    world.at(at(9, 1) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.start == at(8) and done.energy_kwh == pytest.approx(6.0)


async def test_a_charger_integration_reload_does_not_split_the_session(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """The charger's entities read unavailable for longer than the end debounce: no observation, one session."""
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.at(at(8, 31), charging=None, connected=None, register_kwh=None)
    world.at(at(8, 31) + timedelta(seconds=2 * END_DEBOUNCE_S))
    world.at(at(8, 40), charging=True, connected=True, register_kwh=104.0)
    world.at(at(9), register_kwh=106.0)
    world.at(at(9, 1), charging=False)
    world.at(at(9, 1) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.start == at(8) and done.end == at(9, 1) and done.energy_kwh == pytest.approx(6.0)


async def test_a_charge_that_ended_while_unreadable_ends_when_last_seen(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.at(at(8, 31), charging=None, connected=None, register_kwh=None)
    world.at(at(9), charging=False, connected=True, register_kwh=103.0)
    world.at(at(9) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(8, 31) and done.energy_kwh == pytest.approx(3.0)


async def test_a_charge_unreadable_for_long_is_closed_where_it_was_last_seen(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """A charger whose integration is down (or whose entity was renamed) never leaves a charge running for days."""
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.at(at(8, 31), charging=None, connected=None, register_kwh=None)
    world.at(at(8, 31) + timedelta(seconds=UNREADABLE_CLOSE_S - 60))
    assert store.closed(CHARGER) == (), "a charger reloading for a while ends nothing"
    world.at(at(8, 31) + timedelta(seconds=UNREADABLE_CLOSE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(8, 31) and done.energy_kwh == pytest.approx(3.0)
    assert world.recorder.session is None and store.open_session(CHARGER) is None


async def test_energy_arriving_while_the_state_is_unreadable_keeps_the_charge_open(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 1), charging=None, connected=None)
    world.at(at(9, 30), register_kwh=105.0)
    world.at(at(8, 1) + timedelta(seconds=UNREADABLE_CLOSE_S))
    assert store.closed(CHARGER) == (), "energy came 90 minutes in: the charge went on then"
    world.at(at(9, 30) + timedelta(seconds=UNREADABLE_CLOSE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(9, 30) and done.energy_kwh == pytest.approx(5.0)


async def test_an_unreadable_start_after_a_long_restart_does_not_close_at_once(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """The time unreadable counts in this run: HA down for hours with the charger's integration still loading."""
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.recorder.async_shutdown()

    resumed = world.build(hass)
    world.recorder = resumed
    world.clock = at(12)
    world.set(charging=None, connected=None, register_kwh=None)
    resumed.async_start()
    world.at(at(12, 1), charging=True, connected=True, register_kwh=110.0)
    world.at(at(13), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.start == at(8) and done.energy_kwh == pytest.approx(10.0)


async def test_a_charge_after_an_unseen_unplug_is_a_new_entry(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True, plugged_in_at=at(7, 55))
    world.at(at(8, 30), register_kwh=103.0)
    world.at(at(8, 31), charging=None, connected=None)
    world.at(at(9), charging=True, connected=True, plugged_in_at=at(8, 50), register_kwh=104.0)

    (first,) = store.closed(CHARGER)
    assert first.start == at(8) and first.end == at(8, 31)
    assert world.recorder.session is not None and world.recorder.session.start == at(9)


async def test_a_charge_back_from_unreadable_in_the_same_plug_in_is_the_same_entry(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True, plugged_in_at=at(7, 55))
    world.at(at(8, 31), charging=None, connected=None)
    world.at(at(9), charging=True, connected=True, register_kwh=104.0)
    world.at(at(9, 30), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.start == at(8) and done.energy_kwh == pytest.approx(4.0)


async def test_unplugging_ends_the_session_at_once(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)

    world.at(at(8, 40), charging=False, connected=False, register_kwh=103.5)

    (done,) = store.closed(CHARGER)
    assert done.end == at(8, 40) and done.energy_kwh == pytest.approx(3.5)


async def test_a_charge_nothing_took_is_not_a_session(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 10), charging=False)
    world.at(at(8, 10) + timedelta(seconds=END_DEBOUNCE_S))

    assert store.closed(CHARGER) == () and store.open_session(CHARGER) is None


async def test_a_register_that_resets_counts_the_energy_since_the_reset(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True, register_kwh=500.0)
    world.at(at(8, 30), register_kwh=502.0)
    world.at(at(9), register_kwh=0.3)  # the charger's counter started over
    world.at(at(9, 30), register_kwh=1.0)
    world.at(at(9, 30), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(2.0 + 0.3 + 0.7)


async def test_a_register_that_is_unreadable_for_a_while_delivers_the_gap_when_it_returns(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=None)
    world.at(at(9), register_kwh=104.0)
    world.at(at(9), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(4.0)


async def test_without_a_register_the_energy_is_estimated_from_the_current_and_says_so(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.set(register_kwh=None, estimate_kw=7.0)
    world.at(at(8), charging=True)
    world.at(at(9))
    world.at(at(10))
    world.at(at(10), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_source == SOURCE_ESTIMATED and done.estimated
    assert done.energy_kwh == pytest.approx(7.0 * 2)
    assert done.cost_minor == pytest.approx(14.0 * 100.0)
    assert done.public()["estimated"] is True


async def test_an_estimate_with_no_known_current_records_no_energy_rather_than_guessing(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.set(register_kwh=None, estimate_kw=None)
    world.at(at(8), charging=True)
    world.at(at(9))
    world.at(at(9, 30), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == 0 and done.cost_minor is None


async def test_an_integrated_plug_register_is_named_as_such(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.set(register_integrated=True)
    world.at(at(8), charging=True)
    world.at(at(9), register_kwh=102.0)
    world.at(at(9), charging=False, connected=False)

    assert store.closed(CHARGER)[0].energy_source == SOURCE_INTEGRATED


async def test_energy_with_no_prices_is_recorded_with_no_cost(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.book = None
    world.at(at(8), charging=True)
    world.at(at(9), register_kwh=105.0)
    world.at(at(9), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(5.0)
    assert done.cost_minor is None and done.currency is None and done.average_price_minor_per_kwh is None
    assert done.public()["cost"] is None


async def test_the_solar_share_is_kept_where_the_executor_knew_it(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(11), charging=True, solar_share=1.0)
    world.at(at(12), register_kwh=104.0, solar_share=1.0)
    world.at(at(13), register_kwh=106.0, solar_share=0.5)
    world.at(at(14), register_kwh=108.0, solar_share=None)  # unknown: not counted either way
    world.at(at(14), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(8.0)
    assert done.solar_share == pytest.approx((4.0 + 1.0) / 6.0)


@pytest.mark.parametrize(
    ("hint", "strategy", "expected"),
    [
        ("manual", "hybrid", STARTED_MANUAL),
        ("plan_window", "cheapest", STARTED_PLAN_WINDOW),
        ("plan_window", "hybrid", STARTED_HYBRID),
        ("solar", "solar", STARTED_SOLAR),
        ("solar", "hybrid", STARTED_HYBRID),
        (None, "cheapest", STARTED_OTHER),
        ("other", "cheapest", STARTED_OTHER),
    ],
)
def test_how_a_session_started_follows_who_asked_and_the_strategy(
    hint: str | None, strategy: str, expected: str
) -> None:
    assert started_by(hint, strategy) == expected


async def test_a_charge_nobody_asked_for_started_by_other(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)

    assert world.recorder.session is not None and world.recorder.session.started_by == STARTED_OTHER


# ------------------------------------------------------------------------------ restart


async def test_a_session_open_across_a_restart_is_resumed_when_the_charger_is_still_charging(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.recorder.async_shutdown()
    await store.async_flush()

    reloaded = SessionStore(hass)
    reloaded.set_fiscal_resolver(lambda charger_id, area_id: FiscalChoice())
    await reloaded.async_load()
    world.store = reloaded
    resumed = world.build(hass)
    world.recorder = resumed
    resumed.async_start()
    assert resumed.session is not None and resumed.session.start == at(8)
    assert resumed.session.energy_kwh == pytest.approx(3.0)

    world.at(at(9, 30), register_kwh=108.0)
    world.at(at(9, 30), charging=False, connected=False)

    (done,) = reloaded.closed(CHARGER)
    assert done.start == at(8) and done.energy_kwh == pytest.approx(8.0)
    assert done.cost_minor == pytest.approx(8.0 * 100.0)


async def test_a_session_that_ended_while_down_is_closed_at_the_last_time_it_was_seen(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.recorder.async_shutdown()

    resumed = world.build(hass)
    world.recorder = resumed
    world.clock = at(9)
    world.set(charging=False)
    resumed.async_start()  # the first look finds it not charging
    assert resumed.session is not None, "not closed on the first look: the states may not be back yet"
    world.at(at(11))  # still no energy
    world.at(at(11) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(8, 30) and done.energy_kwh == pytest.approx(3.0)


async def test_energy_delivered_while_down_is_counted_and_ends_the_session_when_seen(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.at(at(8, 30), register_kwh=103.0)
    world.recorder.async_shutdown()

    resumed = world.build(hass)
    world.recorder = resumed
    world.clock = at(9)
    resumed.async_start()
    world.at(at(10), register_kwh=109.0, charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(9.0)
    assert done.end == at(10)


async def test_the_stored_record_round_trips_through_storage(hass: HomeAssistant, store: SessionStore) -> None:
    store.close(session(at(8)), at(10))
    store.set_open(session(at(11)).__class__.from_dict({**session(at(11)).as_dict(), "end": None}), charger_id=CHARGER)
    await store.async_flush()

    reloaded = SessionStore(hass)
    await reloaded.async_load()

    assert [item.as_dict() for item in reloaded.closed(CHARGER)] == [session(at(8)).as_dict()]
    assert reloaded.open_session(CHARGER) is not None and reloaded.open_session(CHARGER).end is None


# ------------------------------------------------------------------------------ bounds


async def test_sessions_older_than_two_years_are_dropped_and_the_count_is_bounded(
    hass: HomeAssistant, store: SessionStore
) -> None:
    now = at(12)
    store.close(session(now - timedelta(days=RETENTION_DAYS + 5)), now)
    store.close(session(now - timedelta(days=RETENTION_DAYS - 5)), now)
    assert len(store.closed(CHARGER)) == 1

    for index in range(MAX_PER_CHARGER + 10):
        store.close(session(now - timedelta(minutes=index + 1), hours=0.01), now)
    assert len(store.closed(CHARGER)) == MAX_PER_CHARGER


async def test_unreadable_stored_records_are_ignored_not_fatal(
    hass: HomeAssistant, hass_storage: dict
) -> None:
    good = session(at(8)).as_dict()
    hass_storage["spotnav_sessions"] = {
        "version": 1,
        "minor_version": 1,
        "key": "spotnav_sessions",
        "data": {
            "sessions": {CHARGER: [good, {"id": "broken"}, "nonsense", {**good, "energy_kwh": "NaN"}]},
            "open": {CHARGER: {"nope": 1}},
        },
    }
    loaded = SessionStore(hass)
    await loaded.async_load()

    assert [item.id for item in loaded.closed(CHARGER)] == [good["id"]]
    assert loaded.open_session(CHARGER) is None


async def test_removing_a_charger_removes_its_sessions(hass: HomeAssistant, store: SessionStore) -> None:
    store.close(session(at(8)), at(10))
    store.close(session(at(8), charger_id="other"), at(10))

    await store.async_remove_charger(CHARGER)

    assert store.closed(CHARGER) == () and len(store.closed("other")) == 1


async def test_a_session_keeps_the_level_it_began_at_while_open_only(
    hass: HomeAssistant, store: SessionStore
) -> None:
    clock = datetime.fromisoformat("2026-09-22T05:00:00+00:00")
    facts = SessionFacts(
        charging=True, connected=True, register_kwh=100.0, register_integrated=False, estimate_kw=None,
        strategy="cheapest", vehicle_id="car", vehicle_name="Car", solar_share=None,
    )
    recorder = SessionRecorder(
        hass, "entry_x", store, facts=lambda: facts, prices=lambda now: None, consume_cause=lambda: None,
        now=lambda: clock, start_soc=lambda: 52.5,
    )
    recorder.evaluate(clock)
    opened = recorder.session
    assert opened is not None and opened.start_soc_percent == 52.5
    # Stored and read back while open.
    assert ChargeSession.from_dict(opened.as_dict()).start_soc_percent == 52.5  # type: ignore[union-attr]
    facts = SessionFacts(
        charging=False, connected=False, register_kwh=110.0, register_integrated=False, estimate_kw=None,
        strategy="cheapest", vehicle_id="car", vehicle_name="Car", solar_share=None,
    )
    recorder.evaluate(clock + timedelta(hours=1))
    closed = store.closed_raw("entry_x")
    assert closed and closed[-1].start_soc_percent is None
    assert "start_soc_percent" not in closed[-1].as_dict()


async def test_a_register_replaced_mid_session_is_measured_from_its_own_first_reading(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """The upgrade replaces a session counter by the lifetime register, or the energy integrated from a power sensor
    comes or goes: the new register's value is never measured against the old one's."""
    world = World(hass, store)
    world.set(register_entity="sensor.session_counter", register_kwh=0.0)
    world.at(at(8), charging=True)
    world.at(at(9), register_kwh=5.0)
    world.at(at(9, 1), register_entity="sensor.lifetime", register_kwh=6989.3)
    world.at(at(9, 30), register_kwh=6991.3)
    world.at(at(10), charging=False, register_kwh=6991.3)
    world.at(at(10) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.energy_kwh == pytest.approx(7.0)


async def test_an_open_session_stored_before_registers_were_named_is_taken_as_the_entrys_register(
    hass: HomeAssistant, hass_storage
) -> None:
    MockConfigEntry(domain=DOMAIN, entry_id=CHARGER, data={CONF_ENERGY_REGISTER_ENTITY: "sensor.old"}).add_to_hass(hass)
    opened = replace(session(at(8), charger_id=CHARGER), end=None)
    opened.last_register_kwh = 5.0
    opened.last_sample_at = at(9)
    record = opened.as_dict()
    record.pop("register_entity", None)
    hass_storage["spotnav_sessions"] = {"version": 1, "data": {"open": {CHARGER: record}}}
    sessions = SessionStore(hass)
    await sessions.async_load()

    assert sessions.open_raw(CHARGER).register_entity == "sensor.old"


# ------------------------------------------------------------------------------ one entry per charge


def held(world: World, **changes) -> None:
    """Set what says whether a stop is SpotNav's own pause of the charge."""
    world.set(pause=replace(world.facts.pause, **changes))


async def test_load_balancing_pauses_longer_than_the_debounce_stay_one_entry(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """The field case: a charge started by hand at 11:04, paused twice by load balancing (11:07-11:12, 11:19-11:22),
    each pause longer than the debounce, is one entry, as started by hand, until the person's Stop."""
    world = World(hass, store, prices=[100.0] * 11 + [50.0] + [100.0] * 12)
    world.cause = "manual"
    world.at(at(11, 4), charging=True)
    world.at(at(11, 7), register_kwh=101.0)
    held(world, balancing_paused=True)
    world.at(at(11, 7), charging=False)
    world.at(at(11, 10))
    world.at(at(11, 11, 59))
    assert store.closed(CHARGER) == () and world.recorder.session is not None
    held(world, balancing_paused=False)
    world.cause = "manual"  # the regulator's resume gives the charge back as the person's
    world.at(at(11, 12), charging=True)
    world.at(at(11, 19), register_kwh=103.0)
    held(world, balancing_paused=True)
    world.at(at(11, 19), charging=False)
    world.at(at(11, 21, 59))
    held(world, balancing_paused=False)
    world.cause = "other"
    world.at(at(11, 22), charging=True)
    world.at(at(11, 40), register_kwh=105.0)
    held(world, auto_paused=True)  # the person's Stop
    world.at(at(11, 40), charging=False)
    world.at(at(11, 41))
    assert store.closed(CHARGER) == (), "a person's Stop is the end once it has lasted"
    world.at(at(11, 40) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert (done.start, done.end) == (at(11, 4), at(11, 40))
    assert done.started_by == STARTED_MANUAL
    assert done.energy_kwh == pytest.approx(5.0)
    assert done.cost_minor == pytest.approx(5.0 * 50.0)


async def test_two_windows_of_one_plan_are_one_entry(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    held(world, plan_windows=((at(1), at(2)), (at(4), at(5))))
    world.cause = "plan_window"
    world.at(at(1), charging=True)
    world.at(at(2), register_kwh=106.0)
    world.at(at(2, 0, 20), charging=False)  # the window's end
    world.at(at(2, 30))
    world.at(at(3, 59))
    assert store.closed(CHARGER) == ()
    world.cause = "plan_window"
    world.at(at(4), charging=True)
    world.at(at(5), register_kwh=112.0)
    world.at(at(5, 0, 20), charging=False)
    world.at(at(5, 0, 20) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert (done.start, done.end) == (at(1), at(5, 0, 20))
    assert done.started_by == STARTED_PLAN_WINDOW and done.energy_kwh == pytest.approx(12.0)


async def test_the_gap_to_the_next_window_holds_after_a_new_plan_drops_the_window_that_ended(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    held(world, plan_windows=((at(1), at(2)), (at(4), at(5))))
    world.at(at(1), charging=True)
    world.at(at(2), charging=False, register_kwh=106.0)
    world.at(at(2, 1))
    held(world, plan_windows=((at(4, 15), at(5)),))  # new prices, a new plan
    world.at(at(3))
    world.at(at(4, 15), charging=True)
    world.at(at(5), charging=False, connected=False, register_kwh=110.0)

    (done,) = store.closed(CHARGER)
    assert (done.start, done.end) == (at(1), at(5)) and done.energy_kwh == pytest.approx(10.0)


async def test_a_next_window_whose_start_never_takes_ends_the_entry_at_the_last_stop(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    held(world, plan_windows=((at(1), at(2)), (at(4), at(5))))
    world.at(at(1), charging=True)
    world.at(at(2), charging=False, register_kwh=106.0)
    world.at(at(4))
    world.at(at(4, 59))
    assert store.closed(CHARGER) == (), "the next window is open and its start on its way"
    world.at(at(5, 1))
    world.at(at(5, 3))

    (done,) = store.closed(CHARGER)
    assert done.end == at(2)


async def test_a_stop_with_no_window_ending_is_not_held_by_a_window_ahead(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """A charge that stops by itself outside the windows (a car that is done) is not held until tonight's window."""
    world = World(hass, store)
    held(world, plan_windows=((at(22), at(23)),))
    world.at(at(14), charging=True)
    world.at(at(15), charging=False, register_kwh=104.0)
    world.at(at(15) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(15)


async def test_a_persons_stop_then_start_are_two_entries(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.cause = "manual"
    world.at(at(8), charging=True)
    world.at(at(9), register_kwh=104.0)
    held(world, auto_paused=True)
    world.at(at(9), charging=False)
    world.cause = "manual"
    world.at(at(9, 1), charging=True)  # within the debounce: still a new decision
    world.at(at(10), register_kwh=107.0)
    world.at(at(10), charging=False, connected=False)

    first, second = store.closed(CHARGER)
    assert (first.start, first.end, first.energy_kwh) == (at(8), at(9), pytest.approx(4.0))
    assert (second.start, second.end, second.energy_kwh) == (at(9, 1), at(10), pytest.approx(3.0))
    assert first.started_by == second.started_by == STARTED_MANUAL


async def test_a_boost_of_the_chargers_own_while_the_sun_waits_is_an_entry_of_its_own_and_so_is_the_suns_next(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """The sun holds its entry open while it waits for surplus (one entry for a day on the sun). A zappi's boost
    timer charging from the grid at night is not that charge, and the sun's charge the next day is not the boost's."""
    world = World(hass, store)
    world.set(strategy="solar")
    world.cause = "solar"
    world.at(at(11), charging=True)
    world.at(at(12), register_kwh=104.0)
    held(world, solar_waiting=True)
    world.at(at(12), charging=False)
    world.at(at(13))
    world.cause = "solar"
    world.at(at(14), charging=True)  # the surplus is back: the same entry
    world.at(at(15), charging=False, register_kwh=106.0)
    world.at(at(20))

    world.cause = HINT_CHARGER_OWN
    world.at(at(23), charging=True)
    world.cause = HINT_CHARGER_OWN  # told on every look while the boost runs: nothing more is split
    world.at(at(23, 30), register_kwh=111.0)
    world.at(at(23, 30), charging=False)
    world.at(at(23, 45))

    world.cause = "solar"
    world.at(at(23, 50), charging=True)
    world.at(at(23, 55), charging=False, connected=False, register_kwh=112.0)

    sun, boost, sun_again = store.closed(CHARGER)
    assert (sun.started_by, sun.start, sun.end, sun.energy_kwh) == (STARTED_SOLAR, at(11), at(15), pytest.approx(6.0))
    assert (boost.started_by, boost.start, boost.end) == (STARTED_OTHER, at(23), at(23, 30))
    assert boost.energy_kwh == pytest.approx(5.0)
    assert (sun_again.started_by, sun_again.start, sun_again.energy_kwh) == (STARTED_SOLAR, at(23, 50), pytest.approx(1.0))


async def test_a_start_that_changed_nothing_is_not_taken_for_a_later_one(
    hass: HomeAssistant, store: SessionStore
) -> None:
    """A person presses Start on a running charge; a balancing pause later is resumed by the regulator."""
    world = World(hass, store)
    world.at(at(8), charging=True)
    world.cause = "manual"
    world.at(at(8, 30), register_kwh=103.0)
    held(world, balancing_paused=True)
    world.at(at(9), charging=False)
    held(world, balancing_paused=False)
    world.at(at(9, 10), charging=True)
    world.at(at(10), charging=False, connected=False, register_kwh=105.0)

    (done,) = store.closed(CHARGER)
    assert (done.start, done.end) == (at(8), at(10))


async def test_an_unplug_ends_a_held_pause_at_its_stop(hass: HomeAssistant, store: SessionStore) -> None:
    world = World(hass, store)
    world.at(at(8), charging=True)
    held(world, balancing_paused=True)
    world.at(at(9), charging=False, register_kwh=104.0)
    world.at(at(9, 30))
    world.at(at(10), connected=False)

    (done,) = store.closed(CHARGER)
    assert done.end == at(9)


async def test_the_car_ending_the_charge_ends_the_entry_however_the_plan_goes_on(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    held(world, plan_windows=((at(1), at(2)), (at(4), at(5))))
    world.at(at(1), charging=True)
    world.at(at(1, 59), charging=False, register_kwh=106.0)
    held(world, car_ended_at=at(1, 59, 30))
    world.at(at(2, 0, 20))
    world.at(at(2, 0, 20) + timedelta(seconds=END_DEBOUNCE_S))

    (done,) = store.closed(CHARGER)
    assert done.end == at(1, 59)


async def test_the_sun_waiting_for_surplus_holds_the_entry_until_the_charge_goes_again(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    world.set(strategy="solar")
    world.cause = "solar"
    world.at(at(10), charging=True)
    held(world, solar_waiting=True)
    world.at(at(11), charging=False, register_kwh=103.0)
    world.at(at(13))
    held(world, solar_waiting=False)
    world.at(at(13, 30), charging=True)
    world.at(at(14), register_kwh=105.0)
    world.at(at(14), charging=False, connected=False)

    (done,) = store.closed(CHARGER)
    assert (done.start, done.end) == (at(10), at(14)) and done.started_by == STARTED_SOLAR


async def test_a_pause_of_auto_ends_the_suns_and_the_windows_hold_but_not_load_balancings(
    hass: HomeAssistant, store: SessionStore
) -> None:
    world = World(hass, store)
    held(world, solar_waiting=True, plan_windows=((at(1), at(2)), (at(4), at(5))), auto_paused=True)
    world.at(at(1), charging=True)
    world.at(at(2), charging=False, register_kwh=103.0)
    world.at(at(2) + timedelta(seconds=END_DEBOUNCE_S))
    assert len(store.closed(CHARGER)) == 1

    held(world, balancing_paused=True)
    world.at(at(6), charging=True)
    world.at(at(7), charging=False, register_kwh=105.0)
    world.at(at(8))
    assert len(store.closed(CHARGER)) == 1, "load balancing gives a person's charge back"


@pytest.mark.parametrize("unplugged_while_down", [False, True])
async def test_a_restart_in_a_held_pause_resumes_the_same_entry(
    hass: HomeAssistant, store: SessionStore, unplugged_while_down: bool
) -> None:
    world = World(hass, store)
    world.cause = "manual"
    world.at(at(11, 4), charging=True)
    world.at(at(11, 7), register_kwh=101.0)
    held(world, balancing_paused=True)
    world.at(at(11, 7), charging=False)
    world.at(at(11, 8))
    world.at(at(11, 9))
    world.recorder.async_shutdown()
    await store.async_flush()

    reloaded = SessionStore(hass)
    reloaded.set_fiscal_resolver(lambda charger_id, area_id: FiscalChoice())
    await reloaded.async_load()
    world.store = reloaded
    world.recorder = world.build(hass)
    world.clock = at(11, 15)
    world.recorder.async_start()
    assert world.recorder.session is not None and world.recorder.session.start == at(11, 4)
    if unplugged_while_down:
        world.at(at(11, 16), connected=False)
        (done,) = reloaded.closed(CHARGER)
        assert done.end == at(11, 7), "the charge last went at the stop, not at the last look before the restart"
        return
    world.at(at(11, 20))
    held(world, balancing_paused=False)
    world.at(at(11, 22), charging=True)
    world.at(at(11, 40), register_kwh=104.0)
    world.at(at(11, 40), charging=False, connected=False)

    (done,) = reloaded.closed(CHARGER)
    assert (done.start, done.end) == (at(11, 4), at(11, 40)) and done.started_by == STARTED_MANUAL
    assert done.energy_kwh == pytest.approx(4.0)
