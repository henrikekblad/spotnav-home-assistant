"""A battery without a plan says why on the card: the reason, and while the size is learnt, how many runs are in hand
(`LearnedBattery.size_runs`, `house_view._battery_block`'s `size_learning`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.spotnav.battery.learned import LearnedBattery, MIN_SAMPLES
from custom_components.spotnav.site.forecast_log import ForecastLog
from custom_components.spotnav.site.house_view import _battery_block, BatteryInputs

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _learned(*kwh: float) -> LearnedBattery:
    return LearnedBattery(samples=[(T0 + timedelta(hours=i), value) for i, value in enumerate(kwh)])


def test_the_runs_in_hand_count_up_to_those_needed() -> None:
    assert MIN_SAMPLES == 3
    assert _learned().size_runs == 0
    assert _learned(9.8).size_runs == 1
    assert _learned(9.8, 10.1).size_runs == 2
    learned = _learned(9.8, 10.1, 10.0)
    assert learned.size_runs == 3 and learned.capacity_kwh is not None


def test_runs_that_disagree_do_not_count() -> None:
    # Three runs, one far off: two agree, no size yet.
    learned = _learned(9.8, 10.1, 25.0)
    assert learned.capacity_kwh is None
    assert learned.size_runs == 2
    # Many agreeing runs never count past those needed.
    assert _learned(*(10.0 for _ in range(8))).size_runs == MIN_SAMPLES


def _block(**over: object) -> dict[str, object]:
    battery = BatteryInputs(
        brand="solis", label="Solis", soc_pct=73.0, usable_kwh=None, management="free", status="no_plan", **over  # type: ignore[arg-type]
    )
    return _battery_block(battery, ForecastLog("Europe/Stockholm"))


def test_the_payload_carries_the_size_learning_only_with_it() -> None:
    block = _block(reason="no_capacity", size_learning=(1, 3))
    assert block["reason"] == "no_capacity"
    assert block["size_learning"] == {"runs": 1, "needed": 3}
    assert _block(reason="no_prices")["size_learning"] is None
