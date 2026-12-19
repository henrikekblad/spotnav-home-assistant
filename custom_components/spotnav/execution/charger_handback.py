"""Hand a charger back when its SpotNav entry is deleted for good or disabled.

Someone who removes SpotNav, or disables one charger's entry, expects the charger to be as SpotNav found it. SpotNav
may have left it stopped (a plan waiting for a cheap hour, the sun gone, a balancing pause, a target reached) or set to
another current (solar, load balancing, the person's charging current), and with SpotNav gone nothing would ever
change that back. Only what SpotNav itself did is undone, and only with what SpotNav knows; nothing is guessed.

`async_remove_entry` calls this when an entry is deleted, and `async_unload_entry` when a charger's entry is disabled
(`entry.disabled_by` set), once its controller has shut down: a disabled entry does not come back by itself, so it is
handed back exactly as at a removal. Its record then keeps only what is not a stop or a charge
(`async_forget_handed_back`), so the entry, enabled again, starts afresh, and its site leaves it out of load balancing
while it is disabled. Deleted while still disabled, it is not handed back a second time (`HANDED_BACK_STORE_KEY`): a
current or a stop set since the disable is the person's own. Any other unload (a restart, a reload, a changed option) never comes here, since the entry comes
back and takes the charger on as it left it. What is known comes from the charger's controller record
(`spotnav.<entry_id>`), which the unload saved.

What is done, once, through the same paths SpotNav drove the charger with (`chargers/adapter.py`):

* **The current.** Just before SpotNav first wrote a current to the charger, through its current path or a start or
  stop that writes one (ABB's pause by 0 A, Easee's pause, Peblar's hold at the floor), it read what the charger
  carried through that path's own read-back (the current number's state, the connector's entry in OCPP's
  `AssignedCurrent`, Easee's dynamic limit sensor) and recorded it once (`PreSpotnavCurrent`, store key
  `pre_spotnav_current`). That value is written back once, with `WRITE_HANDBACK`, so a charger that keeps the
  setting in flash takes it too, unless the charger already reads it. When it is unknown (the read said nothing,
  SpotNav never wrote, or the charger was set up before this was recorded) nothing is written and the current is
  left as it is. A path SpotNav may not write today is not written either (no opt-in to setting the current, an
  installation-wide number shared by other chargers).
* **The stop.** The charger is started only when its stopped state is SpotNav's own and its control still reads off
  (a switch, a select's stop option, a current number at 0 A) or paused (an Easee SpotNav paused). The controller
  keeps that in its record (store key `spotnav_stopped`, `ownership_state.own_stop_from_record`): set when a stop of
  SpotNav's own decision goes out, cleared by any start, a person's Stop or pause through the card, the app or a
  button, and a charge or an "on" control seen with no stop of SpotNav's on its way. So a person's stop, or one by
  someone or something else, is left as it is. A control that cannot tell (button pairs) is left alone, since
  pressing Start would start a charge rather than allow one.
* **The rest.** A charger that has learnt to rest (`StartStopPath.rests`, kept in its record's `adapter_memory`: a
  zappi whose operator authorises each session) stands in its own solar mode wherever SpotNav would have stopped it.
  With SpotNav gone nothing decides what it charges there (the surplus, and the grid's power under its own boost or
  a share it may take from the grid), so its stop option is selected once: what SpotNav's stops stood for. Only while
  its control reads that mode; a charger that never learnt it is left in whatever mode it reads. At a restart the
  rest stays, as every stop does: nothing here runs then.

Each step that fails is logged and the removal or disable goes on; what was done, or why nothing was, is logged at info.
Nothing here touches another charger: a site whose load balancing still governs others keeps doing so. A charger
another SpotNav entry still drives (the same physical charger set up twice) is left to that entry.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from ..const import CONF_CHARGE_CONTROL, DOMAIN
from ..vehicles.duplicate_chargers import duplicates_of
from .chargers.adapter import build_adapter, PRE_SPOTNAV_CURRENT_STORE_KEY, PreSpotnavCurrent
from .chargers.base import ASSIGN_ASSIGNED, ASSIGN_UNCHANGED, ASSIGN_UNCONFIRMED, WRITE_HANDBACK
from .ownership_state import OWN_STOP_STORE_KEY, own_stop_from_record, person_paused_in_record

_LOGGER = logging.getLogger(__name__)

#: In the controller record a disabled charger's hand-back leaves (`async_forget_handed_back`): the charger was given
#: back then. Read only at the removal of an entry that is still disabled; the controller's own saves never write it,
#: so it is gone once the entry is enabled and drives the charger again.
HANDED_BACK_STORE_KEY = "handed_back"


async def _async_saved_record(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    """The charger's controller record, or `None` when there is none or it cannot be read."""
    # Imported here: the controller imports this package's modules.
    from .controller import STORE_VERSION

    try:
        saved = await Store[dict[str, Any]](hass, STORE_VERSION, f"{DOMAIN}.{entry_id}").async_load()
    except Exception:  # noqa: BLE001 - a store that cannot be read only means nothing is known
        _LOGGER.debug("async_saved_record: ignored failure (a store that cannot be read only means nothing is known)", exc_info=True)
        return None
    return saved if isinstance(saved, dict) and saved else None


