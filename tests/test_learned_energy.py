"""The wall energy one percent of a car's battery takes, learned from its charges, and used once trusted."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant

from custom_components.spotnav.planning.auto_settings import DRIVER_MANUAL_KWH
from custom_components.spotnav.planning.learned_energy import (
    Anchor,
    EnergySample,
    EnergySampler,
    fits,
    learned_capacity_kwh,
    learned_from,
    LearnedEnergyStore,
    MIN_CAPACITY_KWH,
    MIN_CAPACITY_SAMPLE_KWH,
    MIN_DELTA_PERCENT,
    parse_stored,
    SocSeen,
    with_learned,
)
from custom_components.spotnav.runtime import preview_for
from custom_components.spotnav.vehicles.soc_estimate import CHARGE_EFFICIENCY

from .relay import serve
from .test_dashboard_api import NOW
from .world import CAPACITY, charger_and_car

#: A car that really charges at 0.80: 77 kWh / 0.8 / 100 = 0.9625 wall kWh per percent.
REAL_EFFICIENCY = 0.80
RATIO = CAPACITY / REAL_EFFICIENCY / 100.0
CAR = "car-one"
START = datetime(2026, 9, 22, 1, tzinfo=timezone.utc)


class Charge:
    """A car charging at `kw` from `soc`, looked at once a minute, its level read every `every` minutes (made
    `age_s` before it is seen), the register posting each minute."""

    def __init__(
        self,
        sampler: EnergySampler,
        *,
        at: datetime = START,
        soc: float = 20.0,
        register: float = 1000.0,
        kw: float = 11.0,
        session: str = "plug_in:1",
        vehicle: str | None = CAR,
        capacity: float | None = CAPACITY,
        ratio: float = RATIO,
        source: str = "vehicle",
    ) -> None:
        self.sampler, self.now, self.soc, self.register = sampler, at, soc, register
        self.kw, self.session, self.vehicle, self.capacity, self.ratio = kw, session, vehicle, capacity, ratio
        self.source = source
        #: When the register last posted: each minute while it posts steadily, else held (`posting`).
        self.posting = True
        self.posted_at = at

    def look(
        self,
        *,
        fresh: bool = True,
        age_s: float = 30.0,
        estimated: bool = False,
        soc: float | None = None,
        charging: bool = True,
    ) -> None:
        made = self.soc - (self.kw if charging else 0.0) * age_s / 3600.0 / self.ratio if soc is None else soc
        if self.posting:
            self.posted_at = self.now
        self.sampler.observe(
            self.now,
            vehicle_id=self.vehicle,
            session=self.session,
            soc=SocSeen(soc_percent=made, age_s=age_s if fresh else 3600.0, estimated=estimated, source=self.source),
            register_kwh=self.register,
            register_posted_at=self.posted_at,
            capacity_kwh=self.capacity,
            charging=charging,
        )

    def run(self, minutes: int, *, read_every: int = 5, charging: bool = True) -> None:
        for minute in range(1, minutes + 1):
            self.now += timedelta(minutes=1)
            if charging:
                kwh = self.kw / 60.0
                self.register += kwh
                self.soc = min(100.0, self.soc + kwh / self.ratio)
            self.look(fresh=minute % read_every == 0, charging=charging)

    def unplug(self) -> None:
        """The charger says the car is unplugged: the plug-in ends."""
        self.now += timedelta(minutes=1)
        self.sampler.observe(
            self.now, vehicle_id=self.vehicle, session=None, soc=SocSeen(None, None, False),
            register_kwh=self.register, register_posted_at=self.now, capacity_kwh=self.capacity, charging=False,
        )

    def to(self, soc: float) -> None:
        """Charge until the level reaches `soc`."""
        minutes = round((soc - self.soc) * self.ratio / self.kw * 60.0)
        self.run(minutes)


def _store(hass: HomeAssistant) -> LearnedEnergyStore:
    return LearnedEnergyStore(hass, "entry")


def _session(sampler: EnergySampler, index: int, **kwargs: Any) -> Charge:
    charge = Charge(sampler, at=START + timedelta(days=index), session=f"plug_in:{index}", **kwargs)
    charge.look()
    charge.to(80.0)
    charge.unplug()
    return charge


def _seen(store: LearnedEnergyStore) -> tuple[EnergySample, ...]:
    """Every sample of the car, the open plug-in's included."""
    learned = store.learned(CAR, CAPACITY)
    return learned.samples + (() if learned.pending is None else (learned.pending,))


# ------------------------------------------------------------------ the rule


def test_bounds_with_and_without_a_battery_size() -> None:
    assert fits(RATIO, CAPACITY), "0.80"
    assert fits(CAPACITY / 100.0, CAPACITY), "1.00"
    assert not fits(CAPACITY / 0.69 / 100.0, CAPACITY), "below 0.70"
    assert not fits(CAPACITY / 1.05 / 100.0, CAPACITY), "above 1.00"
    assert fits(0.5, None) and not fits(0.05, None) and not fits(2.5, None), "5..200 kWh at 0.9"
    assert fits(0.1, None), "9 kWh: a plug-in hybrid"


