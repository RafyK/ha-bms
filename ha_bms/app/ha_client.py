"""Home Assistant Core API client with Supervisor auto-auth and Demo mode.

Inside a Home Assistant App (Add-on) with `homeassistant_api: true`, Supervisor
injects `SUPERVISOR_TOKEN` and exposes Home Assistant Core at
`http://supervisor/core/api`. For standalone local testing, set `HA_URL` and
`HA_TOKEN` (or `HEMS_DEMO_MODE=1` for synthetic mock data).
"""
from __future__ import annotations

import datetime
import logging
import math
import os
from typing import Any

import requests

logger = logging.getLogger("hems.ha_client")


def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("", "unknown", "unavailable", "none", "nan"):
        return default
    try:
        v = float(s)
        return default if math.isnan(v) or math.isinf(v) else v
    except (ValueError, TypeError):
        return default


def _build_demo_states() -> list[dict[str, Any]]:
    """Build realistic synthetic HA entity states for local UI/engine testing."""
    now = datetime.datetime.now().replace(minute=0, second=0, microsecond=0)
    today_date = now.date()
    tomorrow_date = today_date + datetime.timedelta(days=1)

    buy_profile = [
        0.19, 0.17, 0.15, 0.14, 0.14, 0.16,
        0.22, 0.27, 0.25, 0.20, 0.15, 0.11,
        0.09, 0.08, 0.09, 0.13, 0.21, 0.31,
        0.36, 0.34, 0.29, 0.25, 0.22, 0.20,
    ]
    sell_profile = [
        0.04, 0.03, 0.02, 0.01, 0.01, 0.02,
        0.09, 0.15, 0.13, 0.08, 0.04, 0.01,
        -0.01, -0.02, -0.01, 0.03, 0.10, 0.19,
        0.24, 0.22, 0.16, 0.12, 0.07, 0.05,
    ]

    prices_today = []
    sell_today = []
    prices_tom = []
    sell_tom = []
    for h in range(24):
        dt_t = datetime.datetime.combine(today_date, datetime.time(hour=h))
        dt_tm = datetime.datetime.combine(tomorrow_date, datetime.time(hour=h))
        prices_today.append({"time": dt_t.isoformat(), "price": buy_profile[h]})
        sell_today.append({"time": dt_t.isoformat(), "price": sell_profile[h]})
        prices_tom.append({"time": dt_tm.isoformat(), "price": round(buy_profile[h] * 0.96, 4)})
        sell_tom.append({"time": dt_tm.isoformat(), "price": round(sell_profile[h] * 0.95, 4)})

    solcast_today = []
    solcast_tom = []
    for h in range(24):
        kw = max(0.0, round(4.8 * math.sin(max(0.0, (h - 6) / 14.0) * math.pi), 3)) if 6 <= h <= 20 else 0.0
        for m in (0, 30):
            dt_t = datetime.datetime.combine(today_date, datetime.time(hour=h, minute=m))
            dt_tm = datetime.datetime.combine(tomorrow_date, datetime.time(hour=h, minute=m))
            solcast_today.append({"period_start": dt_t.isoformat(), "pv_estimate": kw})
            solcast_tom.append({"period_start": dt_tm.isoformat(), "pv_estimate": round(kw * 0.85, 3)})

    eupp_series = []
    for day_off in range(0, 14):
        d = today_date + datetime.timedelta(days=day_off)
        factor = 0.80 if day_off in (3, 4) else 1.0
        for h in range(24):
            dt = datetime.datetime.combine(d, datetime.time(hour=h))
            epex_mwh = max(-10.0, (buy_profile[h] - 0.123) / 1.21 * 1000.0 * factor)
            eupp_series.append({"ts_local": dt.isoformat(), "price_eur_mwh": round(epex_mwh, 2)})

    return [
        {"entity_id": "sensor.electricity_meter_power_consumption", "state": "480", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.electricity_meter_power_production", "state": "2450", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.electricity_meter_power_production_phase_l1", "state": "900", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.electricity_meter_power_production_phase_l2", "state": "800", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.electricity_meter_power_production_phase_l3", "state": "750", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.growatt_inverter_output_power", "state": "3100", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "number.growatt_active_power_rate", "state": "100", "attributes": {"unit_of_measurement": "%"}},
        {"entity_id": "sensor.anker_solix_solarbank_max_ac_221_battery", "state": "44", "attributes": {"unit_of_measurement": "%", "device_class": "battery"}},
        {"entity_id": "sensor.anker_solix_solarbank_max_ac_221_battery_capacity", "state": "7.0", "attributes": {"unit_of_measurement": "kWh", "device_class": "energy_storage"}},
        {"entity_id": "sensor.anker_solix_solarbank_max_ac_221_ac_power", "state": "0", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "select.anker_solix_solarbank_max_ac_221_grid_flow", "state": "charge", "attributes": {"options": ["charge", "discharge"]}},
        {"entity_id": "number.anker_solix_solarbank_max_ac_221_power_control", "state": "0", "attributes": {"unit_of_measurement": "W"}},
        {"entity_id": "select.anker_solix_solarbank_max_ac_221_operating_mode", "state": "third_party", "attributes": {"options": ["self_consumption", "third_party"]}},
        {"entity_id": "sensor.emvv5scc_power", "state": "0", "attributes": {"unit_of_measurement": "W", "device_class": "power"}},
        {"entity_id": "sensor.emvv5scc_status", "state": "awaiting_start", "attributes": {}},
        {"entity_id": "binary_sensor.tesly_plugged_in", "state": "on", "attributes": {}},
        {"entity_id": "sensor.tesly_usable_battery_level", "state": "54", "attributes": {"unit_of_measurement": "%"}},
        {"entity_id": "sensor.tesly_battery_level", "state": "55", "attributes": {"unit_of_measurement": "%"}},
        {"entity_id": "sensor.tesly_charge_limit_soc", "state": "85", "attributes": {"unit_of_measurement": "%"}},
        {"entity_id": "sensor.tesly_rated_battery_range", "state": "238", "attributes": {"unit_of_measurement": "km"}},
        {"entity_id": "input_boolean.solarbank_scheduler_enabled", "state": "on", "attributes": {}},
        {"entity_id": "input_boolean.easee_smart_charging_enabled", "state": "on", "attributes": {}},
        {"entity_id": "input_boolean.saldering_regeling_active", "state": "on", "attributes": {}},
        {"entity_id": "input_select.easee_phase_mode", "state": "Auto", "attributes": {"options": ["Auto", "1-Phase", "3-Phase"]}},
        {"entity_id": "input_select.easee_single_phase_selection", "state": "L1", "attributes": {"options": ["L1", "L2", "L3"]}},
        {
            "entity_id": "sensor.nextenergy_buy_average_electricity_price",
            "state": str(buy_profile[now.hour]),
            "attributes": {"prices_today": prices_today, "prices_tomorrow": prices_tom},
        },
        {
            "entity_id": "sensor.nextenergy_sell_average_electricity_price",
            "state": str(sell_profile[now.hour]),
            "attributes": {"prices_today": sell_today, "prices_tomorrow": sell_tom},
        },
        {
            "entity_id": "sensor.eu_power_prices_raw_data",
            "state": "ok",
            "attributes": {"series": eupp_series},
        },
        {
            "entity_id": "sensor.attic_solcast_pv_forecast_forecast_today",
            "state": "21.4",
            "attributes": {"detailedForecast": solcast_today},
        },
        {
            "entity_id": "sensor.attic_solcast_pv_forecast_forecast_tomorrow",
            "state": "18.2",
            "attributes": {"detailedForecast": solcast_tom},
        },
    ]


class HAClient:
    """Thin, memoized Home Assistant REST API client."""

    def __init__(self) -> None:
        self.demo_mode: bool = os.environ.get("HEMS_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
        supervisor_token = os.environ.get("SUPERVISOR_TOKEN", "").strip()
        explicit_url = os.environ.get("HA_URL", "").strip().rstrip("/")
        explicit_token = os.environ.get("HA_TOKEN", "").strip()

        if explicit_url and explicit_token:
            self.api_base = f"{explicit_url}/api"
            self.token = explicit_token
            self.connection_mode = "external_token"
        elif supervisor_token:
            self.api_base = "http://supervisor/core/api"
            self.token = supervisor_token
            self.connection_mode = "supervisor"
        else:
            self.api_base = f"{explicit_url or 'http://homeassistant.local:8123'}/api"
            self.token = explicit_token
            self.connection_mode = "demo" if self.demo_mode else "unauthenticated"

        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        self._all_states: list[dict[str, Any]] | None = None
        self._state_map: dict[str, dict[str, Any] | None] = {}
        self.last_error: str | None = None
        self.recorded_actions: list[dict[str, Any]] = []

    def clear_cache(self) -> None:
        self._all_states = None
        self._state_map.clear()
        self.recorded_actions = []

    def get_all_states(self) -> list[dict[str, Any]]:
        if self._all_states is not None:
            return self._all_states
        if self.demo_mode:
            self._all_states = _build_demo_states()
            for item in self._all_states:
                self._state_map[item["entity_id"]] = item
            self.last_error = None
            return self._all_states
        try:
            resp = requests.get(f"{self.api_base}/states", headers=self.headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            self._all_states = data if isinstance(data, list) else []
            for item in self._all_states:
                if isinstance(item, dict) and "entity_id" in item:
                    self._state_map[item["entity_id"]] = item
            self.last_error = None
            return self._all_states
        except Exception as exc:
            self.last_error = f"HA /states failed ({self.api_base}): {exc}"
            logger.error(self.last_error)
            self._all_states = []
            return self._all_states

    def get_state(self, entity_id: str | None, use_cache: bool = True) -> dict[str, Any] | None:
        if not entity_id:
            return None
        entity_id = entity_id.strip()
        if not entity_id:
            return None
        if use_cache:
            if self._all_states is None:
                self.get_all_states()
            if entity_id in self._state_map:
                return self._state_map[entity_id]
            if self._all_states:
                self._state_map[entity_id] = None
                return None

        if self.demo_mode:
            return None

        try:
            resp = requests.get(f"{self.api_base}/states/{entity_id}", headers=self.headers, timeout=10)
            if resp.status_code == 404:
                if use_cache:
                    self._state_map[entity_id] = None
                return None
            resp.raise_for_status()
            data = resp.json()
            if use_cache:
                self._state_map[entity_id] = data
            return data
        except Exception as exc:
            logger.debug("get_state failed for %s: %s", entity_id, exc)
            return None

    def find_entity(
        self,
        domain: str,
        include_all: tuple[str, ...] = (),
        include_any: tuple[str, ...] = (),
        include_any_2: tuple[str, ...] = (),
        exclude_any: tuple[str, ...] = (),
        device_class: str | None = None,
    ) -> str | None:
        for item in self.get_all_states():
            eid = item.get("entity_id", "")
            if not eid.startswith(f"{domain}."):
                continue
            if any(tok not in eid for tok in include_all):
                continue
            if include_any and not any(tok in eid for tok in include_any):
                continue
            if include_any_2 and not any(tok in eid for tok in include_any_2):
                continue
            if any(tok in eid for tok in exclude_any):
                continue
            if device_class is not None:
                dc = item.get("attributes", {}).get("device_class")
                if dc != device_class:
                    continue
            return eid
        return None

    def get_sensor_float(self, entity_id: str | None, default: float = 0.0) -> float:
        data = self.get_state(entity_id)
        if not data:
            return default
        val = safe_float(data.get("state"), default)
        return default if val is None else val

    def get_power_w(self, entity_id: str | None, default: float = 0.0) -> float:
        data = self.get_state(entity_id)
        if not data:
            return default
        val = safe_float(data.get("state"), None)
        if val is None:
            return default
        unit = str(data.get("attributes", {}).get("unit_of_measurement", "W")).strip().lower()
        if unit == "kw":
            val *= 1000.0
        return val

    def call_service(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        *,
        dry_run: bool = False,
        reason: str = "",
    ) -> bool:
        entry = {
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "service": f"{domain}.{service}",
            "data": data,
            "dry_run": dry_run,
            "reason": reason,
        }
        self.recorded_actions.append(entry)
        if dry_run or self.demo_mode:
            logger.info("[DRY-RUN] %s.%s %s (%s)", domain, service, data, reason)
            return True
        try:
            resp = requests.post(
                f"{self.api_base}/services/{domain}/{service}",
                headers=self.headers,
                json=data,
                timeout=12,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.error("call_service %s.%s failed: %s", domain, service, exc)
            return False

    def publish_sensor(self, entity_id: str, state: Any, attributes: dict[str, Any]) -> bool:
        if self.demo_mode:
            return True
        try:
            resp = requests.post(
                f"{self.api_base}/states/{entity_id}",
                headers=self.headers,
                json={"state": str(state), "attributes": attributes},
                timeout=10,
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            logger.warning("publish_sensor %s failed: %s", entity_id, exc)
            return False

    def get_history(self, entity_id: str, days: int = 7) -> list[dict[str, Any]]:
        if self.demo_mode or not entity_id:
            return []
        try:
            end = datetime.datetime.now()
            start = end - datetime.timedelta(days=days)
            url = f"{self.api_base}/history/period/{start.isoformat()}"
            params = {
                "filter_entity_id": entity_id,
                "end_time": end.isoformat(),
                "minimal_response": "true",
            }
            resp = requests.get(url, headers=self.headers, params=params, timeout=20)
            resp.raise_for_status()
            payload = resp.json()
            return payload[0] if isinstance(payload, list) and payload else []
        except Exception as exc:
            logger.warning("get_history failed for %s: %s", entity_id, exc)
            return []
