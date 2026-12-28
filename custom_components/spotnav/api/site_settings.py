"""The one authenticated, admin-only site-settings command: `spotnav/update_site_settings`.

A compare-and-set over one site config entry's stored data, reusing the dashboard contract's own
`site` capture and serialization.

* The charger names the site (`charger_id`); the server resolves it. Or (since 3.0, for the shared settings popover
  of a home with or without chargers) `site_id` names the site itself; the `site` block is then read from the site
  (`dashboard_api.capture_site_block`), in the same shape. The webhook stays charger-bound.
* A stale write is a `conflict`: `expected` carries the values (a subset of
  `solar_priority`/`solar_forecast`/`priority`) the card last saw, and the current `site` block travels back.
* One write, only the fields this command owns. `changes` names `solar_priority` and/or
  `solar_forecast` (validated against the site options flow's vocabulary and
  `dashboard_api.solar_forecast_choices`), or `active_control_enabled` alone (one write, one
  meaning). That one is applied in place on the running `SiteCapacityController`
  (`async_enable_active_control` / `async_disable_active_control`), persisted without a reload,
  and a disable answers with a `restore` outcome (`not_needed | restored | failed`, per charger).
  Any other key is refused. Load balancing is WebSocket-only: the webhook secret may write
  solar settings but never the fuse-protection switch.
* `import_target_kw` (since 2.3, so the paired app can set the site's import target as the card does with
  `spotnav/update_entity_config`): a number from 0.1 to 1000 (kW, an hourly mean), or `null` to clear it. Stored in
  the site entry's data as the card's write stores it, and written without a reload (the target is read on every
  recompute). `expected` may name it (the value last seen, `null` for none) for the compare-and-set. A write that
  names it answers with `import_target_kw` beside the `site` block (the value stored now); one that does not is
  answered as before, and leaves the stored target as it is.
* `priority` (since 3.0, the site's one priority list, `site/priority.py`): the rows the site has, top first, as
  `get_site_settings_view`'s `priority.order` lists them (`[id, ...]`); a write must name exactly those ids in a new
  order (else `invalid_value`), and `expected` may name the order last seen (else `conflict`). Stored without a
  reload; the rows of loads the site does not have keep their places. A write that names it answers with `priority`
  beside the `site` block (`{order, writable}`, as the view states it). WebSocket only (the apps show the list read
  only): over a webhook it is `spotnav_not_permitted_over_webhook`. `solar_priority` is no longer stored: the `site`
  block derives it from the list, and an older app's write of it moves the battery in the list
  (`priority.with_solar_priority`); naming both in one write is `invalid_value`.
* `meter_belongs` (since 3.0, the house pie's "belongs to" choice, `site/house_loads.py`): `{statistic id: "house" |
  "heat" | "car" | "none"}`, merged into the stored choices (`house` removes one: the default), at most
  `MAX_BELONGS` kept; written without a reload (read where the pies and the flow are read). `expected` may name the
  whole stored mapping as last seen (`{}` for none) for the compare-and-set. A write that names it answers with
  `meter_belongs` beside the `site` block (the mapping stored now). WebSocket only: over the webhook it is
  `spotnav_not_permitted_over_webhook`.
* Refusals are stable codes in the success envelope shape: `not_admin`, `no_site`, `conflict`,
  `invalid_value`, `unavailable`, `active_control_unavailable` (may be turned off, never newly on)
  and `confirmation_failed` (the read-back state was not the requested one; the previous value
  was kept).
* The answer is always a re-read: the `site` block is captured after the write settles, including
  the reload it triggers (site entries have no update listener), never from what the caller sent.
"""

from __future__ import annotations

import logging
from typing import Any, Final

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import callback, HomeAssistant

