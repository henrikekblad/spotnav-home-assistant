"""Home Assistant's Repairs surface, kept in step with `vehicles/resolution.py`.

One fixable issue per decision `resolve_required` reports, none for a decision that has been
made, created and deleted by `async_sync_resolution_repairs` (called by every mutating path).
An issue is a view of a decision: its id is `{kind}_{device_id}`, its text names the device and
kind but never a candidate entity id. The fix flow offers the same candidates, validates with the
same `valid_*_entity_id` and records through the same store calls as the services.

One more, not a decision: a charger whose charging decisions keep failing (`CoreFailureRepairs`), raised
only when they repeat and gone after a day without one. An electricity price whose area has no source and whose
prices have stopped raises and deletes its own (`price_device.py`), and so does a site whose battery another system
drives (`battery/runtime.py`), and a site turned off while its home battery was still held
(`battery/control/by_hand.py`); the sync here leaves them alone. An OCPP charger that did not follow AssignedCurrent
raises its own from its site (`site/assigned_current_follow.py`), with a fix that switches it to its session current
limit number (`SessionNumberRepairFlow`); the sync deletes it once the charger no longer sets AssignedCurrent.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, Final

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import callback, Event, EventStateChangedData, HassJob, HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    selector,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_OUTSIDE_CONTROL_ISSUE,
    BATTERY_READINGS_MISSING_ISSUE,
    BATTERY_SET_BY_HAND_ISSUE,
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_IDLE_POWER_W,
    CONF_POWER_ENTITY,
    CURRENT_CONTROL_NUMBER,
    DOMAIN,
    CHARGER_CURRENT_UNREAD_ISSUE,
    HARDWARE_TEST_OUT_OF_SERVICE_ISSUE,
    INVERTER_METER_SITE_ISSUE,
    PRICE_SOURCE_MISSING_ISSUE,
    SINGLE_PHASE_SITE_CONFLICT_ISSUE,
    SPLIT_PHASE_SITE_ISSUE,
    UNMEASURED_PHASE_SITE_ISSUE,
)
from .execution.connector_currents import (
    CONF_DROPPED_CURRENT_ENTITIES,
    dropped_current_issue_wanted,
    own_entities,
    status_to_enable,
    wrong_device,
)
from .site.assigned_current_follow import (
    follow_issue_id,
    follow_issue_wanted,
    issue_entry_id,
    session_number_for,
    sets_assigned_current,
)
from .vehicles.duplicate_chargers import charger_entries_except, duplicate_pairs
from .vehicles.choices import (
    DISMISS_VEHICLE_CHOICE,
    entity_option,
    resolve_vehicle_text,
)
from .vehicles.discovery_decisions import (
    async_setup_decisions,
    DECISION_DOMAIN_VEHICLE,
    DECISION_DOMAIN_VEHICLE_CHARGE_LIMIT,
)
from .vehicles.resolution import ResolutionDecision, resolve_required
from .vehicles.vehicle_discovery import (
    discover_ambiguous_charge_limits,
    discover_ambiguous_vehicles,
    valid_charge_limit_entity_id,
    valid_soc_entity_id,
)


#: The only entity domains discovery reads (`sensor` for a vehicle's shape, `number` for limits);
#: state changes elsewhere cannot change `resolve_required`.
_DISCOVERY_READ_DOMAINS = frozenset({"sensor", "number", "select"})

#: Debounce for a burst of discovery-input changes. Not zero: each sync reads the whole device and
#: entity registry, and one read should cover an integration populating many entities at once.
_RESYNC_DEBOUNCE_S = 2.0

#: Each kind of outstanding decision and its translation key under `issues` in `translations/*.json`.
_ISSUE_TRANSLATION_KEYS = {
    "soc": "vehicle_soc_needs_decision",
    "charge_limit": "vehicle_charge_limit_needs_decision",
}

#: Issues about how entries are set up (translation keys under `issues`, issue-id prefixes).
DUPLICATE_CHARGER_ISSUE = "duplicate_charger"

#: A charger's stored entities that need the person (`execution/connector_currents.py`; translation keys under `issues`,
#: issue-id prefixes before the charger's entry id): a measured current SpotNav stopped reading because it was a setting
#: or not the charger's own, a status sensor of its own that is disabled, a charge control on a device that is no charger,
#: and one of SpotNav's own entities used as the charger's.
CHARGER_CURRENT_NOT_READING_ISSUE: Final = "charger_current_not_reading"
CHARGER_STATUS_MISSING_ISSUE: Final = "charger_status_missing"
CHARGER_WRONG_DEVICE_ISSUE: Final = "charger_wrong_device"
CHARGER_OWN_ENTITY_ISSUE: Final = "charger_own_entity"

#: A charger whose charging decisions keep failing (translation key under `issues`, issue-id prefix): raised when
#: `CORE_FAILURE_REPEATS` failures fall within `CORE_FAILURE_WINDOW`, deleted after that long without one.
CORE_DECISION_FAILED_ISSUE: Final = "core_decision_failed"
CORE_FAILURE_REPEATS: Final = 3
CORE_FAILURE_WINDOW: Final = timedelta(hours=24)

#: Abort reason when the decision is already gone; not an error, the human's goal is met.
_NO_LONGER_NEEDS_DECISION = "no_longer_needs_decision"


def issue_id_for(kind: str, device_id: str) -> str:
    """The stable issue id for one decision: its kind and its device, so a rename never orphans it."""
    return f"{kind}_{device_id}"


def decide_issue_id(issue_id: str) -> tuple[str, str] | None:
    """`(kind, device_id)` from an issue id, or `None`. The strict inverse of `issue_id_for`."""
    for kind in _ISSUE_TRANSLATION_KEYS:
        prefix = f"{kind}_"
        if issue_id.startswith(prefix) and (device_id := issue_id[len(prefix) :]):
            return kind, device_id
    return None


def _issue_fields(decision: ResolutionDecision) -> dict[str, Any]:
    """The issue fields one decision's issue carries.

    The device goes in the placeholders only, never a candidate entity id. `data` repeats
    `(kind, device_id)` but the id stays authoritative. `is_fixable` adds the *Fix* button;
    `WARNING` because nothing is broken, something is waiting for a person.
    """
    return {
        "translation_key": _ISSUE_TRANSLATION_KEYS[decision.kind],
        "translation_placeholders": {"device": decision.name},
        "is_fixable": True,
        "severity": ir.IssueSeverity.WARNING,
        "data": {"kind": decision.kind, "device_id": decision.device_id},
    }


def _setup_issue_fields(
    hass: HomeAssistant, exclude_entry_ids: Iterable[str] = ()
) -> dict[str, dict[str, Any]]:
    """The issues about how entries are set up, by issue id: two charger entries that are one physical
    charger (named on both, nothing removed for the person). Not fixable: the person decides which entry stays. And a
    charger's stored entities that need the person (`execution/connector_currents.py`), each gone once they are fixed.
    A site without a charger is no issue: a home with only a battery or heating needs none (the card's Get started
    offers adding one, answerable "Not needed"); an issue raised by an older version goes at the next sync.
    """
    excluded = set(exclude_entry_ids)
    issues: dict[str, dict[str, Any]] = {}
    for first, second, _ in duplicate_pairs(hass, excluded):
        issues[f"{DUPLICATE_CHARGER_ISSUE}_{first.entry_id}_{second.entry_id}"] = {
            "translation_key": DUPLICATE_CHARGER_ISSUE,
            "translation_placeholders": {"charger": first.title, "other": second.title},
            "is_fixable": False,
            "severity": ir.IssueSeverity.WARNING,
        }
    for entry in charger_entries_except(hass, excluded):
        data = dict(entry.data)
        found: list[tuple[str, dict[str, str]]] = []
        if dropped_current_issue_wanted(hass, entry):
            dropped = data.get(CONF_DROPPED_CURRENT_ENTITIES) or []
            found.append((CHARGER_CURRENT_NOT_READING_ISSUE, {"sensors": ", ".join(str(e) for e in dropped)}))
        if (status := status_to_enable(hass, data)) is not None:
            found.append((CHARGER_STATUS_MISSING_ISSUE, {"sensor": status}))
        if wrong_device(hass, data):
            found.append((CHARGER_WRONG_DEVICE_ISSUE, {}))
        if own := own_entities(hass, data):
            found.append((CHARGER_OWN_ENTITY_ISSUE, {"entities": ", ".join(own)}))
        for key, placeholders in found:
            issues[f"{key}_{entry.entry_id}"] = {
                "translation_key": key,
                "translation_placeholders": {"charger": entry.title, **placeholders},
                "is_fixable": False,
                "severity": ir.IssueSeverity.WARNING,
            }
    return issues


async def async_sync_resolution_repairs(
    hass: HomeAssistant, exclude_entry_ids: Iterable[str] = ()
) -> None:
    """Create and delete repair issues so they mirror `resolve_required` and the setup issues exactly.

    Called at setup and after every decision mutation or entry change; idempotent (an unchanged issue
    is left alone by `async_get_or_create`), so over-calling costs one read of live state. Deletion is
    scoped to this integration's own issues. `exclude_entry_ids` are entries being removed.
    """
    exclude_entry_ids = tuple(exclude_entry_ids)
    wanted = {
        issue_id_for(decision.kind, decision.device_id): _issue_fields(decision)
        for decision in resolve_required(hass)
    }
    wanted.update(_setup_issue_fields(hass, exclude_entry_ids))
    # A charger's failing decisions are not a view of live state: kept (its own timer and unload end them), unless
    # that charger's entry is being removed.
    excluded = {core_decision_issue_id(entry_id) for entry_id in exclude_entry_ids}
    registry = ir.async_get(hass)
    for issue_id in [key[1] for key in registry.issues if key[0] == DOMAIN]:
        if issue_id.startswith(f"{CORE_DECISION_FAILED_ISSUE}_") and issue_id not in excluded:
            continue
        if issue_id.startswith(f"{PRICE_SOURCE_MISSING_ISSUE}_"):
            # An electricity price's own (`price_device.py`): raised and deleted by its device.
            continue
        if issue_id.startswith(f"{HARDWARE_TEST_OUT_OF_SERVICE_ISSUE}_"):
            # A hardware test's own (`site/charger_test_hold.py`): raised and deleted by the site's hold.
            continue
        if issue_id.startswith(f"{BATTERY_SET_BY_HAND_ISSUE}_"):
            # A site turned off with its home battery still held (`battery/control/by_hand.py`): raised at its
            # unload and deleted by its next start, kept while its entry is disabled and when another entry changes.
            continue
        if issue_id.startswith(f"{BATTERY_OUTSIDE_CONTROL_ISSUE}_"):
            # A home battery SpotNav let go to another system (`battery/runtime.py` `_tell_outside`): raised and
            # deleted by the site's battery.
            continue
        if issue_id.startswith(f"{BATTERY_READINGS_MISSING_ISSUE}_"):
            # A battery control that waits long for its site's phase readings (`battery/control/readings_wait.py`):
            # raised and deleted by the control.
            continue
        if issue_id.startswith(f"{SINGLE_PHASE_SITE_CONFLICT_ISSUE}_"):
            # A single-phase site's conflict (`site/site_capacity_controller/phases.py`): raised and deleted by the
            # site, kept through a reload.
            continue
        if issue_id.startswith(f"{SPLIT_PHASE_SITE_ISSUE}_"):
            # A site whose legs read 120 V (`site/site_capacity_controller/split_phase.py`): raised and deleted by
            # the site.
            continue
        if issue_id.startswith(f"{INVERTER_METER_SITE_ISSUE}_"):
            # A site whose fuse is read from an inverter's own sensors (`site/site_capacity_controller/
            # inverter_meter.py`): raised and deleted by the site.
            continue
        if issue_id.startswith(f"{UNMEASURED_PHASE_SITE_ISSUE}_"):
            # A line a site's meter does not measure (`site/site_capacity_controller/unmeasured_phase.py`): raised
            # and deleted by the site.
            continue
        if issue_id.startswith(f"{CHARGER_CURRENT_UNREAD_ISSUE}_"):
            # A charger's current that cannot be read (`site/site_capacity_controller/unread.py`): raised and deleted
            # by the charger's site.
            continue
        if (follow_entry_id := issue_entry_id(issue_id)) is not None:
            # A charger that did not follow AssignedCurrent (`site/assigned_current_follow.py`): raised by its site,
            # kept while the charger still sets its current that way.
            if follow_entry_id in exclude_entry_ids or not follow_issue_wanted(hass, follow_entry_id):
                ir.async_delete_issue(hass, DOMAIN, issue_id)
            continue
        if issue_id not in wanted:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, fields in wanted.items():
        ir.async_create_issue(hass, DOMAIN, issue_id, **fields)


async def async_arm_resolution_sync(hass: HomeAssistant) -> Callable[[], None]:
    """Re-sync the Repairs issues whenever something discovery reads changes.

    The sync mirrors live state, so it goes stale when state changes without a decision (e.g. a car
    integration populating its charge-limit entities after startup). This subscribes to:

    * `sensor`, `number` and `select` state changes (`_DISCOVERY_READ_DOMAINS`);
    * the entity registry and the device registry (the coarse trigger; the debounce makes it cheap).

    Each schedules one debounced sync. The returned callable removes all listeners and cancels a
    pending sync. Not idempotent: arm once per process.
    """
    pending_cancel: Callable[[], None] | None = None

    @callback
    def run_scheduled_sync(_now: Any) -> None:
        """Run the one sync a burst of changes earned."""
        nonlocal pending_cancel
        pending_cancel = None
        hass.async_create_task(async_sync_resolution_repairs(hass))

    @callback
    def schedule_sync(_event: Any) -> None:
        """Collect one more relevant change and sync two seconds after the last.

        The timer is a `HassJob` cancelled when Home Assistant stops; cancelling the previous one first
        makes the delay run from the last change.
        """
        nonlocal pending_cancel
        if pending_cancel is not None:
            pending_cancel()
        pending_cancel = async_call_later(
            hass,
            _RESYNC_DEBOUNCE_S,
            HassJob(run_scheduled_sync, cancel_on_shutdown=True),
        )

    @callback
    def state_changed(event: Event[EventStateChangedData]) -> None:
        """React to a state change only when discovery could have read it."""
        entity_id = event.data.get("entity_id")
        if isinstance(entity_id, str) and entity_id.split(".", 1)[0] in _DISCOVERY_READ_DOMAINS:
            schedule_sync(event)

    unlisteners = [
        hass.bus.async_listen(EVENT_STATE_CHANGED, state_changed),
        # The registry events live on their own registry modules, not `homeassistant.const`.
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, schedule_sync),
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, schedule_sync),
    ]

    @callback
    def cancel() -> None:
        """Stop listening, and drop a sync that has not run yet."""
        nonlocal pending_cancel
        for unlisten in unlisteners:
            unlisten()
        if pending_cancel is not None:
            pending_cancel()
            pending_cancel = None

    return cancel


def core_decision_issue_id(entry_id: str) -> str:
    """The issue id for one charger's failing decisions."""
    return f"{CORE_DECISION_FAILED_ISSUE}_{entry_id}"