async def async_hand_back_charger(hass: HomeAssistant, entry: ConfigEntry, *, why: str = "removed") -> list[str]:
    """Give the charger of a deleted or disabled entry back as SpotNav found it, as far as SpotNav knows; `why`
    (`removed`, `disabled`) is for the log. See the module docstring.

    Returns what was done (`started`, `stopped`, `current <n> A`), for the log and the tests. Never raises.
    """
    from .controller import ocpp_target_of

    entry_id = entry.entry_id
    # The charger as the log names it: its id and why it is handed back.
    label = f"{entry_id} {why}"
    config = dict(entry.data)
    if not config.get(CONF_CHARGE_CONTROL):
        return []
    if duplicates_of(hass, entry):
        # Another SpotNav entry drives the same charger and goes on doing so: it is not ours to hand back.
        _LOGGER.info("SpotNav charger %s: another SpotNav entry still drives its charger", label)
        return []
    done: list[str] = []
    left: list[str] = []
    try:
        saved = await _async_saved_record(hass, entry_id)
        if (
            why == "removed"
            and entry.disabled_by is not None
            and saved is not None
            and saved.get(HANDED_BACK_STORE_KEY) is True
        ):
            # Handed back when it was disabled and not driven since: what the charger reads now is the person's.
            _LOGGER.info("SpotNav charger %s: already handed back when it was disabled, so nothing is written", label)
            return []
        target, _source = ocpp_target_of(hass, config)
        adapter = build_adapter(hass, config, ocpp_target=lambda: target, energy_entity_id=None)
        adapter.restore_memory(None if saved is None else saved.get("adapter_memory"))
        own_stop = saved is not None and own_stop_from_record(saved) and not person_paused_in_record(saved)
        pre = PreSpotnavCurrent.from_store(
            None if saved is None else saved.get(PRE_SPOTNAV_CURRENT_STORE_KEY), record_exists=saved is not None
        )
    except Exception:  # noqa: BLE001 - the removal goes on whatever happens here
        _LOGGER.warning("SpotNav charger %s: its charger could not be handed back", label, exc_info=True)
        return done
    before = pre.amps if pre.recorded else None

    try:
        is_paused = getattr(adapter.path, "is_paused", None)
        stopped = adapter.enabled_state() is False or (callable(is_paused) and is_paused() is True)
        # At rest in its own solar mode in place of a stop (see the module docstring).
        resting = adapter.rests and adapter.on_own_solar()
    except Exception:  # noqa: BLE001 - a control that cannot be read is not started
        _LOGGER.debug("async_hand_back_charger: ignored failure (a control that cannot be read is not started)", exc_info=True)
        stopped = resting = False
    if stopped and not own_stop:
        left.append("it was stopped by a person or outside SpotNav, so it stays stopped")
    elif stopped or resting:
        # One command: a stop of SpotNav's own is undone, or a charger at rest is stopped, as the rest stood for.
        found = "the charger rests in its own solar mode and" if resting else "SpotNav had stopped the charger and"
        wanted = "be stopped" if resting else "turn it back on"
        try:
            # A start that is itself a current write (ABB's) starts at the current the charger had before SpotNav.
            if await (adapter.async_stop() if resting else adapter.async_start(before)):
                done.append("stopped" if resting else "started")
            else:
                _LOGGER.warning(
                    "SpotNav charger %s: %s could not %s (its control is unavailable)", label, found, wanted
                )
        except Exception:  # noqa: BLE001 - logged; the current is still handed back
            _LOGGER.warning("SpotNav charger %s: %s could not %s", label, found, wanted, exc_info=True)

    try:
        # The charger's own mode select back from its own solar mode where SpotNav selected that (a Peblar's Pure
        # solar back to Default).
        if await adapter.path.async_leave_own_solar():
            done.append("its own solar mode left")
    except (HomeAssistantError, TimeoutError):  # logged; the current is still handed back
        _LOGGER.warning("SpotNav charger %s: its own solar mode could not be left", label, exc_info=True)

    if adapter.capabilities.set_current:
        if before is None:
            left.append("the current it had before SpotNav is not known, so its current is left as it is")
        else:
            await _async_restore_current(adapter, label, before, done, left)

    # Nothing is left to read back for: the entry is gone or disabled.
    adapter.cancel_pending_reads()
    if done:
        _LOGGER.info(
            "SpotNav charger %s: handed the charger back (%s)%s",
            label,
            ", ".join(done),
            f"; {'; '.join(left)}" if left else "",
        )
    else:
        _LOGGER.info(
            "SpotNav charger %s: nothing was handed back%s",
            label,
            f" ({'; '.join(left)})" if left else "",
        )
    return done