def test_trusted_with_three_samples_near_their_median() -> None:
    def sample(index: int, ratio: float) -> EnergySample:
        return EnergySample(f"s{index}", ratio * 50.0, 50.0, START + timedelta(days=index))

    two = learned_from(CAR, [sample(0, RATIO), sample(1, RATIO)])
    assert two.kwh_per_percent == pytest.approx(RATIO) and not two.trusted and two.use_kwh_per_percent is None
    three = learned_from(CAR, [sample(0, RATIO), sample(1, RATIO * 1.05), sample(2, RATIO * 0.95)])
    assert three.trusted and three.use_kwh_per_percent == pytest.approx(RATIO)
    spread = learned_from(CAR, [sample(0, RATIO), sample(1, RATIO), sample(2, RATIO * 1.2)])
    assert not spread.trusted, "one of them 20 % off the median"
    many = learned_from(CAR, [sample(index, RATIO * (2.0 if index < 3 else 1.0)) for index in range(8)])
    assert len(many.samples) == 5 and many.kwh_per_percent == pytest.approx(RATIO), "the last five"


def test_one_odd_charge_neither_moves_the_figure_nor_takes_the_trust_away() -> None:
    def sample(index: int, ratio: float) -> EnergySample:
        return EnergySample(f"s{index}", ratio * 50.0, 50.0, START + timedelta(days=index))

    ratios = [RATIO, RATIO * 1.02, RATIO * 0.98, RATIO * 1.6, RATIO, RATIO * 0.5, RATIO * 1.01]
    history = [sample(index, ratio) for index, ratio in enumerate(ratios)]
    for end in range(3, len(history) + 1):
        learned = learned_from(CAR, history[:end])
        assert learned.trusted, f"after {end} plug-ins"
        assert learned.kwh_per_percent == pytest.approx(RATIO, rel=0.02), "the median of those that agree"
    odd = learned_from(CAR, [sample(0, RATIO), sample(1, RATIO * 1.5), sample(2, RATIO * 0.6), sample(3, RATIO)])
    assert not odd.trusted, "two agree, not three"


def test_the_open_plug_ins_sample_waits_for_its_end() -> None:
    def sample(index: int, ratio: float) -> EnergySample:
        return EnergySample(f"s{index}", ratio * 50.0, 50.0, START + timedelta(days=index))

    closed = [sample(0, RATIO), sample(1, RATIO), sample(2, RATIO)]
    for growing in (RATIO * 3.0, RATIO * 0.2, RATIO * 1.05):
        learned = learned_from(CAR, [*closed, sample(3, growing)], open_session="s3")
        assert learned.trusted and learned.kwh_per_percent == pytest.approx(RATIO), "the open one does not count"
        assert learned.pending is not None and learned.pending.id == "s3" and len(learned.samples) == 3
    two = learned_from(CAR, [sample(0, RATIO), sample(1, RATIO), sample(2, RATIO)], open_session="s2")
    assert not two.trusted, "two ended plug-ins"


def test_the_learned_ratio_as_a_battery_size() -> None:
    learned = learned_from(CAR, [EnergySample(f"s{i}", RATIO * 50.0, 50.0, START) for i in range(3)])
    size = with_learned(learned, CAPACITY)
    assert size is not None and size / CHARGE_EFFICIENCY / 100.0 == pytest.approx(RATIO)
    untrusted = learned_from(CAR, [EnergySample("s", RATIO * 50.0, 50.0, START)])
    assert with_learned(untrusted, CAPACITY) == CAPACITY, "a stated size wins over one untrusted sample"
    # Without a stated size, one ended plug-in's sample stands in for it.
    assert with_learned(untrusted, None) == pytest.approx(RATIO * 100.0 * CHARGE_EFFICIENCY)
    assert with_learned(learned_from(CAR, []), None) is None


def test_a_learned_battery_size_for_a_car_whose_size_nobody_states() -> None:
    # The user's car: about 0.83 wall kWh per percent, so about 75 kWh battery-side at the fixed efficiency.
    one = learned_from(CAR, [EnergySample("s1", 29.1, 35.0, START)])
    assert not one.trusted
    assert learned_capacity_kwh(one, None) == pytest.approx(29.1 / 35.0 * 100.0 * CHARGE_EFFICIENCY)
    assert learned_capacity_kwh(one, 80.0) is None, "a stated size always wins"
    # Too little energy (a small battery's 10 %) is not enough on its own.
    small = learned_from(CAR, [EnergySample("s1", MIN_CAPACITY_SAMPLE_KWH - 0.5, 12.0, START)])
    assert learned_capacity_kwh(small, None) is None
    # The open plug-in's own sample waits until it ends.
    pending = learned_from(CAR, [EnergySample("s1", 29.1, 35.0, START)], open_session="s1")
    assert learned_capacity_kwh(pending, None) is None
    # An insane figure (a 400 kWh battery) is never used, even trusted.
    huge = learned_from(CAR, [EnergySample(f"s{i}", 4.5 * 40.0, 40.0, START) for i in range(3)])
    assert huge.trusted and learned_capacity_kwh(huge, None) is None
    assert huge.kwh_per_percent_for(None) == pytest.approx(4.5), "trusted: the need counts on it as before"
    insane_one = learned_from(CAR, [EnergySample("s1", 4.5 * 40.0, 40.0, START)])
    assert insane_one.kwh_per_percent_for(None) is None and with_learned(insane_one, None) is None