class CoreFailureRepairs:
    """The Repairs side of one charger's failing charging decisions (`SessionRunner.failed`): each sent nothing
    automatic for its event.

    A single failure is a log line and a count only: nobody can act on it. Only `CORE_FAILURE_REPEATS` within
    `CORE_FAILURE_WINDOW` (a sliding window, in memory) raise `core_decision_failed_<entry_id>`, which says what a
    person can do: send the debug info with an issue (what they start or stop themselves still works). It is
    deleted once a whole window passes without a failure (a timer) and when the charger is unloaded (`clear`).
    """

    def __init__(self, hass: HomeAssistant, entry_id: str, name: Callable[[], str]) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._name = name
        self._times: deque[datetime] = deque()
        self._cancel_timer: Callable[[], None] | None = None
        # The count lives in memory, so an issue left from before a crash has nothing to end it: it goes now.
        ir.async_delete_issue(hass, DOMAIN, self.issue_id)

    @property
    def issue_id(self) -> str:
        return core_decision_issue_id(self._entry_id)

    @callback
    def failed(self) -> None:
        """One failure now: raise the issue when they repeat, and (re)start the day after which it goes."""
        now = dt_util.utcnow()
        self._times.append(now)
        while self._times and now - self._times[0] > CORE_FAILURE_WINDOW:
            self._times.popleft()
        if len(self._times) >= CORE_FAILURE_REPEATS:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self.issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=CORE_DECISION_FAILED_ISSUE,
                translation_placeholders={"charger": self._name()},
            )
        self._cancel()
        self._cancel_timer = async_call_later(
            self._hass,
            CORE_FAILURE_WINDOW,
            HassJob(self._quiet_day, cancel_on_shutdown=True),
        )

    @callback
    def _quiet_day(self, _now: Any) -> None:
        """A whole window without a failure: the issue goes, and the count starts again."""
        self._cancel_timer = None
        self._times.clear()
        ir.async_delete_issue(self._hass, DOMAIN, self.issue_id)

    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def clear(self) -> None:
        """The charger is unloaded (a reload, a removal, Home Assistant stopping): no timer, no issue."""
        self._cancel()
        self._times.clear()
        ir.async_delete_issue(self._hass, DOMAIN, self.issue_id)


