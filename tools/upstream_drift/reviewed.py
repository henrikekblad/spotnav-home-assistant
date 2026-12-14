"""Misses a person has looked at and found to be no drift.

A key SpotNav reads may be built at run time upstream (`f"{home}_rt_{key}"`, `f"current_{phase}"`) or a state may
come from the charger's firmware or a library that is not among the sources, so the plain text search cannot see
it. Each entry says why, and may name `evidence` (all of it must still be found, as keys, fragments or states) so
that the thing vanishing is still caught. An entry SpotNav no longer relies on is reported, to be removed.

Never put a real miss here to quiet the canary: it stays red until SpotNav follows the integration.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Reviewed:
    reason: str
    evidence: tuple[str, ...] = ()

    def holds(self, index: object) -> bool:
        return all(
            index.has_key(item) or index.has_fragment(item) or index.has_value(item)  # type: ignore[attr-defined]
            for item in self.evidence
        )


def _entry(domain: str, kind: str, name: str, reason: str, *evidence: str) -> tuple[tuple[str, str, str], Reviewed]:
    return (domain, kind, name), Reviewed(reason, evidence)


REVIEWED: dict[tuple[str, str, str], Reviewed] = dict(
    (
        _entry("tibber", "key", "rt_power", "unique id is f'{home_id}_rt_{description.key}'", "power"),
        _entry("tibber", "key", "rt_powerproduction", "unique id is f'{home_id}_rt_{description.key}'", "powerproduction"),
        _entry("tibber", "fragment", "rt_currentl", "unique id is f'{home_id}_rt_{description.key}'", "currentl1"),
        _entry("tibber", "fragment", "rt_voltagephase", "unique id is f'{home_id}_rt_{description.key}'", "voltagephase1"),
        _entry("enphase_envoy", "fragment", "net_consumption_l", "phase suffix added at run time", "net_consumption"),
        _entry("enphase_envoy", "fragment", "net_ct_current_l", "phase suffix added at run time", "net_ct_current"),
        _entry("enphase_envoy", "fragment", "voltage_l", "phase suffix added at run time", "voltage"),
        _entry("nexblue", "key", "current_1|current_2|current_3", "key is f'current_{phase}'", "current_{phase}"),
        _entry(
            "solaredge_modbus_multi", "key", "b1_dc_power",
            "unique id is the battery's f'{model}_{serial}_B{battery_id}' plus '_dc_power'",
            "_b{self.battery_id}", "_dc_power",
        ),
        _entry("solarman", "fragment", "external_ct", "entity names come from the inverter definitions (YAML)", "external ct"),
        _entry("solarman", "fragment", "grid_l", "entity names come from the inverter definitions (YAML)", "grid"),
        _entry(
            "myenergi", "key", "power-ct_internal_load", "key is f'power-{key}' for the CT groups of pymyenergi",
            "power-{key}", "internal load",
        ),
        _entry("goecharger", "value", "waiting for vehicle", "the status text comes from the go-e library, not the integration"),
        _entry("smartevse", "value", "charging", "states come from the charger's firmware over MQTT/JSON"),
        _entry("smartevse", "value", "connected to ev", "states come from the charger's firmware over MQTT/JSON"),
        # EcoFlow: one adapter for two integrations; these are ef_powerocean_tcpmodbus's (MaxGrmm), none of them
        # ecoflow_energy's (which is read only and states no size, reserve or power setpoint).
        *(
            _entry(
                "ecoflow_energy", "key", key, "ef_powerocean_tcpmodbus's entity, not ecoflow_energy's (read only there)",
                "soc_pct", "batt_charge_energy_kwh",
            )
            for key in ("battery_capacity", "battery_reserve_effective", "charge_battery_power", "discharge_battery_power")
        ),
        _entry(
            "ecoflow_energy", "value", "self_consumption",
            "ef_powerocean_tcpmodbus's operating_mode state; ecoflow_energy's work_mode select says self_use", "self_use",
        ),
        # FoxESS: invbatvolt_1 and _2 are built from the key `f"invbatvolt{key_suffix}"` with the index of the input.
        *(
            _entry(
                "foxess_modbus", "key", key, "key is f'invbatvolt_{index}' (one per battery input of the H3 models)",
                'key=f"invbatvolt{key_suffix}"', 'key_suffix = f"_{index}" if index is not None else ""', f"index={index}",
            )
            for index, key in ((1, "invbatvolt_1"), (2, "invbatvolt_2"))
        ),
        # GivEnergy: one adapter for GivTCP (mqtt, not among the sources) and givenergy_local, which names its counters
        # `battery_e_charge_total` per module and has no rating (read only, not mapped).
        *(
            _entry(
                "givenergy_local", "fragment", name, "GivTCP's key (platform mqtt); givenergy_local has no such entity",
                "battery_e_charge_total", "{self.data.serial_number}_{entity_description.key}",
            )
            for name in ("battery_charge_energy_total_kwh", "battery_discharge_energy_total_kwh", "invertor_max_bat_rate")
        ),
        _entry(
            "goodwe", "fragment", "grid_export_limit_switch",
            "the enable switch exists only in the HACS fork (mletenay); core has the number alone and the role is optional",
            "grid_export_limit",
        ),
        # Kostal: one adapter for core `kostal_plenticore` and HACS `kostal_modbus_control`, each with entities of its own.
        _entry(
            "kostal_plenticore", "fragment", "local_battery",
            "core's unique id is f'{entry_id}_{module_id}_{data_id}' with module devices:local and data Battery:MinSoc",
            '{self.entry_id}_{self.module_id}_{self.data_id}', 'module_id="devices:local"', 'data_id="battery:minsoc"',
        ),
        _entry(
            "kostal_modbus_control", "fragment", "local_battery",
            "core's number devices:local_Battery:MinSoc; the HACS integration's minimum SoC is its own limit, not read",
            "KostalMinSocLimitNumber",
        ),
        *(
            _entry(
                "kostal_plenticore", kind, name, "an entity or state of the HACS kostal_modbus_control, not of core",
                "devices:local",
            )
            for kind, name in (
                ("key", "battery_mgmt_mode"), ("key", "battery_work_capacity"), ("key", "block_charge"),
                ("key", "block_discharge"), ("key", "charge_rate"), ("key", "charge_start"),
                ("key", "discharge_start"), ("key", "inverter_control"), ("key", "predbat_mode"),
                ("key", "software_version"), ("value", "disabled"), ("value", "not installed"),
                ("value", "external battery management via modbus protocol"),
                ("value", "no external battery management"),
            )
        ),
        # LuxPower: the unique id is f'{prefix}_{register}_{name}' (a calculated entity joins its registers), from
        # `entity_descriptions/*.py` ("register": I_..., "name": "...") and `constants/*_registers.py`.
        *(
            _entry("lxp_modbus", kind, name, "unique id is f'{prefix}_{register}_{name}'", *evidence)
            for kind, name, evidence in (
                ("key", "5_battery_soc", ("i_soc_soh = 5", '"name": "battery soc"')),
                ("key", "4_battery_voltage", ("i_vbat = 4", '"name": "battery voltage"')),
                ("key", "97_battery_capacity", ("i_bat_capacity = 97", '"name": "battery capacity"')),
                ("key", "81_bms_max_charge_current", ("i_bms_max_chg_curr = 81", '"name": "bms max charge current"')),
                ("key", "82_bms_max_discharge_current", ("i_bms_max_dischg_curr = 82", '"name": "bms max discharge current"')),
                ("key", "10_11_battery_flow", ("i_pcharge = 10", "i_pdischarge = 11", '"name": "battery flow"')),
                ("key", "50_51_charge_energy_total", ("i_echg_all_l = 50", "i_echg_all_h = 51", '"name": "charge energy total"')),
                (
                    "key", "52_53_discharge_energy_total",
                    ("i_edischg_all_l = 52", "i_edischg_all_h = 53", '"name": "discharge energy total"'),
                ),
                ("key", "21_ac_charging", ("h_function_enable_1 = 21", '"name": "ac charging"')),
                ("key", "21_forced_discharge", ("h_function_enable_1 = 21", '"name": "forced discharge"')),
                ("fragment", "105_on", ("h_eod_soc = 105", '"name": "on-grid cut-off soc"')),
                ("fragment", "grid_cut", ("h_eod_soc = 105", '"name": "on-grid cut-off soc"')),
            )
        ),
        # Marstek: one adapter for two integrations; these are marstek_modbus's (the control's), which the other has not.
        *(
            _entry(
                "marstek_local_api", kind, name, "marstek_modbus's entity or state; marstek_local_api has no such entity",
                "battery_soc", "operating_mode",
            )
            for kind, name in (
                ("key", "discharging_cutoff_capacity"), ("key", "force_mode"), ("key", "max_discharge_power"),
                ("key", "rs485_control_mode"), ("key", "set_charge_power"), ("key", "total_charging_energy"),
                ("key", "total_discharging_energy"), ("value", "anti_feed"),
            )
        ),
        # RCT Power: the unique id is f'{entry id}-{object id in decimal}'; the object id is the rctclient registry's
        # (hex there), reached through the entity's key (`battery.soc`).
        *(
            _entry(
                "rct_power", "fragment", decimal, f"unique id ends in the object id in decimal ({hex_id}, {name})",
                f"object_id=0x{hex_id}", f'key="{name}"',
            )
            for decimal, hex_id, name in (
                ("1074725211", "400f015b", "g_sync.p_acc_lp"),
                ("1433419803", "5570401b", "battery.stored_energy"),
                ("2509844671", "959930bf", "battery.soc"),
                ("2835560576", "a9033880", "battery.used_energy"),
                ("3458625295", "ce266f0f", "power_mng.soc_min"),
            )
        ),
        # Sessy: the unique id is f'sessy-{serial}-sensor-{name without spaces}'.lower().
        *(
            _entry(
                "sessy", "fragment", name.replace(" ", "").lower(), "unique id is sessy-<serial>-sensor-<name without spaces>",
                f'"{name.lower()}",', 'unique_id_suffix = f"sensor-{name.replace(\' \', \'\')}"',
            )
            for name in ("Charged Energy", "Discharged Energy", "Minimum State of Charge", "State of Charge")
        ),
        # Solarman (Deye profiles): the unique id is slugify(entry id, slugify(name, platform)) of the YAML item.
        *(
            _entry(
                "solarman", "fragment", name, "key is slugify(item name, platform) of the Deye profiles' YAML",
                "def entity_key(object: dict)", f'- name: "{item}"',
            )
            for name, item in (
                ("battery_max_charg", "Battery Max Charging Current"),
                ("battery_max_discharg", "Battery Max Discharging Current"),
            )
        ),
        _entry(
            "solarman", "key", "battery_capacity_sensor", "key is slugify(item name, platform): the item 'Battery Capacity'",
            "def entity_key(object: dict)", "class SolarmanBatteryCapacitySensor", '- name: "battery capacity"',
        ),
        # Solis: the unique id is f'solis_modbus_{serial}_{register}_{on_value or bit_position}' for a switch
        # (`helpers.unique_id_generator_binary`) and f'..._{register}_select' for a select.
        _entry(
            "solis_modbus", "key", "43110_select", "unique id is f'{DOMAIN}_{serial}_{register}_select' (the Storage Mode select)",
            'unique_id_generator(modbus_controller, entity_definition["register"], "select")',
            '"register": 43110,', '"name": "storage mode"',
        ),
        *(
            _entry(
                "solis_modbus", "key", key, f"switch unique id is f'{{DOMAIN}}_{{serial}}_{{register}}_{{bit or on_value}}': {what}",
                "{register}_{on_value if on_value is not None else bit_position}", *evidence,
            )
            for key, what, evidence in (
                ("43073_4", "register 43073 bit 4", ('"register": 43073,', '"name": "grid feed in power limit switch"')),
                ("43110_5", "register 43110 bit 5", ('"register": 43110,', '"name": "allow grid to charge the battery"')),
                ("43135_1", "register 43135 on_value 1", ('"register": 43135,', '"name": "rc force battery charge", "on_value": 1')),
                ("43135_2", "register 43135 on_value 2", ('"register": 43135,', '"name": "rc force battery discharge", "on_value": 2')),
            )
        ),
        *(
            _entry(
                "solis_modbus", "key", f"43707_{bit}",
                f"switch unique id is f'{{DOMAIN}}_{{serial}}_43707_{{bit_position}}': {name} (bit {bit})",
                "{register}_{on_value if on_value is not None else bit_position}", '"register": 43707,',
                f'{{"name": "{name.lower()}", "bit_position": {bit}}}',
            )
            for bit, name in enumerate(
                [f"Grid Time of Use Charging Period {n}" for n in range(1, 7)]
                + [f"Grid Time of Use Discharge Period {n}" for n in range(1, 7)]
            )
        ),
        _entry(
            "zendure_ha", "key", "zendure_manager_operation",
            "unique id is snakecase(f'{device name}_{name}'): the device 'Zendure Manager' and its select 'Operation'",
            'snakecase(f"{self.device.name.lower()}_{uniqueid}")', 'entitydevice.__init__(self, hass, "zendure manager", "zendure manager")',
            'zendurerestoreselect(self, "operation"',
        ),
        _entry(
            "teslemetry", "fragment", "total_pack_energy",
            "removed in core 2026.10 (#183043): Tesla's API no longer sends it, so no install had it; tesla_fleet keeps "
            "the sensor and SpotNav learns the size where it is missing",
        ),
    )
)
