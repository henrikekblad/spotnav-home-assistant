"""A site on 230 V between phases (an IT network, no neutral) whose meter does not measure one line's current. A
two-element (Aron) meter measures L1 and L3 against L2 and reports L2 as 0 V and about 0 A, though L2 carries current
all the same: with no neutral its current is the sum of the other two as vectors, up to |I1| + |I3|. Read as it is,
that line would look like free room for every load on it. So while one is seen, the site's measurement is unusable
(`invalid_measurements`, `REASON_UNMEASURED_PHASE`): load balancing holds as for a lost meter (the chargers stepped to
their lowest current, a DC charger too), and the home battery and the other loads are given nothing from the grid, as
for a split-phase site (`split_phase.py`). One Repairs issue names the line and what showed it.

Only on a three-phase site set to 230 V between phases that balances loads (a direct or derived measurement and a
main fuse set); a site on 400 V is never judged, whatever it reads. Two signs, either holds:

* **Voltage** (a derived site): one phase's voltage entity reads `UNMEASURED_V` or less, fresh, while the other two
  read `LIVE_V` or more. Held at once; such a site was already unusable (0 V is no voltage), now with the reason.
* **A three-phase charger** drawing `CHARGER_DRAW_A` or more on each of its phases, by its own measured current, while
  the site's meter reads `UNMEASURED_A` or less on one phase and `OTHERS_A` or more on the other two, all fresh,
  without a break for `CONFIRM_S`. A charger on three phases loads every line, whichever way it is wired, so a line
  read as nothing then is a line not measured. A phase that is idle on its own (a normal site, or loads between the
  other two lines only) never shows this: the charger's draw is on it.

The hold ends only once the line read live again (a voltage of `LIVE_V` or more where a voltage showed it, a current of
`RELEASE_A` or more where a charger did) and no sign has been seen for `RELEASE_S`: a two-element meter's line never
reads live, so its hold stays for as long as SpotNav runs. It is not stored: after a restart it is judged again (at once
by a voltage, on the next three-phase charge by a charger)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Mapping
from typing import Any, Final, TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from ...const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_DERIVED_ENTITIES,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
    UNMEASURED_PHASE_SITE_ISSUE,
)
from ...core.electric import stored_voltage_between_phases_v
from ..site_capacity import PHASES, PhaseName, PhaseValue, derived_phase_current
from .state import UnmeasuredSign

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs

#: The voltage between phases (V) of the networks judged: an IT network's 230 V.
IT_VOLTS_BETWEEN_PHASES: Final = 230.0
#: A phase's voltage at or below this (V) is a line the meter does not read.
UNMEASURED_V: Final = 50.0
#: A voltage at or above this (V) is a live line.
LIVE_V: Final = 180.0
#: A site phase's |I| at or below this (A) is a line read as nothing.
UNMEASURED_A: Final = 0.5
#: The other two site phases must each read at least this (A): they carry the charger's draw.
OTHERS_A: Final = 1.0
#: A three-phase charger's own current on each of its phases (A) that loads every line.
CHARGER_DRAW_A: Final = 4.0
#: How long the charger's sign must hold without a break (s): a moment's cancellation by the sun is no sign.
CONFIRM_S: Final = 120.0
#: A current at or above this (A) on the held line is the line read live again.
RELEASE_A: Final = 1.0
#: How long no sign must have been seen, with the line read live meanwhile, before the hold ends (s).
RELEASE_S: Final = 600.0
#: The issue's text where a charger showed it (the same issue id).
UNMEASURED_PHASE_CHARGER_KEY: Final = f"{UNMEASURED_PHASE_SITE_ISSUE}_charger"

def unmeasured_issue_id(entry_id: str) -> str:
    return f"{UNMEASURED_PHASE_SITE_ISSUE}_{entry_id}"


def voltage_sign(volts: Mapping[str, float | None]) -> PhaseName | None:
    """The one phase reading `UNMEASURED_V` or less while the other two read `LIVE_V` or more, else `None`."""
    if any(volts.get(phase) is None for phase in PHASES):
        return None
    low: list[PhaseName] = [phase for phase in PHASES if float(volts[phase] or 0.0) <= UNMEASURED_V]
    live = [phase for phase in PHASES if float(volts[phase] or 0.0) >= LIVE_V]
    return low[0] if len(low) == 1 and len(live) == 2 else None


def current_sign(amps: Mapping[str, float | None]) -> PhaseName | None:
    """With a three-phase charger drawing on every line: the one site phase reading `UNMEASURED_A` or less while the
    other two read `OTHERS_A` or more, else `None`."""
    if any(amps.get(phase) is None for phase in PHASES):
        return None
    low: list[PhaseName] = [phase for phase in PHASES if abs(float(amps[phase] or 0.0)) <= UNMEASURED_A]
    loaded = [phase for phase in PHASES if abs(float(amps[phase] or 0.0)) >= OTHERS_A]
    return low[0] if len(low) == 1 and len(loaded) == 2 else None


def _fresh(value: PhaseValue | None, max_age_s: float) -> float | None:
    """A reading's value where usable and heard within `max_age_s` (its update or its last report), else `None`."""
    if value is None or value.value is None or value.problem is not None:
        return None
    ages = [age for age in (value.age_s, value.report_age_s) if age is not None]
    return value.value if ages and min(ages) <= max_age_s else None


@callback
def async_delete_unmeasured_phase_issue(hass: HomeAssistant, entry_id: str) -> None:
    with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
        ir.async_delete_issue(hass, DOMAIN, unmeasured_issue_id(entry_id))