from ..const import (
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_IMPORT_TARGET_KW,
    CONF_METER_BELONGS,
    CONF_SOLAR_FORECAST_ENTRIES,
    SOLAR_PRIORITY_CHOICES,
)
from ..planning.hybrid_forecast import async_forecast_capable_domains, without_own_beside_provider
from ..runtime import site_controller_for
from ..site.house_loads import merged_belongs, stored_belongs
from ..site.import_target import stored_import_target_kw
from ..site.priority import charger_entry_of, merged as merged_order, with_solar_priority
from ..site.priority_store import (
    charger_priority_value,
    has_stored_list,
    priority_block,
    shown_order,
    site_order,
    site_solar_priority,
    store_order,
)
from ..site.site_capacity_controller import (
    ENABLE_ALREADY,
    ENABLE_ENABLED,
    RestoreReport,
    SiteCapacityController,
    SiteControllerClosed,
)
from .common import (
    ERROR_NOT_ADMIN,
    ERROR_NOT_PERMITTED_OVER_WEBHOOK,
    ERROR_UNSUPPORTED_VERSION,
    is_admin,
    lookup_site,
    send_unsupported_version,
)
from .entity_fields import import_target_error
from .heat import forget_cached_heat
from .heat_history import forget_cached_heat_history
from .house import forget_cached_flow
from .house_history import forget_cached_history
from .saving import forget_cached_savings
from .house_loads import forget_cached_loads
from .dashboard import (
    capture_site,
    DashboardFailure,
    resolve_charger_request,
    serialize_site,
    capture_site_block,
    site_binding,
    solar_forecast_choices,
)


_LOGGER = logging.getLogger(__name__)

#: This contract's own version, separate from the dashboard's and the settings'.
SITE_SETTINGS_API_VERSION: Final = 1

ERROR_NO_SITE: Final = "spotnav_no_site"
ERROR_CONFLICT: Final = "spotnav_conflict"
ERROR_INVALID_VALUE: Final = "spotnav_invalid_value"
ERROR_UNAVAILABLE: Final = "spotnav_site_unavailable"
ERROR_ACTIVE_CONTROL_UNAVAILABLE: Final = "spotnav_active_control_unavailable"
ERROR_CONFIRMATION_FAILED: Final = "spotnav_confirmation_failed"


_SOLAR_PRIORITY: Final = "solar_priority"
_SOLAR_FORECAST: Final = "solar_forecast"
_ACTIVE_CONTROL: Final = CONF_ACTIVE_CONTROL_ENABLED
_IMPORT_TARGET: Final = "import_target_kw"
_METER_BELONGS: Final = CONF_METER_BELONGS
_PRIORITY: Final = "priority"
_WRITABLE_FIELDS: Final = (_SOLAR_PRIORITY, _SOLAR_FORECAST, _ACTIVE_CONTROL, _IMPORT_TARGET, _METER_BELONGS, _PRIORITY)
#: What the webhook's secret may never name.
_NOT_OVER_WEBHOOK: Final = (_ACTIVE_CONTROL, _METER_BELONGS, _PRIORITY)


