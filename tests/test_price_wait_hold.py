"""A charge the charger begins by itself while Auto waits for prices still to be published is held.

The case from the field (5 Dec 2026, an OCPP charger that starts by itself at plug-in): the car was plugged in at noon,
Auto's answer was to wait for the next days' prices (`waiting_for_publication`, the history showing them much cheaper),
so there was no plan and no window. The hold of a charge that starts by itself only looked at a plan's windows ahead:
with none, nothing held it, the charge was the charger's own and ran at whatever load balancing gave it until a person
pressed Stop.

Now a wait for prices counts as windows ahead not yet known: the self-started charge is stopped once per plug-in, as
outside a plan's windows, whichever comes first, the charge or Auto's answer. A start after that hold is a person's
override, as ever. A person's Start, and Auto paused by a person, are never held.

Real price repository, settings store, preview, execution boundary and charging controller; the wire, the clock and
the controller's window timers are the doubles. The charge-ownership core decides, and a test fails on any decision
it could not take (`conftest`).
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone

import pytest

from homeassistant.util import dt as dt_util

from .harness import Session
from .relay import SE4, Clock, hold_history, index_listing, serve

pytestmark = pytest.mark.usefixtures("offline_relay")

#: Thursday 2026-10-01, 20:00 in Stockholm (CEST, UTC+2): today's and Friday's prices are published.
THURSDAY = datetime(2026, 10, 1, 18, 0, tzinfo=timezone.utc)
TODAY_DATE = date(2026, 10, 1)
FRIDAY = date(2026, 10, 2)
SUNDAY = date(2026, 10, 4)
#: Sunday's night hours, in the profile's local weekday-hour: much cheaper than anything published.
SUNDAY_NIGHT = {(7, hour): 0.03 for hour in range(8)}


@pytest.fixture(autouse=True)
def thursday_evening(clock: Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    clock.now = THURSDAY
    monkeypatch.setattr(dt_util, "utcnow", lambda *_args, **_kwargs: clock())


def _publish(session: Session) -> None:
    """Today and Friday published, and four weeks of history in which Sunday night is cheap."""
    transport = session.transport
    serve(transport, days=(TODAY_DATE, FRIDAY))
    transport.serve("/v1/index.json", 200, index_listing(SE4, [TODAY_DATE.isoformat(), FRIDAY.isoformat()]))
    hold_history(session.repository, to=TODAY_DATE.isoformat(), cheap=SUNDAY_NIGHT)


async def _wait_for_prices(session: Session) -> None:
    """Auto's answer: wait for Sunday's prices, nothing to install."""
    snapshot = await session.set_auto(departure=time(8, 0), departure_date=SUNDAY, requested_kwh=5.0)
    assert (snapshot.state, snapshot.reason) == ("waiting_for_publication", "waiting_for_history")
    assert session.controller.plan is None


async def _charger_reports(session: Session, state: str) -> None:
    session.hass.states.async_set(session.charge_control, state)
    await session.hass.async_block_till_done()


async def test_a_self_start_while_auto_waits_for_prices_is_held(session: Session) -> None:
    _publish(session)
    await _wait_for_prices(session)

    await _charger_reports(session, "on")  # the charger starts by itself at plug-in

    assert len(session.off_calls) == 1, "held as outside a plan's windows"
    assert session.on_calls == []


async def test_a_self_start_before_autos_answer_is_held_when_the_wait_is_known(session: Session) -> None:
    """The field's order: the charger reports its own charge a moment before Auto's first answer for the car."""
    _publish(session)
    await _charger_reports(session, "on")
    assert session.off_calls == [], "no plan and no wait known yet: nothing to hold for"

    await _wait_for_prices(session)
    await session.hass.async_block_till_done()

    assert len(session.off_calls) == 1, "held once the wait is known"


async def test_a_start_after_the_hold_is_a_persons_override(session: Session) -> None:
    _publish(session)
    await _wait_for_prices(session)
    await _charger_reports(session, "on")
    await _charger_reports(session, "off")  # the charger obeys
    assert len(session.off_calls) == 1

    await _charger_reports(session, "on")  # started again, by nobody here
    await _wait_for_prices(session)  # Auto answers the same again
    await session.hass.async_block_till_done()

    assert len(session.off_calls) == 1, "a start after the hold is a person's; never stopped again"
    assert session.controller.hold_overridden is True


async def test_a_persons_start_while_auto_waits_is_not_held(session: Session) -> None:
    _publish(session)
    await _wait_for_prices(session)

    await session.executor.async_manual_start()
    await _charger_reports(session, "on")
    await _wait_for_prices(session)
    await session.hass.async_block_till_done()

    assert len(session.on_calls) == 1 and session.off_calls == []


async def test_nothing_is_held_while_auto_is_paused(session: Session) -> None:
    _publish(session)
    await _wait_for_prices(session)
    await session.executor.async_pause()

    await _charger_reports(session, "on")

    assert session.off_calls == []



async def _held(session: Session) -> None:
    """Auto waits, the charger starts by itself, the hold stops it and the charger obeys."""
    _publish(session)
    await _wait_for_prices(session)
    await _charger_reports(session, "on")
    await _charger_reports(session, "off")
    assert len(session.off_calls) == 1 and session.on_calls == []


async def _fire_due(session: Session) -> None:
    for timer in list(session.timers.pending):
        if timer.when <= session.clock():
            timer.fire()
    await session.hass.async_block_till_done()


async def test_a_wait_that_ends_with_no_plan_gives_the_held_charge_back(session: Session) -> None:
    """Better charged at today's prices than not charged by the departure: an answer with no plan (here the settings
    lost their current) ends the price wait's hold through the ordinary start."""
    await _held(session)

    snapshot = await session.set_auto(departure=time(8, 0), departure_date=SUNDAY, amps=None)
    await session.hass.async_block_till_done()

    assert snapshot.state != "waiting_for_publication" and session.controller.plan is None
    assert len(session.on_calls) == 1, "the held charge is started again"
    await _charger_reports(session, "on")
    assert len(session.off_calls) == 1, "and nothing holds it again"


async def test_a_wait_that_ends_with_a_plan_keeps_the_charge_held_until_its_window(session: Session) -> None:
    await _held(session)

    # Tomorrow morning, on the prices known: a plan whose window is tonight.
    await session.set_auto(departure=time(8, 0), departure_date=None, requested_kwh=5.0)
    plan = session.controller.plan
    assert plan is not None and plan.windows[0][0] > session.clock()
    await session.hass.async_block_till_done()
    assert session.on_calls == [], "held until the plan's window"

    session.clock.now = plan.windows[0][0]
    await _fire_due(session)

    assert len(session.on_calls) == 1, "the window starts it"


async def test_a_persons_stop_is_not_released_by_a_wait_that_ends(session: Session) -> None:
    await _held(session)
    await session.executor.async_manual_stop()

    await session.set_auto(departure=time(8, 0), departure_date=SUNDAY, amps=None)
    await session.hass.async_block_till_done()

    assert session.on_calls == [], "the person's Stop holds"
