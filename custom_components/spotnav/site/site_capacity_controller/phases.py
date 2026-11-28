"""The site's phases: all three, or L1 alone on a single-phase site or one whose L2 and L3 read no supply for the hold
(released once either reads live); a single-phase site's charger drawing on more than one phase and its Repairs
issue; and the phase each charger is reckoned on, an "Automatic" single-phase charger followed to the phase it draws
on."""

from __future__ import annotations

import contextlib
import json
import logging
import math
from collections.abc import Mapping
from typing import Any, Literal

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import (
    DOMAIN,
    SINGLE_PHASE_SITE_CONFLICT_ISSUE,
    CONF_CHARGER_ENTRY_IDS,
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_MAX_AGE_S,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_PHASE_WIRING,
    CONF_SITE_CURRENT_SOURCE,
    DEFAULT_MAX_AGE_S,
    MEASUREMENT_MODE_DERIVED,
)
from ...core.electric import site_phase_count
from ...runtime import controller_for
from ..site_detection import (
    DEAD_PHASE_BELOW_V,
    DEAD_PHASE_HOLD_S,
    DEAD_PHASE_IDLE_A,
    DEAD_PHASE_IDLE_W,
    LIVE_PHASE_A,
    PHASE_CONFLICT_HOLD_S,
)
from ..measurement_source import source_from_dict
from ..auto_phase import AutoPhaseTracker, drawn_phase
from ..site_capacity import (
    classify_current,
    classify_power,
    DirectPhaseMeasurement,
    PhaseName,
    PHASES,
    phases_of,
    SiteCapacityResult,
)

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs

#: The key in the single-phase conflict issue's data that holds the site's settings it was raised on
#: (`_phase_settings_key`).
_ISSUE_SETTINGS = "settings"


def phase_conflict_issue_id(entry_id: str) -> str:
    """The id of the site's single-phase conflict issue in Repairs."""
    return f"{SINGLE_PHASE_SITE_CONFLICT_ISSUE}_{entry_id}"


@callback
def async_delete_phase_conflict_issue(hass: HomeAssistant, entry_id: str) -> None:
    """The site's single-phase conflict issue, gone for good: the site is removed or disabled. A reload and Home
    Assistant's stop leave it; the site's next run takes it over (`_adopt_phase_conflict_issue`)."""
    with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
        ir.async_delete_issue(hass, DOMAIN, phase_conflict_issue_id(entry_id))