async def async_forget_handed_back(hass: HomeAssistant, entry_id: str) -> None:
    """After a disabled charger was handed back: its controller record keeps only what is not a stop or a charge (the
    current before SpotNav, the phases SpotNav switched to and the switched current it learned), so the entry, enabled
    again, starts afresh, as a new one would, and takes up no stop, pause or plan of before. Never raises."""
    from .controller import STORE_VERSION, SWITCHED_CURRENT_STORE_KEY
    from .phase_switching import STORE_KEY as PHASE_SWITCHING_STORE_KEY

    store = Store[dict[str, Any]](hass, STORE_VERSION, f"{DOMAIN}.{entry_id}")
    try:
        saved = await _async_saved_record(hass, entry_id)
        if saved is None:
            return
        kept: dict[str, Any] = {
            key: saved[key]
            for key in (PRE_SPOTNAV_CURRENT_STORE_KEY, PHASE_SWITCHING_STORE_KEY, SWITCHED_CURRENT_STORE_KEY)
            if key in saved
        }
        kept[OWN_STOP_STORE_KEY] = False
        kept[HANDED_BACK_STORE_KEY] = True
        await store.async_save(kept)
    except Exception:  # noqa: BLE001 - the disable goes on; the next start reads the record as it was
        _LOGGER.warning("SpotNav charger %s disabled: its record could not be cleared", entry_id, exc_info=True)


async def _async_restore_current(
    adapter: Any, label: str, before: int, done: list[str], left: list[str]
) -> None:
    """Write `before` once through the current path, unless the charger already reads it. Never raises. `label` names
    the charger in the log."""
    try:
        present = await adapter.current.async_present_a()
    except Exception:  # noqa: BLE001 - an unreadable current is written all the same
        _LOGGER.debug("async_restore_current: ignored failure (an unreadable current is written all the same)", exc_info=True)
        present = None
    if present == before:
        left.append(f"its current already reads {before} A, as before SpotNav")
        return
    try:
        outcome = await adapter.async_set_current(before, reason=WRITE_HANDBACK)
    except Exception:  # noqa: BLE001 - logged; the removal goes on
        _LOGGER.warning(
            "SpotNav charger %s: the charger's current could not be set back to %s A",
            label,
            before,
            exc_info=True,
        )
        return
    if outcome in (ASSIGN_ASSIGNED, ASSIGN_UNCONFIRMED):
        done.append(f"current {before} A")
    elif outcome == ASSIGN_UNCHANGED:
        left.append(f"its current already reads {before} A, as before SpotNav")
    else:
        _LOGGER.warning(
            "SpotNav charger %s: the charger's current was not set back to %s A (%s)",
            label,
            before,
            outcome,
        )