def test_a_plug_in_hybrid_s_small_battery_is_learned() -> None:
    """An 8.8 kWh plug-in hybrid whose size nobody states: 15 to 95 % took 7.8 kWh from the wall (0.0975 kWh per
    percent, 8.8 kWh battery-side at the fixed efficiency). Under 10 kWh it used to be thrown away."""
    sample = EnergySample("s1", 7.8, 80.0, START)
    assert fits(sample.kwh_per_percent, None)
    one = learned_from(CAR, [sample])
    assert learned_capacity_kwh(one, None) == pytest.approx(7.8 / 80.0 * 100.0 * CHARGE_EFFICIENCY)
    assert learned_capacity_kwh(one, None) == pytest.approx(8.775)
    trusted = learned_from(CAR, [EnergySample(f"s{i}", 3.9, 40.0, START) for i in range(3)])
    assert trusted.trusted and trusted.kwh_per_percent_for(None) == pytest.approx(0.0975)
    # Still never below 5 kWh: a count that missed most of a charge (2 kWh for 60 points, 3 kWh battery-side).
    assert MIN_CAPACITY_KWH == 5.0
    assert not fits(2.0 / 60.0, None)
    assert learned_capacity_kwh(learned_from(CAR, [EnergySample("s1", 5.0, 100.0, START)]), None) is None


# ------------------------------------------------------------------ the sampler


async def test_three_clean_charges_are_trusted_and_two_are_not(hass: HomeAssistant) -> None:
    store = _store(hass)
    sampler = EnergySampler(store)
    for index in range(2):
        _session(sampler, index)
    learned = store.learned(CAR, CAPACITY)
    assert len(learned.samples) == 2 and not learned.trusted
    assert learned.kwh_per_percent == pytest.approx(RATIO, rel=0.02)
    _session(sampler, 2)
    learned = store.learned(CAR, CAPACITY)
    assert learned.trusted and learned.kwh_per_percent == pytest.approx(RATIO, rel=0.02)
    assert learned.samples[0].delta_percent == pytest.approx(60.0, abs=1.5)


async def test_a_charge_over_several_windows_is_one_sample(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(40.0)
    charge.run(120, charging=False)  # between two windows, the car read now and then
    charge.to(60.0)
    charge.run(60, charging=False)
    charge.to(80.0)
    assert len(_seen(store)) == 1 and store.learned(CAR, CAPACITY).samples == (), "the plug-in is open"
    charge.unplug()
    learned = store.learned(CAR, CAPACITY)
    assert len(learned.samples) == 1 and learned.pending is None
    assert learned.samples[0].delta_percent == pytest.approx(60.0, abs=1.5)
    assert learned.kwh_per_percent == pytest.approx(RATIO, rel=0.02)


async def test_rounded_levels_still_give_the_ratio(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store), soc=20.0)
    charge.look(soc=20.0)
    for _ in range(60):
        charge.run(5, read_every=1000)
        charge.look(soc=float(int(charge.soc - 11.0 * 30 / 3600 / RATIO)))
    charge.unplug()
    assert store.learned(CAR, CAPACITY).kwh_per_percent == pytest.approx(RATIO, rel=0.03)


@pytest.mark.parametrize("end", ["start", "end"])
async def test_a_stale_level_at_either_end_gives_no_sample(hass: HomeAssistant, end: str) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    if end == "start":
        charge.look(fresh=False)
        charge.run(int(60 * RATIO / 11 * 60), read_every=10_000)  # 20 -> 80 with no fresh reading at all
        charge.look()
    else:
        charge.look()
        charge.run(int(60 * RATIO / 11 * 60), read_every=10_000)
        charge.look(fresh=False)
        charge.look(estimated=True)
    assert _seen(store) == ()