class SiteSettingsRefusal(Exception):
    """A stable-code refusal, carrying the `site` block to answer with.

    `site` is `None` only when no site was resolved (`no_site`) or admin was refused before any
    charger was read (`not_admin`); every other refusal carries a freshly re-read block.
    """

    def __init__(
        self,
        code: str,
        site: dict[str, Any] | None = None,
        restore: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.site = site
        # A restore an earlier off transition already ran travels even with a refusal.
        self.restore = restore


def _current_values(hass: HomeAssistant, entry: ConfigEntry) -> tuple[str, tuple[str, ...]]:
    """The two solar fields' values, read as `dashboard_api.capture_site` reads them: the solar priority derived from
    the site's priority list, the forecast sources from the entry's data."""
    forecast = tuple(entry.data.get(CONF_SOLAR_FORECAST_ENTRIES, []) or ())
    return site_solar_priority(hass, entry), forecast


async def _site_block(
    hass: HomeAssistant,
    charger_entry_id: str | None,
    *,
    forecast_domains: frozenset[str],
    active_control_writable: bool = True,
    site_entry: ConfigEntry | None = None,
) -> dict[str, Any] | None:
    """The `site` block this command answers with: `capture_site` re-read now and serialized as the
    dashboard does (`writable` is always `True`; only an admin reaches this far). A request that named the site
    (`charger_entry_id` `None`) reads the site's own block (`capture_site_block`).
    """
    if charger_entry_id is None:
        if site_entry is None:
            return None
        return capture_site_block(
            hass,
            site_entry,
            forecast_domains=forecast_domains,
            can_act=True,
            active_control_writable=active_control_writable,
        )
    site = capture_site(hass, charger_entry_id, forecast_domains=forecast_domains)
    return serialize_site(site, can_act=True, active_control_writable=active_control_writable)


def _persisted_active_control(entry: ConfigEntry) -> bool:
    """The stored opt-in, read from the entry's data."""
    return bool(entry.data.get(_ACTIVE_CONTROL, False))


def serialize_restore(hass: HomeAssistant, report: RestoreReport) -> dict[str, Any]:
    """The `restore` block: overall outcome and, per member charger, what was found and done.

    `from_a` is what the charger was read at, `to_a` the authoritative current it returns to (either
    may be `null`); `code` is present only when that charger's restore failed.
    """
    chargers = []
    for item in report.chargers:
        entry = hass.config_entries.async_get_entry(item.charger_entry_id)
        chargers.append(
            {
                "charger_id": item.charger_entry_id,
                "charger_name": None if entry is None else entry.title,
                "outcome": item.restore.outcome,
                "code": item.restore.code,
                "from_a": item.restore.from_a,
                "to_a": item.restore.to_a,
            }
        )
    return {"outcome": report.outcome, "chargers": chargers}


def _live(hass: HomeAssistant, site_entry: ConfigEntry, controller: SiteCapacityController) -> bool:
    """Whether this exact controller is still the loaded site's running one."""
    return (
        site_entry.state is ConfigEntryState.LOADED
        and site_controller_for(hass, site_entry.entry_id) is controller
    )


async def async_update_site_settings(
    hass: HomeAssistant,
    charger_id: Any,
    *,
    expected: Any,
    changes: Any,
    active_control_writable: bool = True,
    site_id: Any = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve, validate, compare-and-set, write at most once, and answer `(site, restore)`: the re-read
    `site` block and (a disable only) the `restore` block. Raises `SiteSettingsRefusal` for every
    refusal; the websocket handler turns a raise or return into the wire envelope.

    Everything from the compare onward runs under the controller's `transition_lock`, so admins'
    calls and solar writes cannot interleave with a reload; a call that finds its controller replaced
    while waiting starts again.

    `site_id` in place of `charger_id` names the site itself (a site without chargers too): its unknown id is
    `spotnav_unknown_site`, and the answer's `site` block is the site's own (`capture_site_block`).
    """
    charger_entry_id: str | None
    if site_id is not None:
        site_entry, code = lookup_site(hass, site_id)
        if site_entry is None:
            raise SiteSettingsRefusal(code or ERROR_NO_SITE)
        charger_entry_id = None
    else:
        resolved = resolve_charger_request(hass, {"charger_id": charger_id})
        if isinstance(resolved, DashboardFailure):
            raise SiteSettingsRefusal(ERROR_UNAVAILABLE)
        charger_entry_id = resolved.entry_id
        site_entry = site_binding(hass, charger_entry_id)
        if site_entry is None:
            raise SiteSettingsRefusal(ERROR_NO_SITE)

    forecast_domains = await async_forecast_capable_domains(hass)

    if not active_control_writable and any(
        isinstance(named, dict) and any(field in named for field in _NOT_OVER_WEBHOOK) for named in (changes, expected)
    ):
        # The webhook carrier (`active_control_writable=False`): naming load balancing at
        # all is refused before anything is compared.
        raise SiteSettingsRefusal(
            ERROR_NOT_PERMITTED_OVER_WEBHOOK,
            await _site_block(
                hass,
                charger_entry_id,
                forecast_domains=forecast_domains,
                active_control_writable=False,
                site_entry=site_entry,
            ),
        )

    for _attempt in range(3):
        controller = site_controller_for(hass, site_entry.entry_id)
        if controller is None or site_entry.state is not ConfigEntryState.LOADED:
            raise SiteSettingsRefusal(ERROR_UNAVAILABLE)
        async with controller.transition_lock:
            if not _live(hass, site_entry, controller):
                continue
            return await _update_locked(
                hass,
                charger_entry_id,
                site_entry,
                controller,
                forecast_domains=forecast_domains,
                expected=expected,
                changes=changes,
                active_control_writable=active_control_writable,
            )
    raise SiteSettingsRefusal(ERROR_UNAVAILABLE)


async def _update_locked(
    hass: HomeAssistant,
    charger_entry_id: str | None,
    site_entry: ConfigEntry,
    controller: SiteCapacityController,
    *,
    forecast_domains: frozenset[str],
    expected: Any,
    changes: Any,
    active_control_writable: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The compare, the one write and the re-read, with `controller.transition_lock` held."""

    async def _site() -> dict[str, Any] | None:
        return await _site_block(
            hass,
            charger_entry_id,
            forecast_domains=forecast_domains,
            active_control_writable=active_control_writable,
            site_entry=site_entry,
        )

    async def _refuse(code: str, restore: dict[str, Any] | None = None) -> None:
        raise SiteSettingsRefusal(code, await _site(), restore)

    if not isinstance(changes, dict) or not changes:
        await _refuse(ERROR_INVALID_VALUE)
    unknown_fields = set(changes) - set(_WRITABLE_FIELDS)
    if unknown_fields:
        # A name this command does not own is refused, never dropped or written.
        await _refuse(ERROR_INVALID_VALUE)

    current_priority, current_forecast = _current_values(hass, site_entry)
    current_shown = shown_order(hass, site_entry)

    if not isinstance(expected, dict):
        await _refuse(ERROR_INVALID_VALUE)
    if _SOLAR_PRIORITY in expected and expected[_SOLAR_PRIORITY] != current_priority:
        await _refuse(ERROR_CONFLICT)
    if _SOLAR_FORECAST in expected:
        expected_forecast = expected[_SOLAR_FORECAST]
        if not isinstance(expected_forecast, list) or tuple(expected_forecast) != current_forecast:
            await _refuse(ERROR_CONFLICT)
    if _PRIORITY in expected and expected[_PRIORITY] != current_shown:
        await _refuse(ERROR_CONFLICT)

    if _ACTIVE_CONTROL in changes:
        return await _change_active_control(
            hass,
            charger_entry_id,
            site_entry,
            controller,
            forecast_domains=forecast_domains,
            expected=expected,
            changes=changes,
        )
    if _ACTIVE_CONTROL in expected:
        expected_active = expected[_ACTIVE_CONTROL]
        if not isinstance(expected_active, bool):
            await _refuse(ERROR_INVALID_VALUE)
        if expected_active != controller.active_control_enabled:
            await _refuse(ERROR_CONFLICT)

    current_belongs = stored_belongs(site_entry.data, CONF_METER_BELONGS)
    if _METER_BELONGS in expected and (
        not isinstance(expected[_METER_BELONGS], dict) or stored_belongs(expected, _METER_BELONGS) != current_belongs
        or len(expected[_METER_BELONGS]) != len(current_belongs)
    ):
        await _refuse(ERROR_CONFLICT)
    new_belongs = current_belongs
    if _METER_BELONGS in changes:
        merged = merged_belongs(current_belongs, changes[_METER_BELONGS])
        if merged is None:
            await _refuse(ERROR_INVALID_VALUE)
        new_belongs = merged  # type: ignore[assignment]

    current_target = stored_import_target_kw(site_entry.data)
    if _IMPORT_TARGET in expected and expected[_IMPORT_TARGET] != current_target:
        await _refuse(ERROR_CONFLICT)
    new_target = current_target
    if _IMPORT_TARGET in changes:
        # A JSON number or `null`, judged by the same bounds as the card's write (`import_target_error`).
        candidate_target = changes[_IMPORT_TARGET]
        if candidate_target is not None and (
            isinstance(candidate_target, bool)
            or not isinstance(candidate_target, (int, float))
            or import_target_error({_IMPORT_TARGET: candidate_target}) is not None
        ):
            await _refuse(ERROR_INVALID_VALUE)
        new_target = None if candidate_target is None else float(candidate_target)

    full_order = site_order(hass, site_entry)
    new_order = full_order
    if _SOLAR_PRIORITY in changes:
        # An older app's write: the battery moved in the list (`priority.with_solar_priority`).
        candidate_priority = changes[_SOLAR_PRIORITY]
        if candidate_priority not in SOLAR_PRIORITY_CHOICES or _PRIORITY in changes:
            await _refuse(ERROR_INVALID_VALUE)
        if candidate_priority != current_priority:
            new_order = with_solar_priority(full_order, candidate_priority)
    if _PRIORITY in changes:
        candidate_order = changes[_PRIORITY]
        if (
            not isinstance(candidate_order, list)
            or not all(isinstance(item, str) for item in candidate_order)
            or len(candidate_order) != len(current_shown)
            or set(candidate_order) != set(current_shown)
        ):
            await _refuse(ERROR_INVALID_VALUE)
        new_order = merged_order(full_order, candidate_order)

    new_forecast = current_forecast
    if _SOLAR_FORECAST in changes:
        candidate_forecast = changes[_SOLAR_FORECAST]
        if not isinstance(candidate_forecast, list) or not all(
            isinstance(item, str) and item for item in candidate_forecast
        ):
            await _refuse(ERROR_INVALID_VALUE)
        valid_ids = {
            entry_id
            for entry_id, _ in solar_forecast_choices(
                hass, forecast_domains, current_forecast, solar_capable=controller.capability_snapshot.solar.capable
            )
        }
        if any(item not in valid_ids for item in candidate_forecast):
            await _refuse(ERROR_INVALID_VALUE)
        # SpotNav's own forecast beside a provider would never be read: not stored.
        new_forecast = tuple(without_own_beside_provider(candidate_forecast))

    if new_target != current_target:
        # As the card's write (`entity_config._write_site`): in the entry's data, with no reload; the running
        # controller reads it from the entry on its next recompute.
        target_data = dict(site_entry.data)
        if new_target is None:
            target_data.pop(CONF_IMPORT_TARGET_KW, None)
        else:
            target_data[CONF_IMPORT_TARGET_KW] = new_target
        hass.config_entries.async_update_entry(site_entry, data=target_data)

    if new_belongs != current_belongs:
        # In the entry's data, with no reload: the pies, the flow and the heat read it where they are read.
        belongs_data = dict(site_entry.data)
        if new_belongs:
            belongs_data[CONF_METER_BELONGS] = dict(new_belongs)
        else:
            belongs_data.pop(CONF_METER_BELONGS, None)
        hass.config_entries.async_update_entry(site_entry, data=belongs_data)
        _forget_energy_reads(hass, site_entry.entry_id)

    if new_order != full_order:
        # The list in the entry's data and the running site's config, with no reload (`priority_store.store_order`).
        if _PRIORITY in changes:
            # The list itself saved: the old classes an older app wrote no longer say anything.
            store_order(hass, site_entry, new_order, None)
        elif not has_stored_list(hass, site_entry):
            # An older app's first write on a site with no list stored: the old classes it shows are kept with the
            # list, so two chargers it read as normal/normal still read so (not first/last from their places).
            shown = {
                entry_id: charger_priority_value(hass, site_entry, entry_id)
                for item in new_order
                if (entry_id := charger_entry_of(item)) is not None
            }
            store_order(hass, site_entry, new_order, shown)
        else:
            store_order(hass, site_entry, new_order)

    if new_forecast != current_forecast:
        updated_data = dict(site_entry.data)
        updated_data[CONF_SOLAR_FORECAST_ENTRIES] = list(new_forecast)
        # `entry.data`, not `entry.options`: every other site field lives in `entry.data`, so
        # writing options would be invisible to the flow and the controller. One write, once.
        hass.config_entries.async_update_entry(site_entry, data=updated_data)
        # Site entries have no update listener, so reload explicitly (as
        # `SiteCapacityOptionsFlow._save_site_details` does) and await it, so the `site` block
        # below is captured after the reload settles.
        await hass.config_entries.async_reload(site_entry.entry_id)

    return await _site(), None


async def _change_active_control(
    hass: HomeAssistant,
    charger_entry_id: str | None,
    site_entry: ConfigEntry,
    controller: SiteCapacityController,
    *,
    forecast_domains: frozenset[str],
    expected: dict[str, Any],
    changes: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Turn the site's load balancing on or off, in place, and persist it. Lock held.

    The running controller changes first and the entry is persisted second: a crash between leaves
    "on" over a controller that was turned off (balancing resumes after a restart) or "off" over one
    turned on (nothing written), never "off" over a charger left throttled. The accepted state is read
    back (stored value and controller must both match); otherwise the previous state is restored and
    `confirmation_failed` answers.
    """

    async def _refuse(code: str, restore: dict[str, Any] | None = None) -> None:
        raise SiteSettingsRefusal(
            code,
            await _site_block(hass, charger_entry_id, forecast_domains=forecast_domains, site_entry=site_entry),
            restore,
        )

    desired = changes[_ACTIVE_CONTROL]
    if set(changes) != {_ACTIVE_CONTROL} or not isinstance(desired, bool):
        await _refuse(ERROR_INVALID_VALUE)
    if _ACTIVE_CONTROL in expected:
        expected_active = expected[_ACTIVE_CONTROL]
        if not isinstance(expected_active, bool):
            await _refuse(ERROR_INVALID_VALUE)
        if expected_active != controller.active_control_enabled:
            await _refuse(ERROR_CONFLICT)

    previous_live = controller.active_control_enabled
    previous_stored = _persisted_active_control(site_entry)
    restore: dict[str, Any] | None = None

    try:
        if desired:
            outcome = await controller.async_enable_active_control()
            if outcome not in (ENABLE_ENABLED, ENABLE_ALREADY):
                # A site that cannot be actively controlled is never newly turned on.
                await _refuse(ERROR_ACTIVE_CONTROL_UNAVAILABLE)
        else:
            restore = serialize_restore(hass, await controller.async_disable_active_control())
    except SiteControllerClosed:
        raise SiteSettingsRefusal(ERROR_UNAVAILABLE) from None

    if not _live(hass, site_entry, controller):
        # Unloaded or reloaded meanwhile: keep the stored value (a reload rebuilds from it) and
        # report the site unavailable, never "disabled".
        raise SiteSettingsRefusal(ERROR_UNAVAILABLE, None, restore)

    if previous_stored != desired:
        updated_data = dict(site_entry.data)
        updated_data[_ACTIVE_CONTROL] = desired
        hass.config_entries.async_update_entry(site_entry, data=updated_data)

    if _persisted_active_control(site_entry) != desired or controller.active_control_enabled != desired:
        # Read back, it is not what was asked: keep the previously confirmed value everywhere.
        if previous_stored != _persisted_active_control(site_entry):
            hass.config_entries.async_update_entry(
                site_entry, data={**site_entry.data, _ACTIVE_CONTROL: previous_stored}
            )
        try:
            if previous_live and not controller.active_control_enabled:
                await controller.async_enable_active_control()
            elif not previous_live and controller.active_control_enabled:
                await controller.async_disable_active_control()
        except SiteControllerClosed:
            pass
        await _refuse(ERROR_CONFIRMATION_FAILED, restore)

    return (
        await _site_block(hass, charger_entry_id, forecast_domains=forecast_domains, site_entry=site_entry),
        restore,
    )


def _forget_energy_reads(hass: HomeAssistant, site_entry_id: str) -> None:
    """Drop the site's kept energy flow, histories and pies: a meter moved between the house and the heat changes
    them at once, not at the next 5-minute row."""
    for forget in (forget_cached_flow, forget_cached_history, forget_cached_loads, forget_cached_heat, forget_cached_heat_history, forget_cached_savings):
        forget(hass, site_entry_id)


def _with_target(
    hass: HomeAssistant, charger_id: Any, changes: Any, answer: dict[str, Any], site_id: Any = None
) -> dict[str, Any]:
    """`answer` with the site's import target as stored now (`import_target_kw`), where the request named it: the
    `site` block does not carry it (the dashboard's `grid_tariff.demand.import_target_kw` does); likewise the
    meter choices and the priority list."""
    if not isinstance(changes, dict) or not any(key in changes for key in (_IMPORT_TARGET, _METER_BELONGS, _PRIORITY)):
        return answer
    if site_id is not None:
        site_entry = lookup_site(hass, site_id)[0]
    elif isinstance(charger_id, str):
        site_entry = site_binding(hass, charger_id)
    else:
        return answer
    out = dict(answer)
    if _IMPORT_TARGET in changes:
        out[_IMPORT_TARGET] = None if site_entry is None else stored_import_target_kw(site_entry.data)
    if _METER_BELONGS in changes:
        out[_METER_BELONGS] = {} if site_entry is None else stored_belongs(site_entry.data, CONF_METER_BELONGS)
    if _PRIORITY in changes:
        out[_PRIORITY] = None if site_entry is None else priority_block(hass, site_entry, writable=True)
    return out


def _envelope(site: dict[str, Any] | None, restore: dict[str, Any] | None) -> dict[str, Any]:
    """The success answer: this contract's version, the re-read `site` block and the `restore`."""
    return {
        "api_version": SITE_SETTINGS_API_VERSION,
        "ok": True,
        "error": None,
        "site": site,
        "restore": restore,
    }


def _failure(
    code: str, site: dict[str, Any] | None, restore: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The refusal: a stable code and no prose, in the same envelope shape as a success."""
    return {
        "api_version": SITE_SETTINGS_API_VERSION,
        "ok": False,
        "error": code,
        "site": site,
        "restore": restore,
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/update_site_settings",
        # Version is judged in the handler so a wrong one gets this contract's stable code.
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
        # In place of `charger_id`: the site itself, with or without chargers.
        vol.Optional("site_id"): object,
        vol.Optional("expected"): object,
        vol.Optional("changes"): object,
    }
)
@websocket_api.async_response
async def websocket_update_site_settings(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Update one site's solar priority and/or hybrid forecast sources, or its load-balancing
    opt-in. Admin only.

    Every outcome, `not_admin` included, answers through `connection.send_result` in one envelope
    shape, so a client has one code path.
    """
    version = msg.get("api_version")
    if isinstance(version, bool) or version != SITE_SETTINGS_API_VERSION:
        send_unsupported_version(connection, msg, SITE_SETTINGS_API_VERSION)
        return
    if not is_admin(connection):
        connection.send_result(msg["id"], _failure(ERROR_NOT_ADMIN, None))
        return
    try:
        site, restore = await async_update_site_settings(
            hass,
            msg.get("charger_id"),
            expected=msg.get("expected"),
            changes=msg.get("changes"),
            site_id=msg.get("site_id"),
        )
    except SiteSettingsRefusal as refusal:
        connection.send_result(msg["id"], _failure(refusal.code, refusal.site, refusal.restore))
        return
    answer = _envelope(site, restore)
    connection.send_result(
        msg["id"], _with_target(hass, msg.get("charger_id"), msg.get("changes"), answer, msg.get("site_id"))
    )


async def async_webhook_update_site_settings(
    hass: HomeAssistant, entry: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_site_settings` over the webhook: solar priority, forecast sources and the import target.

    Same core, compare-and-set and envelope as the WebSocket command; the charger is the webhook's
    own entry. Naming `active_control_enabled` is `spotnav_not_permitted_over_webhook` and nothing is
    written. Returns `(http_status, body)`.
    """
    version = payload.get("api_version")
    if version is not None and (isinstance(version, bool) or version != SITE_SETTINGS_API_VERSION):
        return 400, _failure(ERROR_UNSUPPORTED_VERSION, None)
    try:
        site, restore = await async_update_site_settings(
            hass,
            entry.entry_id,
            expected=payload.get("expected"),
            changes=payload.get("changes"),
            active_control_writable=False,
        )
    except SiteSettingsRefusal as refusal:
        status = {
            ERROR_CONFLICT: 409,
            ERROR_NOT_PERMITTED_OVER_WEBHOOK: 403,
        }.get(refusal.code, 400)
        return status, _with_target(hass, entry.entry_id, payload.get("changes"), _failure(refusal.code, refusal.site))
    return 200, _with_target(hass, entry.entry_id, payload.get("changes"), _envelope(site, restore))


async def async_site_webhook_update_site_settings(
    hass: HomeAssistant, site: ConfigEntry, payload: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """`update_site_settings` over the site webhook (`api/site_entry_webhook.py`): as over the charger webhook, but
    the site is the webhook's own (the `site_id` path, a site without chargers too). Returns `(http_status, body)`."""
    version = payload.get("api_version")
    if version is not None and (isinstance(version, bool) or version != SITE_SETTINGS_API_VERSION):
        return 400, _failure(ERROR_UNSUPPORTED_VERSION, None)
    changes = payload.get("changes")
    try:
        written, restore = await async_update_site_settings(
            hass,
            None,
            expected=payload.get("expected"),
            changes=changes,
            active_control_writable=False,
            site_id=site.entry_id,
        )
    except SiteSettingsRefusal as refusal:
        status = {ERROR_CONFLICT: 409, ERROR_NOT_PERMITTED_OVER_WEBHOOK: 403}.get(refusal.code, 400)
        return status, _with_target(hass, None, changes, _failure(refusal.code, refusal.site), site.entry_id)
    return 200, _with_target(hass, None, changes, _envelope(written, restore), site.entry_id)


@callback
def async_setup_site_settings_api(hass: HomeAssistant) -> None:
    """Register this contract's one command once for the domain, not once per config entry."""
    websocket_api.async_register_command(hass, websocket_update_site_settings)