class Phases:
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    @property
    def site_phases(self) -> tuple[PhaseName, ...]:
        """The site's phases as the last recompute judged them (`_judge_site_phases`; judged now before the first),
        read the same everywhere in between and moving nothing on."""
        phases = self._site_phases
        if phases is None:
            phases = self._site_phases = self._judge_site_phases()
        return phases

    def _judge_site_phases(self) -> tuple[PhaseName, ...]:
        """The site's phases: L1 alone on a single-phase site (its meter measures L1 alone,
        `core.electric.site_phase_count`, or a derived site's L2 and L3 have no supply, `_dead_other_phases`), else
        all three."""
        if site_phase_count(self.config) == 1 or self._dead_other_phases():
            return phases_of(1)
        return PHASES

    def dead_phases_snapshot(self) -> dict[str, Any]:
        """For the diagnostics: whether a derived site's L2 and L3 are held as without supply (`_dead_other_phases`),
        since when, whether the site runs on L1 for it now, and whether L2 or L3 was seen live since the start."""
        return {
            "held": self._dead_phases_held,
            "since": None if self._dead_phases_held_at is None else self._dead_phases_held_at.isoformat(),
            "on_l1_now": self._dead_phases_held
            and site_phase_count(self.config) != 1
            and self.site_phases == phases_of(1),
            "other_phase_seen_live": self._other_phase_seen_live,
        }

    def _dead_other_phases(self) -> bool:
        """Whether a derived site's L2 and L3 are taken to have no supply while L1 has (an integration that makes all
        three phases' entities on a single-phase supply: hass-victron on a single-phase GX), so the site runs on L1.

        The readings now must say so (`_other_phases_now`), and must have said so without a break for
        `DEAD_PHASE_HOLD_S` (at least twice the site's maximum age) once since the start: a three-phase meter that
        reads 0 on L2 and L3 for a moment (a restart with L1 read first, a failed poll written as 0, a template's
        default) is still a three-phase site, whose phases are then missing and never left unwatched. After that
        the evidence counts at once whenever it is read again. It never counts once L2 or L3 was seen live since
        the start (its voltage read, or a charger drawing on more than one phase): a supply that had three phases
        has them still, whatever its meter reads now."""
        now_s = self._yield_now()
        evidence = self._other_phases_now()
        if evidence == "live" or self._charger_on_several_phases():
            self._other_phase_seen_live = True
        if self._other_phase_seen_live:
            if self._dead_phases_held:
                _LOGGER.warning(
                    "SpotNav site %s: L2 or L3 reads live again, so the site is watched on all three phases again",
                    self.entry_id,
                )
            self._dead_phases_since = None
            self._dead_phases_held = False
            self._dead_phases_held_at = None
            return False
        if evidence != "dead":
            if not self._dead_phases_held:
                self._dead_phases_since = None
            return False
        if self._dead_phases_held:
            return True
        if self._dead_phases_since is None:
            self._dead_phases_since = now_s
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        if now_s - self._dead_phases_since >= max(DEAD_PHASE_HOLD_S, 2.0 * max_age_s):
            self._dead_phases_held = True
            self._dead_phases_held_at = dt_util.utcnow()
            _LOGGER.warning(
                "SpotNav site %s is set up with three phases, but L2 and L3 read no voltage and draw nothing: the "
                "site is held as single-phase and watched on L1 alone until L2 or L3 reads live or Home Assistant "
                "restarts",
                self.entry_id,
            )
        return self._dead_phases_held

    def _single_phase_conflict(self) -> bool:
        """Whether the site is set up as single-phase (its meter measures L1 alone, `core.electric.site_phase_count`)
        while a charger of it is measured drawing on more than one phase: the house then has phases the site does
        not watch, and a fuse on L2 or L3 could be overloaded unseen. It stands once a charger has read so without a
        break for `PHASE_CONFLICT_HOLD_S`, and from then until the site's settings change (L2 and L3 added, or the
        charger's measured current corrected): the site's measurement is unusable meanwhile (`_build_config`), so
        every charger is held as for a lost meter and nothing else is allocated on the site. A conflict the run before this
one judged (a reload that left its Repairs issue, `_adopt_phase_conflict_issue`) stands from the first recompute while
the settings are those it was raised on (`_phase_conflict_issue_carried`), not only once this run has judged it
again."""
        config_id = self._phase_settings_key()
        if self._phase_conflict_config != config_id or site_phase_count(self.config) != 1:
            self._phase_conflict_config = config_id
            self._phase_conflict_since = None
            self._phase_conflict_charger = None
            if site_phase_count(self.config) != 1:
                return False
        if self._phase_conflict_charger is not None:
            return True
        if self._phase_conflict_issue_carried():
            # Judged by the run before this one (a reload) on the settings the site has now: it stands from this run's
            # first recompute, and goes as one judged here does, once a setting it was judged on changes.
            return True
        charger_entry_id = self._charger_drawing_on_several_phases()
        if charger_entry_id is None:
            self._phase_conflict_since = None
            return False
        now_s = self._yield_now()
        if self._phase_conflict_since is None:
            self._phase_conflict_since = now_s
        if now_s - self._phase_conflict_since < PHASE_CONFLICT_HOLD_S:
            return False
        self._phase_conflict_charger = charger_entry_id
        _LOGGER.warning(
            "SpotNav site %s is set up as single-phase (L1 only), but charger %s draws on more than one phase: "
            "the site's chargers are held and nothing else is allocated until L2 and L3 are added in the site's "
            "settings",
            self.entry_id,
            charger_entry_id,
        )
        return True

    def _phase_settings_key(self) -> str:
        """The settings `_single_phase_conflict` is judged on, as one comparable value: the site's measurement (its
        mode and entities, which say how many phases it has) and its chargers' wiring and measured currents."""
        return json.dumps(
            [
                self.config.get(key)
                for key in (
                    CONF_MEASUREMENT_MODE,
                    CONF_SITE_CURRENT_SOURCE,
                    CONF_DIRECT_ENTITIES,
                    CONF_DERIVED_ENTITIES,
                    CONF_PHASE_WIRING,
                    CONF_CHARGER_ENTRY_IDS,
                )
            ],
            sort_keys=True,
            default=str,
        )

    def _adopt_phase_conflict_issue(self) -> None:
        """A run of the site before this one (a reload) left its single-phase conflict issue standing: taken over, with
        the settings it was raised on, so it stays while the site keeps them (`_phase_conflict_issue_carried`), and the
        conflict with it: the chargers are held from the first recompute (`_single_phase_conflict`)."""
        issue = None
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            issue = ir.async_get(self.hass).async_get_issue(DOMAIN, phase_conflict_issue_id(self.entry_id))
        if issue is None:
            return
        self._phase_conflict_issue_raised = True
        settings = (issue.data or {}).get(_ISSUE_SETTINGS)
        self._phase_conflict_issue_settings = settings if isinstance(settings, str) else None
        if self._phase_conflict_issue_carried():
            _LOGGER.warning(
                "SpotNav site %s is set up as single-phase (L1 only), but a charger drew on more than one phase before "
                "the reload: the site's chargers stay held and nothing else is allocated until L2 and L3 are added in "
                "the site's settings",
                self.entry_id,
            )

    def _phase_conflict_issue_carried(self) -> bool:
        """Whether the issue standing was raised on the settings the site has now, by a run before this one that this
        run has not judged again yet (`PHASE_CONFLICT_HOLD_S`): the conflict stands until those settings change."""
        settings = self._phase_conflict_issue_settings
        return settings is not None and settings == self._phase_settings_key() and site_phase_count(self.config) == 1

    def _sync_phase_conflict_issue(self) -> None:
        """The Repairs issue of `_single_phase_conflict`: raised once while it stands, gone once the site's settings
        resolve it. A shutdown leaves it as it is: a reload's next run takes it over and keeps it while the settings
        are those it was raised on, also before that run has judged the conflict again; a removal or a disabling of the
        site deletes it (`async_delete_phase_conflict_issue`)."""
        if self._closed:
            return
        charger_entry_id = self._phase_conflict_charger
        if charger_entry_id is None:
            if self._phase_conflict_issue_raised and not self._phase_conflict_issue_carried():
                self._phase_conflict_issue_raised = False
                self._phase_conflict_issue_settings = None
                async_delete_phase_conflict_issue(self.hass, self.entry_id)
            return
        if self._phase_conflict_issue_raised:
            return
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        charger = self.hass.config_entries.async_get_entry(charger_entry_id)
        self._phase_conflict_issue_raised = True
        self._phase_conflict_issue_settings = self._phase_settings_key()
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                phase_conflict_issue_id(self.entry_id),
                data={_ISSUE_SETTINGS: self._phase_conflict_issue_settings},
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=SINGLE_PHASE_SITE_CONFLICT_ISSUE,
                translation_placeholders={
                    "site": self.entry_id if site is None else site.title,
                    "charger": charger_entry_id if charger is None else charger.title,
                },
            )

    def _charger_on_several_phases(self) -> bool:
        """Whether a charger of the site reads a current (above `LIVE_PHASE_A`, fresh) on more than one of its phases
        now: the supply then has more than one phase, whatever the site's meter reads."""
        return self._charger_drawing_on_several_phases() is not None

    def _charger_drawing_on_several_phases(self) -> str | None:
        """The first charger of the site that reads a current (above `LIVE_PHASE_A`, fresh) on more than one of its
        phases now, or `None`."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        phase_wiring: Mapping[str, Any] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            wiring = phase_wiring.get(charger_entry_id) or {}
            source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
            if source is None or source.kind == "power":
                # A power is spread over three phases by reckoning: it says nothing of the phases drawn on.
                continue
            measured = self._read_charger_measured_current(wiring)
            if measured is None:
                continue
            drawing = 0
            for phase in PHASES:
                value = measured.get(phase)
                if value is None or value.value is None or value.problem is not None:
                    continue
                ages = [age for age in (value.age_s, value.report_age_s) if age is not None]
                if ages and min(ages) <= max_age_s and abs(value.value) > LIVE_PHASE_A:
                    drawing += 1
            if drawing > 1:
                return str(charger_entry_id)
        return None

    def _other_phases_now(self) -> Literal["dead", "live"] | None:
        """What a derived site's readings say of L2 and L3 now. `dead`: each one's own voltage reads below
        `DEAD_PHASE_BELOW_V` and its power (and current, where read) about nothing, fresh, and L1's voltage reads
        above it. `live`: the voltage of one of them reads at or above it, fresh. `None`: neither (a phase whose
        readings are missing or unknown is no evidence: on a three-phase meter that is a phase unread, which the
        site reports and never leaves unwatched)."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return None
        entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))

        def reading(entity_id: Any, kind: str = "voltage") -> float | None:
            state = self._state_or_none(entity_id) if isinstance(entity_id, str) and entity_id else None
            if state is None:
                return None
            unit = state.attributes.get("unit_of_measurement")
            if kind == "voltage":
                # 0 V is the evidence looked for, which the voltage's own check refuses as no reading.
                try:
                    value: float | None = float(state.state)
                except (TypeError, ValueError):
                    return None
                problem = None if str(unit or "").strip().lower() == "v" else "invalid"
            else:
                classify = classify_power if kind == "power" else classify_current
                value, problem = classify(state.state, unit)
            if value is None or problem is not None:
                return None
            age_s = (dt_util.utcnow() - state.last_updated).total_seconds()
            reported = getattr(state, "last_reported", None)
            if reported is not None:
                age_s = min(age_s, (dt_util.utcnow() - reported).total_seconds())
            return value if math.isfinite(value) and age_s <= max_age_s else None

        others = {phase: reading((entities.get(phase) or {}).get("voltage")) for phase in ("L2", "L3")}
        if any(volts is not None and abs(volts) >= DEAD_PHASE_BELOW_V for volts in others.values()):
            return "live"
        l1_volts = reading((entities.get("L1") or {}).get("voltage"))
        if l1_volts is None or l1_volts < DEAD_PHASE_BELOW_V:
            return None
        for phase in ("L2", "L3"):
            phase_entities = entities.get(phase) or {}
            if others[phase] is None:
                return None
            for key, idle in (("power", DEAD_PHASE_IDLE_W), ("current", DEAD_PHASE_IDLE_A)):
                if not phase_entities.get(key):
                    continue
                value = reading(phase_entities.get(key), key)
                if value is None or abs(value) > idle:
                    return None
        return "dead"

    def _followed_phase(
        self, charger_entry_id: str, measured: DirectPhaseMeasurement | None
    ) -> PhaseName | None:
        """The phase an "Automatic" single-phase charger is followed to (`site/auto_phase.py`), or `None` for the
        worst phase: its own measured current shows it drawing on that one phase alone, the site's reading of it
        bears that out, and it has held for the settle time."""
        tracker = self._auto_phases.setdefault(charger_entry_id, AutoPhaseTracker())
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        # The first calculation has no result yet to bear a draw out: the worst phase until there is one.
        result: SiteCapacityResult | None = getattr(self, "result", None)
        drawn = drawn_phase(measured, max_age_s, None if result is None else result.measured_phase_current_a)
        charger_controller = controller_for(self.hass, charger_entry_id)
        settling = getattr(charger_controller, "phase_switch_settling", False) is True
        return tracker.observe(drawn, self._yield_now(), settling=settling)

    def reckoned_phases(self, charger_entry_id: str) -> tuple[int, PhaseName | None]:
        """The phases a charger is reckoned on and its chosen phase: its wiring, except that a three-phase charger
        the sun forced to one phase (`ChargingController.switched_phases`) is a single-phase one with no phase
        chosen ("Automatic": the phase its measured current shows, else the worst), exactly as such a charger is
        reckoned. A must-lower never waits for, and never uses, a phase switch. On a single-phase site every charger is
        a single-phase one on L1, whatever its wiring says: it can use no more phases than the site has."""
        site_phases = self.site_phases
        if len(site_phases) == 1:
            return 1, site_phases[0]
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        phases = wiring.get("phases", 3)
        phase = wiring.get("phase")
        if phases == 3:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if getattr(charger_controller, "switched_phases", None) == 1:
                return 1, None
        return phases, phase

    def charger_phase_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per charger, for the diagnostics: its phases, the phase a single-phase charger is reckoned on now and
        how that was decided (`chosen`, `measured` or `worst_case`; `None` while no phase can be reckoned)."""
        snapshot: dict[str, dict[str, Any]] = {}
        for request in self._build_requests(credit=False):
            single = request.phases == 1
            snapshot[request.charger_entry_id] = {
                "phases": request.phases,
                "phase": request.phase if single else None,
                "phase_basis": request.phase_basis if not single or request.phase is not None else None,
                "automatic": single and request.phase_basis != "chosen",
            }
        return snapshot

    def followed_phase(self, charger_entry_id: str) -> PhaseName | None:
        """The phase an "Automatic" single-phase charger was last followed to by its measured current, else
        `None` (a chosen phase, three phases, or reckoned on the worst phase)."""
        tracker = self._auto_phases.get(charger_entry_id)
        return None if tracker is None else tracker.current