class ResolutionRepairFlow(RepairsFlow):
    """The fix for one outstanding decision: pick, and record it.

    Not a second decision path: candidates are re-read live, the pick is checked with the services'
    `valid_*_entity_id` and recorded through the same store calls. A device that stopped being
    ambiguous while the issue was open aborts instead of offering a stale dropdown.
    """

    def __init__(self, kind: str, device_id: str, name: str) -> None:
        """Remember which decision this flow is about, and what to call it."""
        self._kind = kind
        self._device_id = device_id
        self._name = name

    def _live_candidates(self) -> list[str]:
        """What this decision still has to choose between, read fresh, or `[]` if it is gone."""
        if self._kind == "soc":
            candidates = [
                candidate
                for candidate in discover_ambiguous_vehicles(self.hass)
                if candidate.id == self._device_id
            ]
        else:
            candidates = [
                candidate
                for candidate in discover_ambiguous_charge_limits(self.hass)
                if candidate.id == self._device_id
            ]
        return list(candidates[0].candidate_entity_ids) if candidates else []

    def _selector(self, candidate_entity_ids: list[str]) -> selector.SelectSelector:
        """The dropdown for these candidates.

        Both kinds end with the "this is not a vehicle" option (the config flow's sentinel): discovery
        only guesses that a device is a vehicle, so either question may be about something that is not one,
        and a person must always be able to make it stop.
        """
        options = [entity_option(self.hass, entity_id) for entity_id in candidate_entity_ids]
        options.append(
            selector.SelectOptionDict(
                value=DISMISS_VEHICLE_CHOICE,
                label=resolve_vehicle_text(self.hass, "dismiss"),
            )
        )
        return selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options, mode=selector.SelectSelectorMode.DROPDOWN
            )
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer the live candidates, or abort when nothing is left to decide."""
        candidate_entity_ids = self._live_candidates()
        if not candidate_entity_ids:
            return self.async_abort(reason=_NO_LONGER_NEEDS_DECISION)
        return self.async_show_form(
            step_id="pick",
            data_schema=vol.Schema({vol.Required("choice"): self._selector(candidate_entity_ids)}),
            description_placeholders={"device": self._name},
        )

    async def async_step_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Record the pick through the same store the services write to."""
        if user_input is None:
            return await self.async_step_init()
        choice = str(user_input["choice"])
        store = await async_setup_decisions(self.hass)
        if choice == DISMISS_VEHICLE_CHOICE:
            # Either kind: dismissing the device answers every question about it.
            await store.async_dismiss(DECISION_DOMAIN_VEHICLE, self._device_id)
        elif self._kind == "soc":
            if valid_soc_entity_id(self.hass, self._device_id, choice):
                await store.async_confirm(
                    DECISION_DOMAIN_VEHICLE, self._device_id, {"soc_entity_id": choice}
                )
            else:
                # Only reachable via a race with something else resolving the device first.
                return self.async_abort(reason=_NO_LONGER_NEEDS_DECISION)
        elif valid_charge_limit_entity_id(self.hass, self._device_id, choice):
            await store.async_confirm(
                DECISION_DOMAIN_VEHICLE_CHARGE_LIMIT,
                self._device_id,
                {"charge_limit_entity_id": choice},
            )
        else:
            return self.async_abort(reason=_NO_LONGER_NEEDS_DECISION)
        # Sync now so the list the human is looking at updates the moment they act.
        await async_sync_resolution_repairs(self.hass)
        return self.async_create_entry(data={})


