"""Configuration management for the HEMS Home Assistant App.

Loads Supervisor-generated /data/options.json (derived from config.yaml),
deep-merges defaults so missing optional keys always have safe values, and
persists live UI runtime overrides (toggles/phase mode) in DATA_DIR.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger("hems.config")

DEFAULT_CONFIG: dict[str, Any] = {
    "general": {
        "run_interval_seconds": 300,
        "dry_run": True,
        "saldering_active": True,
        "publish_ha_sensors": True,
        "log_level": "info",
    },
    "sensors": {
        "grid_import": "sensor.electricity_meter_power_consumption",
        "grid_export": "sensor.electricity_meter_power_production",
        "grid_export_l1": "sensor.electricity_meter_power_production_phase_l1",
        "grid_export_l2": "sensor.electricity_meter_power_production_phase_l2",
        "grid_export_l3": "sensor.electricity_meter_power_production_phase_l3",
        "saldering_entity": "input_boolean.saldering_regeling_active",
        "inverter_power": "",
        "inverter_rate": "",
        "battery_soc": "",
        "battery_capacity": "",
        "battery_power": "",
        "battery_total_charged": "",
        "battery_total_discharged": "",
        "battery_grid_flow": "",
        "battery_power_control": "",
        "battery_usage_mode": "",
        "ev_power": "sensor.emvv5scc_power",
        "ev_status": "sensor.emvv5scc_status",
        "ev_plugged_in": "binary_sensor.tesly_plugged_in",
        "ev_usable_soc": "sensor.tesly_usable_battery_level",
        "ev_battery_soc": "sensor.tesly_battery_level",
        "ev_charge_limit": "sensor.tesly_charge_limit_soc",
        "ev_rated_range": "sensor.tesly_rated_battery_range",
        "ev_phase_mode_entity": "input_select.easee_phase_mode",
        "ev_single_phase_entity": "input_select.easee_single_phase_selection",
    },
    "forecasts": {
        "solar_entities": [
            "sensor.attic_solcast_pv_forecast_forecast_today",
            "sensor.attic_solcast_pv_forecast_forecast_tomorrow",
            "sensor.attic_solcast_pv_forecast_forecast_day_3",
            "sensor.attic_solcast_pv_forecast_forecast_day_4",
            "sensor.attic_solcast_pv_forecast_forecast_day_5",
            "sensor.attic_solcast_pv_forecast_forecast_day_6",
            "sensor.attic_solcast_pv_forecast_forecast_day_7",
        ],
        "winter_low_solar_kwh": 8.0,
    },
    "prices": {
        "buy_price_entity": "sensor.nextenergy_buy_average_electricity_price",
        "sell_price_entity": "sensor.nextenergy_sell_average_electricity_price",
        "nordpool_buy_entity": "sensor.nextenergy_buy_price",
        "nordpool_sell_entity": "sensor.nextenergy_sell_price",
        "nordpool_raw_entity": "sensor.nordpool_kwh_nl_eur_3_10_021",
        "eupp_trend_entity": "sensor.eu_power_prices_raw_data",
        "eupp_api_key": "",
        "eupp_area": "NL",
        "retail_vat_mult": 1.21,
        "retail_tax_and_fee_eur": 0.12286,
        "saldering_tax_offset_eur": 0.12286,
        "nordpool_buy_addon_eur": 0.12286,
        "fallback_price_threshold": 0.13,
        "deep_trough_percentile": 0.10,
        "moderate_percentile": 0.20,
    },
    "battery": {
        "enabled": True,
        "scheduler_enabled_entity": "input_boolean.solarbank_scheduler_enabled",
        "capacity_wh": 7000.0,
        "min_soc_pct": 5.0,
        "max_soc_pct": 95.0,
        "bin_wh": 50.0,
        "max_charge_w": 3000.0,
        "max_discharge_w": 800.0,
        "round_trip_eff_pct": 82.5,
        "auto_calc_round_trip_eff": True,
        "zonnebonus_on_battery_export": True,
        "cycle_cost_per_kwh": 0.015,
        "prefer_solar_self_consumption": True,
        "live_solar_min_charge_w": 150.0,
        "min_margin_now": 0.01,
        "min_margin_far": 0.045,
        "min_hold_seconds": 240,
        "third_party_usage_mode": "third_party",
    },
    "ev_charger": {
        "enabled": True,
        "smart_charging_enabled_entity": "input_boolean.easee_smart_charging_enabled",
        "charger_id": "EMVV5SCC",
        "car_capacity_kwh": 70.0,
        "charging_efficiency": 0.90,
        "voltage": 230,
        "min_amps": 5,
        "max_amps": 16,
        "solar_start_amps": 6,
        "stop_hysteresis_w": 250,
        "min_session_minutes": 10,
        "default_phase_mode": "Auto",
        "default_single_phase": "L1",
        "idle_target_soc": 50.0,
        "emergency_floor_soc": 8.0,
        "moderate_target_soc": 65.0,
        "opportunistic_target_soc": 80.0,
        "winter_opportunistic_target_soc": 90.0,
        "reserve_range_km": 35.0,
        "urgent_hours": 1.5,
        "negative_sell_buffer_w": 400.0,
        "sync_ha_departure_helpers": True,
    },
    "inverter": {
        "enabled": True,
        "max_w": 7000.0,
        "min_curtail_pct": 0,
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = deep_merge(result[k], v)
        elif v is not None:
            result[k] = copy.deepcopy(v)
    return result


def resolve_data_dir() -> Path:
    env_dir = os.environ.get("HEMS_DATA_DIR")
    if env_dir:
        p = Path(env_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p
    supervisor_data = Path("/data")
    if supervisor_data.exists() and os.access(supervisor_data, os.W_OK):
        return supervisor_data
    local_data = Path.cwd() / "data"
    local_data.mkdir(parents=True, exist_ok=True)
    return local_data


class AppConfig:
    """Runtime configuration holder with persistent UI override support."""

    def __init__(self, options_path: Path | None = None, data_dir: Path | None = None):
        self.data_dir: Path = data_dir or resolve_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

        if options_path is not None:
            self.options_path = options_path
        elif os.environ.get("HEMS_OPTIONS_PATH"):
            self.options_path = Path(os.environ["HEMS_OPTIONS_PATH"])
        else:
            self.options_path = self.data_dir / "options.json"

        self.overrides_path = self.data_dir / "runtime_overrides.json"
        self.raw: dict[str, Any] = copy.deepcopy(DEFAULT_CONFIG)
        self.overrides: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        base = copy.deepcopy(DEFAULT_CONFIG)
        if self.options_path.exists():
            try:
                with self.options_path.open("r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    base = deep_merge(base, loaded)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to read %s: %s", self.options_path, exc)
        self.raw = base

        self.overrides = {}
        if self.overrides_path.exists():
            try:
                with self.overrides_path.open("r", encoding="utf-8") as f:
                    loaded_ov = json.load(f)
                if isinstance(loaded_ov, dict):
                    self.overrides = loaded_ov
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to read %s: %s", self.overrides_path, exc)

    def save_overrides(self, updates: dict[str, Any]) -> dict[str, Any]:
        for key, val in updates.items():
            if val is None:
                self.overrides.pop(key, None)
            else:
                self.overrides[key] = val
        try:
            with self.overrides_path.open("w", encoding="utf-8") as f:
                json.dump(self.overrides, f, indent=2)
        except OSError as exc:
            logger.error("Failed to save runtime overrides: %s", exc)
        return dict(self.overrides)

    def data_file(self, name: str) -> Path:
        return self.data_dir / name

    @property
    def general(self) -> dict[str, Any]:
        return self.raw["general"]

    @property
    def sensors(self) -> dict[str, Any]:
        return self.raw["sensors"]

    @property
    def forecasts(self) -> dict[str, Any]:
        return self.raw["forecasts"]

    @property
    def prices(self) -> dict[str, Any]:
        return self.raw["prices"]

    @property
    def battery(self) -> dict[str, Any]:
        return self.raw["battery"]

    @property
    def ev_charger(self) -> dict[str, Any]:
        return self.raw["ev_charger"]

    @property
    def inverter(self) -> dict[str, Any]:
        return self.raw["inverter"]

    @property
    def dry_run(self) -> bool:
        if "dry_run" in self.overrides:
            return bool(self.overrides["dry_run"])
        return bool(self.general.get("dry_run", True))

    def sanitized_summary(self) -> dict[str, Any]:
        """Return config safe for UI display (masks API keys)."""
        copy_cfg = copy.deepcopy(self.raw)
        if copy_cfg.get("prices", {}).get("eupp_api_key"):
            copy_cfg["prices"]["eupp_api_key"] = "***configured***"
        return {
            "options": copy_cfg,
            "overrides": dict(self.overrides),
            "data_dir": str(self.data_dir),
            "options_path": str(self.options_path),
        }