class UnmeasuredPhase(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _judges_unmeasured_phase(self) -> bool:
        """Whether the site is one a line not measured is looked for on: three phases on 230 V between them that
        balance loads (`_load_balances`)."""
        return (
            self._load_balances()
            and stored_voltage_between_phases_v(self.config) == IT_VOLTS_BETWEEN_PHASES
            and self.site_phases == PHASES
        )

    def _site_phase_amps(self) -> dict[str, float | None]:
        """The site meter's fresh |I| per phase as the site reads it (`None` where unusable or old)."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            direct = self._read_direct_entities()
            return {phase: _fresh(direct.get(phase), max_age_s) for phase in PHASES}
        derived = self._read_derived_entities()
        amps: dict[str, float | None] = {}
        for phase in PHASES:
            current = derived_phase_current(derived.get(phase))
            reading = PhaseValue(current.value, current.age_s, current.problem, report_age_s=current.report_age_s)
            amps[phase] = _fresh(reading, max_age_s)
        return amps

    def _charger_on_every_line(self) -> str | None:
        """A charger reckoned on three phases whose own measured current reads `CHARGER_DRAW_A` or more on each, fresh,
        else `None`."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            if self.reckoned_phases(charger_entry_id)[0] != 3:
                continue
            measured = self.charger_measured_current(charger_entry_id)
            if measured is None:
                continue
            draws = [_fresh(measured.get(phase), max_age_s) for phase in PHASES]
            if all(draw is not None and abs(draw) >= CHARGER_DRAW_A for draw in draws):
                return charger_entry_id
        return None

    def _unmeasured_sign_now(self, amps: Mapping[str, float | None], volts: Mapping[str, float | None]) -> UnmeasuredSign | None:
        """The sign seen on the readings now (see the module); the charger's not yet confirmed."""
        entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        phase = voltage_sign(volts)
        if phase is not None:
            return UnmeasuredSign(phase, "voltage", str((entities.get(phase) or {}).get("voltage") or phase))
        charger = self._charger_on_every_line()
        phase = current_sign(amps) if charger is not None else None
        return None if phase is None or charger is None else UnmeasuredSign(phase, "charger", charger)

    def _unmeasured_phase(self) -> bool:
        """Whether the site is held for a line its meter does not measure (see the module)."""
        if not self._judges_unmeasured_phase():
            if self._unmeasured is not None:
                _LOGGER.info("SpotNav site %s is no longer judged for a line not measured; load balancing runs again", self.entry_id)
            self._unmeasured = self._unmeasured_candidate = None
            self._unmeasured_since = self._unmeasured_seen_at = None
            self._unmeasured_live = False
            return False
        now = self._yield_now()
        derived = self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DERIVED
        volts = self._derived_supply_volts() if derived else {}
        amps = self._site_phase_amps()
        sign = self._unmeasured_sign_now(amps, volts)
        if sign is not None and sign.how == "charger":
            # The charger's sign counts once it held, on the same line, without a break for `CONFIRM_S`.
            if self._unmeasured_candidate != sign.phase:
                self._unmeasured_candidate, self._unmeasured_since = sign.phase, now
            if self._unmeasured_since is None or now - self._unmeasured_since < CONFIRM_S:
                sign = None
        elif sign is None:
            self._unmeasured_candidate = self._unmeasured_since = None
        if sign is not None:
            if self._unmeasured is None or self._unmeasured.phase != sign.phase:
                _LOGGER.warning(
                    "SpotNav site %s is on 230 V between phases and %s is not measured (%s): its meter reads it as "
                    "nothing though it carries current, so load balancing is held and nothing is taken from the grid "
                    "for the battery or other loads",
                    self.entry_id,
                    sign.phase,
                    f"0 V on {sign.by}" if sign.how == "voltage" else f"no current while {sign.by} draws on all three",
                )
            self._unmeasured, self._unmeasured_seen_at, self._unmeasured_live = sign, now, False
            return True
        held = self._unmeasured
        if held is None:
            return False
        if held.how == "voltage":
            reading = volts.get(held.phase)
            live = reading is not None and reading >= LIVE_V
        else:
            reading = amps.get(held.phase)
            live = reading is not None and abs(reading) >= RELEASE_A
        self._unmeasured_live = self._unmeasured_live or live
        if self._unmeasured_live and self._unmeasured_seen_at is not None and now - self._unmeasured_seen_at >= RELEASE_S:
            _LOGGER.info("SpotNav site %s: %s reads live again; load balancing runs again", self.entry_id, held.phase)
            self._unmeasured = self._unmeasured_seen_at = None
            self._unmeasured_live = False
            return False
        return True

    def _sync_unmeasured_phase_issue(self) -> None:
        """The Repairs issue of `_unmeasured_phase`: raised once while it holds (again where the line or the sign
        changes), deleted once it ends."""
        if self._closed:
            return
        held = self._unmeasured
        said: UnmeasuredSign | bool = held if held is not None else False
        if said == self._unmeasured_issue_raised:
            return
        self._unmeasured_issue_raised = said
        if held is None:
            async_delete_unmeasured_phase_issue(self.hass, self.entry_id)
            return
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        placeholders = {"site": self.entry_id if site is None else site.title, "phase": held.phase}
        if held.how == "voltage":
            key = UNMEASURED_PHASE_SITE_ISSUE
            placeholders["entity"] = held.by
        else:
            key = UNMEASURED_PHASE_CHARGER_KEY
            charger = self.hass.config_entries.async_get_entry(held.by)
            placeholders["charger"] = held.by if charger is None else charger.title
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                unmeasured_issue_id(self.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=key,
                translation_placeholders=placeholders,
            )