#: Abort reasons of the switch to the session number: the charger is gone or no longer sets AssignedCurrent (the goal
#: is met or moot), its connector has no session number any more, or saving found a problem.
_SESSION_NUMBER_NOT_NEEDED = "session_number_not_needed"
_SESSION_NUMBER_MISSING = "session_number_missing"
_SESSION_NUMBER_NOT_SAVED = "session_number_not_saved"


class SessionNumberRepairFlow(RepairsFlow):
    """The fix for an OCPP charger that did not follow AssignedCurrent (`site/assigned_current_follow.py`): on
    confirm its current is set through its connector's session current limit number, saved as Configure saves it
    (`flows/options.py` `async_save_charger_choices`: the same checks and the reload)."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        from .flows.options import async_save_charger_choices  # noqa: PLC0415 - the flows import this module

        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or not sets_assigned_current(entry):
            ir.async_delete_issue(self.hass, DOMAIN, follow_issue_id(self._entry_id))
            return self.async_abort(reason=_SESSION_NUMBER_NOT_NEEDED)
        number = session_number_for(self.hass, entry)
        if number is None:
            return self.async_abort(reason=_SESSION_NUMBER_MISSING)
        if user_input is None:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({}),
                description_placeholders={"charger": entry.title, "number": number},
            )
        errors = await async_save_charger_choices(
            self.hass,
            entry,
            {
                CONF_CHARGE_CONTROL: entry.data[CONF_CHARGE_CONTROL],
                CONF_CURRENT_LIMIT: number,
                CONF_ENERGY_REGISTER_ENTITY: entry.data.get(CONF_ENERGY_REGISTER_ENTITY) or "",
                # Kept as they are: the save drops what is not given.
                **{key: entry.data[key] for key in (CONF_POWER_ENTITY, CONF_IDLE_POWER_W) if entry.data.get(key)},
            },
            control=CURRENT_CONTROL_NUMBER,
        )
        if errors:
            return self.async_abort(reason=_SESSION_NUMBER_NOT_SAVED)
        ir.async_delete_issue(self.hass, DOMAIN, follow_issue_id(self._entry_id))
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Build the flow for one issue (Home Assistant's repairs-platform contract).

    The issue id, parsed with `decide_issue_id`, says which decision this is; the name is read
    live so a rename shows at once. An id this module did not create is refused.
    """
    if (follow_entry_id := issue_entry_id(issue_id)) is not None:
        return SessionNumberRepairFlow(follow_entry_id)
    decided = decide_issue_id(issue_id)
    if decided is None:
        raise ValueError(f"Not a resolution issue id: {issue_id}")
    kind, device_id = decided
    return ResolutionRepairFlow(kind, device_id, _decision_name(hass, kind, device_id))


def _decision_name(hass: HomeAssistant, kind: str, device_id: str) -> str:
    """What to call this decision's device, or the device id when it is gone (read live)."""
    for decision in resolve_required(hass):
        if decision.kind == kind and decision.device_id == device_id:
            return decision.name
    return device_id


async def async_record_vehicle_soc(
    hass: HomeAssistant, store: Any, device_id: str, entity_id: str
) -> None:
    """Record `entity_id` as `device_id`'s state of charge: the one decision write.

    The `confirm_vehicle_soc` service and the card's `spotnav/choose_vehicle_soc` command both go
    through this. The caller has already validated the pair.
    """
    await store.async_confirm(DECISION_DOMAIN_VEHICLE, device_id, {"soc_entity_id": entity_id})
    await async_sync_resolution_repairs(hass)


async def async_clear_vehicle_soc(hass: HomeAssistant, store: Any, device_id: str) -> None:
    """Forget the state-of-charge decision, back to automatic detection (the `unconfirm_vehicle` undo)."""
    await store.async_unconfirm(DECISION_DOMAIN_VEHICLE, device_id)
    await async_sync_resolution_repairs(hass)