async def test_less_than_ten_points_gives_no_sample(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(20.0 + MIN_DELTA_PERCENT - 1.0)
    assert _seen(store) == ()
    charge.to(20.0 + MIN_DELTA_PERCENT + 3.0)
    assert len(_seen(store)) == 1


async def test_a_plug_out_in_the_middle_gives_no_sample(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(28.0)
    charge.session = "plug_in:2"
    charge.to(36.0)
    assert _seen(store) == (), "8 points either side of the plug-out"


async def test_an_unplug_ends_the_stretch(hass: HomeAssistant) -> None:
    """The charger says unplugged; the car is charged elsewhere and read fresh at our charger later, on the same
    plug-in the charger remembers: no sample."""
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(28.0)
    charge.unplug()
    assert store.anchor is None and store.open is None
    charge.soc = 60.0  # charged elsewhere
    charge.run(30)
    assert _seen(store) == (), "no stretch over the unplug, and the 8 and 5 points either side are too few"


async def test_another_source_of_the_level_starts_again(hass: HomeAssistant) -> None:
    """The charger's own reading (ISO 15118) and the car's cloud entity differ: a stretch is read from one."""
    store = _store(hass)
    charge = Charge(EnergySampler(store), source="charger")
    charge.look()
    charge.to(28.0)
    charge.source = "vehicle"
    charge.to(36.0)
    assert _seen(store) == ()
    assert store.anchor is not None and store.anchor.source == "vehicle"
    charge.to(48.0)
    assert len(_seen(store)) == 1


async def test_another_car_or_none_gives_no_sample(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(28.0)
    charge.vehicle = "car-two"
    charge.to(36.0)
    charge.vehicle = CAR
    charge.to(44.0)
    two = store.learned("car-two", CAPACITY)
    assert _seen(store) == () and two.samples == () and two.pending is None
    charge.vehicle = None
    charge.look()
    assert store.anchor is None, "an unidentified car is not one car"
    assert store.learned(None, CAPACITY).trusted is False


async def test_a_register_that_went_back_starts_again(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(28.0)
    charge.register = 0.0
    charge.to(36.0)
    assert _seen(store) == ()


async def test_an_out_of_bounds_sample_is_discarded_and_counted_once(hass: HomeAssistant) -> None:
    store = _store(hass)
    # A car that took 1.6 kWh per percent at 77 kWh: an efficiency of 0.48.
    charge = Charge(EnergySampler(store), ratio=1.6)
    charge.look()
    charge.to(80.0)
    learned = store.learned(CAR, CAPACITY)
    assert learned.samples == () and learned.discarded == 1


async def test_a_new_battery_size_rechecks_the_samples(hass: HomeAssistant) -> None:
    store = _store(hass)
    sampler = EnergySampler(store)
    for index in range(3):
        _session(sampler, index)
    assert store.learned(CAR, CAPACITY).trusted
    # 40 kWh at 0.9625 kWh per percent would be an efficiency of 0.42: none of them fits any more.
    looked = store.learned(CAR, 40.0)
    assert looked.samples == () and looked.discarded == 3 and not looked.trusted
    assert store.learned(CAR, CAPACITY).trusted, "a look drops nothing"
    learned = store.learned(CAR, 40.0, drop=True)
    assert learned.samples == () and learned.discarded == 3 and not learned.trusted
    assert store.learned(CAR, CAPACITY).samples == (), "the need drops them for good"


async def test_without_a_battery_size_the_wide_bounds_apply(hass: HomeAssistant) -> None:
    store = _store(hass)
    sampler = EnergySampler(store)
    for index in range(3):
        _session(sampler, index, capacity=None)
    assert store.learned(CAR, None).trusted


async def test_a_dst_night_counts_real_time(hass: HomeAssistant) -> None:
    """Europe/Stockholm falls back at 03:00 on 25 October 2026: the charge runs across it in local time."""
    store = _store(hass)
    sampler = EnergySampler(store)
    local = datetime(2026, 10, 25, 1, 30, tzinfo=ZoneInfo("Europe/Stockholm"))
    for index in range(3):
        charge = Charge(sampler, at=local + timedelta(minutes=index), session=f"plug_in:{index}")
        charge.look()
        charge.to(80.0)
        charge.unplug()
    learned = store.learned(CAR, CAPACITY)
    assert learned.trusted and learned.kwh_per_percent == pytest.approx(RATIO, rel=0.02)


async def test_a_restart_mid_charge_keeps_the_start(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.look()
    charge.to(50.0)
    assert _seen(store)[0].delta_percent == pytest.approx(30.0, abs=1.5)
    start = store.anchor
    assert start is not None and start.soc_percent == pytest.approx(20.0, abs=1.0)
    hass_storage["spotnav.learned_energy.entry"] = {
        "version": 1, "minor_version": 1, "key": "spotnav.learned_energy.entry", "data": store._to_store(),  # noqa: SLF001
    }
    restarted = _store(hass)
    await restarted.async_load()
    assert restarted.anchor == start and restarted.open == (CAR, "plug_in:1")
    charge.sampler = EnergySampler(restarted)  # a new process: no register values in memory
    charge.to(80.0)
    charge.unplug()
    learned = restarted.learned(CAR, CAPACITY)
    assert len(learned.samples) == 1 and learned.samples[0].delta_percent == pytest.approx(60.0, abs=1.5)


@pytest.mark.parametrize(
    "raw",
    [
        None,
        [],
        "x",
        {"vehicles": []},
        {"vehicles": {"": {"samples": []}}},
        {"vehicles": {"car": {"samples": "no"}}},
        {"vehicles": {"car": {"samples": [{"id": "a", "kwh": -1, "delta_percent": 20, "at": START.isoformat()}]}}},
        {"vehicles": {"car": {"samples": [{"id": "a", "kwh": 10, "delta_percent": 5, "at": START.isoformat()}]}}},
        {"vehicles": {"car": {"samples": [{"id": "a", "kwh": 10, "delta_percent": 20, "at": "yesterday"}]}}},
        {"vehicles": {"car": {"samples": [{"id": "a", "kwh": 1e999, "delta_percent": 20, "at": START.isoformat()}]}}},
        {"vehicles": {"car": {"samples": [{"id": 1, "kwh": 10, "delta_percent": 20, "at": START.isoformat()}]}}},
    ],
)
def test_a_malformed_store_is_ignored(raw: Any) -> None:
    cars, anchor, plug_in = parse_stored(raw)
    assert all(not car.samples for car in cars.values()) and anchor is None and plug_in is None


def test_a_malformed_anchor_is_ignored() -> None:
    good = Anchor(CAR, "plug_in:1", 20.0, START, 1000.0, "vehicle")
    assert parse_stored({"anchor": good.as_dict()})[1] == good
    for broken in (
        {**good.as_dict(), "soc_percent": 120}, {**good.as_dict(), "at": "2026-09-22T01:00:00"},
        {**good.as_dict(), "source": 7}, 3,
    ):
        assert parse_stored({"anchor": broken})[1] is None


@pytest.mark.parametrize("version", [99, "corrupt"])
async def test_a_store_that_cannot_be_read_starts_empty(
    hass: HomeAssistant, hass_storage: dict[str, Any], version: Any, caplog: pytest.LogCaptureFixture
) -> None:
    key = "spotnav.learned_energy.entry"
    hass_storage[key] = "not a store" if version == "corrupt" else {
        "version": version, "minor_version": 1, "key": key, "data": {"vehicles": {}},
    }
    store = _store(hass)
    await store.async_load()
    assert store.learned(CAR, CAPACITY).samples == ()
    assert "learned energy per percent could not be read" in caplog.text


# ------------------------------------------------------------------ the need


def _trusted(store: LearnedEnergyStore, vehicle_id: str, count: int, ratio: float = RATIO) -> None:
    for index in range(count):
        store.put(vehicle_id, EnergySample(f"s{index}", ratio * 50.0, 50.0, START), CAPACITY)


@pytest.mark.usefixtures("offline_relay")
async def test_the_need_for_a_target_follows_the_learned_ratio_once_trusted(
    hass: HomeAssistant, transport: Any
) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, device_id, _ = await charger_and_car(hass, soc_percent="20", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        before = preview.snapshot().proposal.requested_kwh
        assert before == pytest.approx(60.0 * CAPACITY / 100.0 / CHARGE_EFFICIENCY)

        _trusted(preview._learned_energy, device_id, 2)  # noqa: SLF001
        await preview.async_recalculate()
        assert preview.snapshot().proposal.requested_kwh == pytest.approx(before), "two samples are not enough"
        facts = preview.plan_watch_facts()["learned_energy"]
        assert len(facts["samples"]) == 2 and not facts["trusted"] and not facts["used"]

        _trusted(preview._learned_energy, device_id, 3)  # noqa: SLF001
        await preview.async_recalculate()
        assert preview.snapshot().proposal.requested_kwh == pytest.approx(60.0 * RATIO)
        facts = preview.plan_watch_facts()["learned_energy"]
        assert facts["trusted"] and facts["used"] and facts["kwh_per_percent"] == pytest.approx(RATIO, abs=1e-4)
        assert facts["learned_capacity_kwh"] is None, "a stated size: nothing stands in for it"


@pytest.mark.usefixtures("offline_relay")
async def test_a_fixed_amount_is_unchanged(hass: HomeAssistant, transport: Any) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, device_id, _ = await charger_and_car(
            hass, soc_percent="20", amps=16, phases=3, driver=DRIVER_MANUAL_KWH, requested_kwh=20.0
        )
        preview = preview_for(hass, charger.entry_id)
        assert preview.snapshot().proposal.requested_kwh == pytest.approx(20.0)
        _trusted(preview._learned_energy, device_id, 3, ratio=RATIO)  # noqa: SLF001
        await preview.async_recalculate()
        assert preview.snapshot().proposal.requested_kwh == pytest.approx(20.0)
        assert not preview.plan_watch_facts()["learned_energy"]["used"]


@pytest.mark.usefixtures("offline_relay")
async def test_another_cars_learning_is_not_used(hass: HomeAssistant, transport: Any) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, _device_id, _ = await charger_and_car(hass, soc_percent="20", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        _trusted(preview._learned_energy, "someone-else", 3)  # noqa: SLF001
        await preview.async_recalculate()
        assert preview.snapshot().proposal.requested_kwh == pytest.approx(60.0 * CAPACITY / 100.0 / CHARGE_EFFICIENCY)


async def test_a_malformed_store_on_disk_plans_as_before(
    hass: HomeAssistant, hass_storage: dict[str, Any], transport: Any, offline_relay: Any
) -> None:
    hass_storage["spotnav.learned_energy.soc_charger"] = {
        "version": 1, "minor_version": 1, "key": "spotnav.learned_energy.soc_charger",
        "data": {"vehicles": {"x": {"samples": [{"id": 1}]}}, "anchor": "start"},
    }
    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, _, _ = await charger_and_car(hass, soc_percent="20", amps=16, phases=3)
        proposal = preview_for(hass, charger.entry_id).snapshot().proposal
    assert proposal.requested_kwh == pytest.approx(60.0 * CAPACITY / 100.0 / CHARGE_EFFICIENCY)


@pytest.mark.usefixtures("offline_relay")
async def test_a_plan_charge_is_learned_from_at_the_plan_watch(hass: HomeAssistant, transport: Any) -> None:
    """The look at the plan's open window once a minute feeds the sampler: the car's own readings and the register."""
    from homeassistant.util import dt as dt_util  # noqa: PLC0415
    from pytest_homeassistant_custom_component.common import async_fire_time_changed  # noqa: PLC0415

    from .test_learned_power import _record_switch, ATTRIBUTES  # noqa: PLC0415
    from .world import controller_of, REGISTER  # noqa: PLC0415

    serve(transport, rising=True)
    _record_switch(hass)
    with freeze_time(NOW) as frozen:
        charger, device_id, soc_entity = await charger_and_car(hass, soc_percent="40", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        # This switch charger cannot tell a plug-in: one is given, as a charger that reports it would.
        controller_of(hass, charger.entry_id)._plugged_in_at = dt_util.utcnow()  # noqa: SLF001
        register, soc, kw, seen = 1000.0, 40.0, 11.0, 0
        for _step in range(80):
            frozen.tick(timedelta(minutes=1))
            if hass.states.get("switch.wallbox").state == "on":
                register += kw / 60.0
                soc += kw / 60.0 / RATIO
                seen += 1
            hass.states.async_set(REGISTER, f"{register:.3f}", ATTRIBUTES)
            if _step % 5 == 0:
                hass.states.async_set(soc_entity, str(int(soc)), {"device_class": "battery", "unit_of_measurement": "%"})
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
        learned = preview._learned_energy.learned(device_id, CAPACITY)  # noqa: SLF001
    assert seen >= 60, "the plan charged"
    assert learned.samples == (), "the plug-in is open: its sample waits"
    pending = learned.pending
    assert pending is not None and pending.delta_percent >= MIN_DELTA_PERCENT
    assert pending.kwh_per_percent == pytest.approx(RATIO, rel=0.12)


# ------------------------------------------------------------------ the dashboard


@pytest.mark.usefixtures("offline_relay")
@pytest.mark.parametrize("samples", [0, 2, 3])
async def test_the_dashboards_need_is_the_planners(hass: HomeAssistant, transport: Any, samples: int) -> None:
    """The `soc` block's `need_kwh`, and the card's own `(target - value) x capacity / efficiency` from the same
    block, equal the planner's need, with a trusted learned figure and without one."""
    from custom_components.spotnav.api import dashboard as dashboard_api  # noqa: PLC0415

    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, device_id, _ = await charger_and_car(hass, soc_percent="20", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        _trusted(preview._learned_energy, device_id, samples)  # noqa: SLF001
        await preview.async_recalculate()
        planned = preview.snapshot().proposal.requested_kwh
        payload = dashboard_api.serialize_dashboard(dashboard_api.capture_dashboard(hass, charger), can_act=True)
    soc = payload["soc"]
    expected = 60.0 * RATIO if samples >= 3 else 60.0 * CAPACITY / 100.0 / CHARGE_EFFICIENCY
    assert planned == pytest.approx(expected)
    assert soc["need_kwh"] == pytest.approx(planned, abs=0.005)
    card = (soc["target_percent"] - soc["value"]) / 100.0 * soc["capacity_kwh"] / soc["efficiency"]
    assert card == pytest.approx(planned)
    assert 0 < soc["efficiency"] <= 1
    assert soc["efficiency"] == pytest.approx(REAL_EFFICIENCY if samples >= 3 else CHARGE_EFFICIENCY)


def test_the_efficiency_the_card_is_given() -> None:
    from custom_components.spotnav.planning.learned_energy import efficiency_for, target_need  # noqa: PLC0415

    trusted = learned_from(CAR, [EnergySample(f"s{i}", RATIO * 50.0, 50.0, START) for i in range(3)])
    assert efficiency_for(trusted, CAPACITY) == pytest.approx(REAL_EFFICIENCY)
    assert efficiency_for(trusted, None) == CHARGE_EFFICIENCY, "without a battery size the card cannot use it"
    assert target_need(trusted, soc_percent=20.0, capacity_kwh=None, target_percent=80)[1] == pytest.approx(60 * RATIO)
    untrusted = learned_from(CAR, [])
    assert efficiency_for(untrusted, CAPACITY) == CHARGE_EFFICIENCY


# ------------------------------------------------------------------ the estimate between readings


def _meter(hass: HomeAssistant, kwh: float) -> None:
    from .world import REGISTER  # noqa: PLC0415

    hass.states.async_set(
        REGISTER, str(1000.0 + kwh),
        {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"},
    )


@pytest.mark.usefixtures("offline_relay")
@pytest.mark.parametrize("trusted", [False, True])
async def test_a_replan_from_an_estimated_level_keeps_the_learned_figure(
    hass: HomeAssistant, transport: Any, trusted: bool
) -> None:
    """The level carried forward from a stale reading by the energy since counts that energy at the learned figure,
    so the replan's need is the rest of the learned need, not less."""
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        charger, device_id, _ = await charger_and_car(hass, soc_percent="40", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        if trusted:
            _trusted(preview._learned_energy, device_id, 3)  # noqa: SLF001
        await preview.async_recalculate()
        frozen.tick(timedelta(minutes=30))  # the reading is no longer fresh
        delivered = 20.0 * RATIO  # 20 points at the learned figure
        _meter(hass, delivered)
        await hass.async_block_till_done()
        await preview.async_recalculate()
        snapshot = preview.snapshot()
    if trusted:
        assert snapshot.proposal.requested_kwh == pytest.approx(20.0 * RATIO, rel=0.01), "60 % estimated: 20 to go"
    else:
        estimate = 40.0 + delivered * CHARGE_EFFICIENCY / CAPACITY * 100.0
        assert snapshot.proposal.requested_kwh == pytest.approx(
            (80.0 - estimate) * CAPACITY / 100.0 / CHARGE_EFFICIENCY, rel=0.01
        )


async def test_the_estimate_stop_waits_for_the_learned_energy(hass: HomeAssistant) -> None:
    """With a car that takes 0.9625 kWh a percent, the 36.9 kWh that stops a fixed-efficiency estimate at 83 % is
    only 78 %: the stop comes at the energy the learned figure needs."""
    from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service  # noqa: PLC0415

    from custom_components.spotnav.execution.controller import ChargingPlan  # noqa: PLC0415
    from custom_components.spotnav.execution.target_stop import (  # noqa: PLC0415
        ESTIMATE_CONFIRM_WAIT_S,
        ESTIMATE_STOP_MARGIN_PERCENT,
    )

    from .helpers import future_window  # noqa: PLC0415
    from .world import controller_of  # noqa: PLC0415

    with freeze_time(NOW) as frozen:
        charger, device_id, _ = await charger_and_car(hass)
        controller = controller_of(hass, charger.entry_id)
        _trusted(preview_for(hass, charger.entry_id)._learned_energy, device_id, 3)  # noqa: SLF001
        turn_off = async_mock_service(hass, "homeassistant", "turn_off")
        async_mock_service(hass, "homeassistant", "turn_on")
        start, end = future_window()
        await controller.async_install(
            ChargingPlan(start=start, end=end, amps=16, phases=3, target_soc_percent=80.0, vehicle_id=device_id)
        )
        frozen.tick(timedelta(minutes=30))
        _meter(hass, 36.9)  # stops the fixed-efficiency estimate (83 %)
        await hass.async_block_till_done()
        frozen.tick(timedelta(seconds=ESTIMATE_CONFIRM_WAIT_S + 5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert controller.plan is not None and not turn_off, "78 % at the learned figure"
        _meter(hass, (40.0 + 0.5 + ESTIMATE_STOP_MARGIN_PERCENT) * RATIO)
        await hass.async_block_till_done()
        frozen.tick(timedelta(seconds=ESTIMATE_CONFIRM_WAIT_S + 5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert controller.plan is None
        record = controller.target_stop_record
    assert record is not None and record["basis"] == "estimate"
    assert record["soc_percent"] == pytest.approx(80.0 + ESTIMATE_STOP_MARGIN_PERCENT + 0.5, abs=0.3)


# ------------------------------------------------------------------ more of the sampler, the restart, the card


async def test_a_register_that_posts_only_when_it_moves_gives_a_sample_while_idle_at_both_ends(
    hass: HomeAssistant,
) -> None:
    """Before and after the charge the register stands still and posts nothing: the value it held is believed
    while the charger is not charging. While it charges, only steady posts count."""
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.posting = False
    charge.run(12, charging=False)  # plugged in, waiting for the window; the car read every five minutes
    start = store.anchor
    assert start is not None and start.soc_percent == pytest.approx(20.0) and start.kwh == pytest.approx(1000.0)
    charge.posting = True
    charge.to(60.0)
    charge.posting = False
    charge.run(12, charging=False)
    charge.unplug()
    learned = store.learned(CAR, CAPACITY)
    assert len(learned.samples) == 1
    assert learned.samples[0].delta_percent == pytest.approx(40.0, abs=0.5)
    assert learned.kwh_per_percent == pytest.approx(RATIO, rel=0.01)


async def test_a_held_register_is_not_believed_while_charging(hass: HomeAssistant) -> None:
    store = _store(hass)
    charge = Charge(EnergySampler(store))
    charge.posting = False  # a register that books in chunks: its last post is long ago
    charge.run(60)
    assert store.anchor is None and _seen(store) == ()


@pytest.mark.usefixtures("offline_relay")
async def test_a_restart_of_the_charger_keeps_the_stretch(hass: HomeAssistant, transport: Any) -> None:
    from homeassistant.util import dt as dt_util  # noqa: PLC0415
    from pytest_homeassistant_custom_component.common import async_fire_time_changed  # noqa: PLC0415

    from .test_learned_power import _record_switch, ATTRIBUTES  # noqa: PLC0415
    from .world import controller_of, REGISTER  # noqa: PLC0415

    serve(transport, rising=True)
    _record_switch(hass)
    with freeze_time(NOW) as frozen:
        charger, device_id, soc_entity = await charger_and_car(hass, soc_percent="40", amps=16, phases=3)
        plugged_in = dt_util.utcnow()
        controller_of(hass, charger.entry_id)._plugged_in_at = plugged_in  # noqa: SLF001
        state = {"register": 1000.0, "soc": 40.0}

        async def minutes(count: int) -> None:
            for step in range(count):
                frozen.tick(timedelta(minutes=1))
                if hass.states.get("switch.wallbox").state == "on":
                    state["register"] += 11.0 / 60.0
                    state["soc"] += 11.0 / 60.0 / RATIO
                hass.states.async_set(REGISTER, f"{state['register']:.3f}", ATTRIBUTES)
                if step % 5 == 0:
                    hass.states.async_set(
                        soc_entity, str(int(state["soc"])), {"device_class": "battery", "unit_of_measurement": "%"}
                    )
                async_fire_time_changed(hass, dt_util.utcnow())
                await hass.async_block_till_done()

        await minutes(60)
        start = preview_for(hass, charger.entry_id)._learned_energy.anchor  # noqa: SLF001
        assert start is not None and start.vehicle_id == device_id
        await minutes(1)  # past the store's save delay
        assert await hass.config_entries.async_reload(charger.entry_id)
        await hass.async_block_till_done()
        # The charger keeps its last plug-in across a restart (`ChargingController`'s own store) and finds its
        # register again; this test's switch charger is given both again, as `charger_and_car` gave them.
        controller_of(hass, charger.entry_id)._plugged_in_at = plugged_in  # noqa: SLF001
        controller_of(hass, charger.entry_id).energy_register_entity_id = REGISTER
        restarted = preview_for(hass, charger.entry_id)._learned_energy  # noqa: SLF001
        assert restarted.anchor == start, "read back"
        await minutes(50)
        pending = restarted.learned(device_id, CAPACITY).pending
    assert restarted.anchor == start, "the same stretch after the restart"
    assert pending is not None and pending.delta_percent >= MIN_DELTA_PERCENT
    assert pending.delta_percent == pytest.approx(int(state["soc"]) - start.soc_percent, abs=1.0)


@pytest.mark.usefixtures("offline_relay")
async def test_a_larger_battery_size_never_gives_the_card_an_efficiency_above_one(
    hass: HomeAssistant, transport: Any
) -> None:
    from custom_components.spotnav.api import dashboard as dashboard_api  # noqa: PLC0415
    from custom_components.spotnav.runtime import domain_data  # noqa: PLC0415
    from custom_components.spotnav.vehicles import vehicle_properties  # noqa: PLC0415

    serve(transport, rising=True)
    with freeze_time(NOW):
        charger, device_id, _ = await charger_and_car(hass, soc_percent="20", amps=16, phases=3)
        preview = preview_for(hass, charger.entry_id)
        _trusted(preview._learned_energy, device_id, 3)  # noqa: SLF001
        for capacity in (CAPACITY, 92.0, 100.0):
            # 0.9625 kWh per percent means 0.80 at 77 kWh, 0.96 at 92 kWh and 1.04 at 100 kWh.
            await vehicle_properties.async_update_vehicle_properties(
                hass, domain_data(hass).decision_store, device_id, {vehicle_properties.KEY_CAPACITY: capacity}
            )
            await preview.async_recalculate()
            planned = preview.snapshot().proposal.requested_kwh
            soc = dashboard_api.serialize_dashboard(
                dashboard_api.capture_dashboard(hass, charger), can_act=True
            )["soc"]
            assert 0 < soc["efficiency"] <= 1, capacity
            assert soc["need_kwh"] == pytest.approx(planned, abs=0.005), capacity
            if capacity == 100.0:
                assert soc["efficiency"] == CHARGE_EFFICIENCY, "no sample fits: the fixed efficiency"
                assert planned == pytest.approx(60.0 * capacity / 100.0 / CHARGE_EFFICIENCY)
            else:
                assert soc["efficiency"] == pytest.approx(capacity / RATIO / 100.0)
