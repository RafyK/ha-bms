"""Anker SOLIX Solarbank dynamic-programming optimizer and controller.

Optimizes home battery charge and discharge across today + confirmed tomorrow
prices using configurable Wh SoC bins, peak-shaving avoided retail cost,
saldering tax offset, Zonnebonus, and live solar surplus fallback.
"""
from __future__ import annotations

import datetime
import json
import logging
import math
from typing import Any

from .config import AppConfig
from .ha_client import HAClient, safe_float
from .price_store import MarketDataService

logger = logging.getLogger("hems.solarbank")

MIN_MARGIN_HORIZON_H = 36.0


class SolarbankController:
    def __init__(self, config: AppConfig, ha: HAClient, market: MarketDataService) -> None:
        self.cfg = config
        self.ha = ha
        self.market = market

    def resolve_entities(self) -> dict[str, str | None]:
        s = self.cfg.sensors
        soc_eid = (
            (s.get("battery_soc") or "").strip()
            or self.ha.find_entity("sensor", include_any=("anker", "solarbank"), device_class="battery")
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                include_any_2=("soc", "state_of_charge", "battery_level"),
            )
        )
        cap_eid = (
            (s.get("battery_capacity") or "").strip()
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                include_any_2=("battery_capacity", "total_capacity", "capacity"),
                exclude_any=("soc", "state_of_charge", "remaining", "charged", "discharged", "today"),
            )
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                exclude_any=("soc", "state_of_charge", "remaining", "charged", "discharged", "today"),
                device_class="energy_storage",
            )
        )
        power_sensor_eid = (
            (s.get("battery_power") or "").strip()
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                include_any_2=("ac_power", "grid_to_battery", "charging_power"),
                exclude_any=("soc", "state_of_charge", "battery", "energy", "voltage", "current", "temp"),
                device_class="power",
            )
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                exclude_any=("soc", "state_of_charge", "battery", "energy", "voltage", "current", "temp"),
                device_class="power",
            )
        )
        charged_energy_eid = (
            (s.get("battery_total_charged") or "").strip()
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                include_any_2=("charged", "charge_energy", "grid_to_battery", "ac_in_energy", "battery_charge"),
                exclude_any=("discharge", "power", "soc", "current", "voltage", "temp", "solar", "pv"),
                device_class="energy",
            )
        )
        discharged_energy_eid = (
            (s.get("battery_total_discharged") or "").strip()
            or self.ha.find_entity(
                "sensor",
                include_any=("anker", "solarbank"),
                include_any_2=("discharged", "discharge_energy", "battery_to_home", "ac_out_energy", "battery_discharge"),
                exclude_any=("power", "soc", "current", "voltage", "temp", "solar", "pv"),
                device_class="energy",
            )
        )
        grid_flow_eid = (
            (s.get("battery_grid_flow") or "").strip()
            or self.ha.find_entity("select", include_any=("anker", "solarbank"), include_any_2=("grid_flow",))
        )
        power_ctrl_eid = (
            (s.get("battery_power_control") or "").strip()
            or self.ha.find_entity(
                "number",
                include_any=("anker", "solarbank"),
                include_any_2=("power_control", "charge_power", "ac_power"),
            )
        )
        usage_eid = (
            (s.get("battery_usage_mode") or "").strip()
            or self.ha.find_entity(
                "select",
                include_any=("anker", "solarbank"),
                include_any_2=("operating_mode", "usage_mode", "work_mode"),
                exclude_any=("grid_flow", "device_runs_by_command"),
            )
            or self.ha.find_entity(
                "select",
                include_any=("anker", "solarbank"),
                include_any_2=("operating_mode", "usage_mode", "work_mode", "mode"),
                exclude_any=("grid_flow",),
            )
        )
        return {
            "soc": soc_eid,
            "capacity": cap_eid,
            "ac_power": power_sensor_eid,
            "charged_energy": charged_energy_eid,
            "discharged_energy": discharged_energy_eid,
            "grid_flow": grid_flow_eid,
            "power_control": power_ctrl_eid,
            "usage_mode": usage_eid,
        }

    def is_saldering_active(self) -> bool:
        if "saldering_active" in self.cfg.overrides:
            return bool(self.cfg.overrides["saldering_active"])
        sal_eid = (self.cfg.sensors.get("saldering_entity") or "").strip()
        if sal_eid:
            data = self.ha.get_state(sal_eid)
            if data and str(data.get("state", "")).lower() in ("on", "off"):
                return str(data.get("state")).lower() == "on"
        return bool(self.cfg.general.get("saldering_active", datetime.date.today().year <= 2026))

    def is_enabled(self) -> bool:
        if "battery_enabled" in self.cfg.overrides:
            return bool(self.cfg.overrides["battery_enabled"])
        if not self.cfg.battery.get("enabled", True):
            return False
        toggle_eid = (self.cfg.battery.get("scheduler_enabled_entity") or "").strip()
        if toggle_eid:
            st = self.ha.get_state(toggle_eid)
            if st and str(st.get("state", "")).lower() == "off":
                return False
        return True

    def get_battery_soc(self, entities: dict[str, str | None] | None = None) -> float:
        if entities is None:
            entities = self.resolve_entities()
        soc_eid = entities.get("soc")
        if soc_eid:
            data = self.ha.get_state(soc_eid)
            if data:
                val = safe_float(data.get("state"), None)
                if val is not None and 0.0 <= val <= 100.0:
                    return val
        return 50.0

    def get_battery_capacity_wh(self, entities: dict[str, str | None] | None = None) -> tuple[float, str]:
        """Deduce usable battery capacity in Wh from configured/discovered HA entity, falling back to config."""
        if entities is None:
            entities = self.resolve_entities()
        cap_eid = entities.get("capacity")
        if cap_eid:
            data = self.ha.get_state(cap_eid)
            if data:
                val = safe_float(data.get("state"), None)
                if val is not None and val > 0:
                    unit = str(data.get("attributes", {}).get("unit_of_measurement", "")).strip().lower()
                    cap_wh = val * 1000.0 if (unit == "kwh" or (unit == "" and val < 100.0)) else val
                    if 500.0 <= cap_wh <= 100000.0:
                        return round(cap_wh, 1), f"entity:{cap_eid}"
        return float(self.cfg.battery.get("capacity_wh", 7000.0)), "config"

    @staticmethod
    def _sum_energy_history_kwh(rows: list[dict[str, Any]], unit: str) -> float:
        """Sum positive increments from cumulative or daily-resetting HA energy counter history."""
        total = 0.0
        prev: float | None = None
        for row in rows:
            val = safe_float(row.get("state"), None)
            if val is None or val < 0.0:
                continue
            if prev is not None and val > prev:
                total += val - prev
            prev = val
        if unit.strip().lower() == "wh":
            total /= 1000.0
        return total

    def estimate_round_trip_efficiency(
        self,
        entities: dict[str, str | None] | None = None,
        cap_wh: float | None = None,
    ) -> dict[str, Any]:
        """Return effective AC-to-AC round-trip efficiency (%) and symmetric one-way efficiency.

        Starts at `battery.round_trip_eff_pct` (default 82.5%). When
        `battery.auto_calc_round_trip_eff` is enabled and 14-day HA history has
        sufficient charged/discharged energy (>= 5 kWh in, >= 4 kWh out),
        computes a SoC-corrected empirical RTE and blends smoothly up to 25 kWh.
        """
        bcfg = self.cfg.battery
        base_rte_pct = max(50.0, min(100.0, float(bcfg.get("round_trip_eff_pct", 82.5))))
        auto_calc = bool(bcfg.get("auto_calc_round_trip_eff", True))
        if entities is None:
            entities = self.resolve_entities()
        if cap_wh is None:
            cap_wh, _ = self.get_battery_capacity_wh(entities)

        def _pack(eff_pct: float, source: str, measured_pct: float | None = None, charged_kwh: float = 0.0, discharged_kwh: float = 0.0) -> dict[str, Any]:
            one_way = math.sqrt(eff_pct / 100.0)
            return {
                "round_trip_eff_pct": round(eff_pct, 1),
                "one_way_eff": round(one_way, 5),
                "one_way_eff_pct": round(one_way * 100.0, 2),
                "measured_rte_pct": round(measured_pct, 1) if measured_pct is not None else None,
                "config_rte_pct": round(base_rte_pct, 1),
                "rte_source": source,
                "charged_14d_kwh": round(charged_kwh, 2),
                "discharged_14d_kwh": round(discharged_kwh, 2),
            }

        if not auto_calc:
            return _pack(base_rte_pct, "config")

        today = datetime.date.today().isoformat()
        cache_path = self.cfg.data_file("rte_stats.json")
        if cache_path.exists():
            try:
                with cache_path.open("r", encoding="utf-8") as f:
                    cached = json.load(f)
                if (
                    cached.get("date") == today
                    and cached.get("config_rte_pct") == round(base_rte_pct, 1)
                    and isinstance(cached.get("result"), dict)
                ):
                    return cached["result"]
            except (json.JSONDecodeError, OSError):
                pass

        chg_eid = entities.get("charged_energy")
        dis_eid = entities.get("discharged_energy")
        soc_eid = entities.get("soc")

        result = _pack(base_rte_pct, "config")
        if chg_eid and dis_eid:
            chg_state = self.ha.get_state(chg_eid) or {}
            dis_state = self.ha.get_state(dis_eid) or {}
            chg_unit = str(chg_state.get("attributes", {}).get("unit_of_measurement", "kWh"))
            dis_unit = str(dis_state.get("attributes", {}).get("unit_of_measurement", "kWh"))

            chg_rows = self.ha.get_history(chg_eid, days=14)
            dis_rows = self.ha.get_history(dis_eid, days=14)
            charged_kwh = self._sum_energy_history_kwh(chg_rows, chg_unit)
            discharged_kwh = self._sum_energy_history_kwh(dis_rows, dis_unit)

            delta_stored_kwh = 0.0
            if soc_eid and chg_rows and dis_rows:
                soc_rows = self.ha.get_history(soc_eid, days=14)
                soc_vals = [v for v in (safe_float(r.get("state"), None) for r in soc_rows) if v is not None and 0.0 <= v <= 100.0]
                if len(soc_vals) >= 2:
                    delta_stored_kwh = ((soc_vals[-1] - soc_vals[0]) / 100.0) * (cap_wh / 1000.0)

            if charged_kwh >= 5.0 and discharged_kwh >= 4.0:
                eta0 = math.sqrt(base_rte_pct / 100.0)
                adj_out = discharged_kwh + max(0.0, delta_stored_kwh) * eta0
                adj_in = charged_kwh + max(0.0, -delta_stored_kwh) / eta0
                if adj_in > 0.0:
                    measured_pct = max(65.0, min(96.0, (adj_out / adj_in) * 100.0))
                    weight = min(1.0, charged_kwh / 25.0)
                    blended_pct = base_rte_pct * (1.0 - weight) + measured_pct * weight
                    src = "measured" if weight >= 1.0 else "blended"
                    result = _pack(blended_pct, src, measured_pct, charged_kwh, discharged_kwh)

        try:
            with cache_path.open("w", encoding="utf-8") as f:
                json.dump({"date": today, "config_rte_pct": round(base_rte_pct, 1), "result": result}, f)
        except OSError:
            pass
        return result

    def get_live_charge_w(self, entities: dict[str, str | None] | None = None) -> float:
        if entities is None:
            entities = self.resolve_entities()
        power_eid = entities.get("ac_power")
        if power_eid:
            w = self.ha.get_power_w(power_eid, -1.0)
            if w >= 0.0:
                return w
        last = self.load_last_state()
        if last.get("direction") == "charge":
            return float(last.get("power", 0))
        return 0.0

    def get_available_charge_solar_w(self, own_draw_w: float, saldering_active: bool) -> float:
        export_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_export"), 0.0))
        import_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_import"), 0.0))
        if saldering_active:
            return max(0.0, export_w + own_draw_w - import_w)
        return max(0.0, export_w + own_draw_w)

    @staticmethod
    def compute_horizon_end(
        plan: dict[str, Any] | None,
        tomorrow_plan: dict[str, Any] | None,
        now_: datetime.datetime,
    ) -> datetime.datetime | None:
        if not plan or not plan.get("valid"):
            return None
        today_midnight = datetime.datetime.combine(now_.date() + datetime.timedelta(days=1), datetime.time.min)
        if tomorrow_plan and tomorrow_plan.get("valid"):
            return today_midnight + datetime.timedelta(days=1)
        return today_midnight

    def gather_hour_slots(
        self,
        now_: datetime.datetime,
        horizon_end: datetime.datetime,
        plan: dict[str, Any],
        tomorrow_plan: dict[str, Any] | None,
        forecast: dict[datetime.datetime, float],
        baseload_profile: list[float],
    ) -> list[dict[str, Any]]:
        slots: list[dict[str, Any]] = []
        cursor = now_.replace(minute=0, second=0, microsecond=0)
        today_date = now_.date()
        tomorrow_date = today_date + datetime.timedelta(days=1)

        while cursor < horizon_end:
            slot_end = cursor + datetime.timedelta(hours=1)
            if cursor.date() == today_date:
                day_p = plan
            elif cursor.date() == tomorrow_date and tomorrow_plan and tomorrow_plan.get("valid"):
                day_p = tomorrow_plan
            else:
                break

            h = cursor.hour
            buy_p = float(day_p["buy_hourly"][h])
            sell_p = float(day_p["sell_hourly"][h])
            eff_start = max(now_, cursor)
            hours = max(0.05, (slot_end - eff_start).total_seconds() / 3600.0)
            f_wh = self.market.forecast_wh_between(forecast, eff_start, slot_end)
            base_wh = baseload_profile[h] * hours

            if buy_p < 0.0:
                bracket = "negative_buy"
            elif sell_p < 0.0:
                bracket = "negative_sell"
            elif buy_p <= day_p["day_avg_buy"] * 0.85:
                bracket = "cheap"
            elif buy_p >= day_p["day_avg_buy"] * 1.15:
                bracket = "peak"
            else:
                bracket = "average"

            slots.append(
                {
                    "key": cursor.isoformat(),
                    "start": cursor,
                    "hours": hours,
                    "buy_price": buy_p,
                    "sell_price": sell_p,
                    "forecast_wh": f_wh,
                    "baseload_wh": base_wh,
                    "bracket": bracket,
                }
            )
            cursor = slot_end
        return slots

    def _effective_min_margin(self, hours_ahead: float) -> float:
        m_now = float(self.cfg.battery.get("min_margin_now", 0.01))
        m_far = float(self.cfg.battery.get("min_margin_far", 0.045))
        frac = max(0.0, min(1.0, hours_ahead / MIN_MARGIN_HORIZON_H))
        return m_now + frac * (m_far - m_now)

    def _slot_transition_value(
        self,
        slot: dict[str, Any],
        delta_wh: float,
        saldering_active: bool,
        slot_margin: float,
        one_way_eff: float | None = None,
    ) -> float:
        if delta_wh == 0.0:
            return 0.0

        bcfg = self.cfg.battery
        if one_way_eff is None:
            rte_pct = max(50.0, min(100.0, float(bcfg.get("round_trip_eff_pct", 82.5))))
            one_way_eff = math.sqrt(rte_pct / 100.0)
        charge_eff = one_way_eff
        discharge_eff = one_way_eff
        cycle_cost = float(bcfg.get("cycle_cost_per_kwh", 0.015))
        prefer_solar = bool(bcfg.get("prefer_solar_self_consumption", True))
        zonnebonus_on_batt = bool(bcfg.get("zonnebonus_on_battery_export", True))
        tax_offset = float(self.cfg.prices.get("saldering_tax_offset_eur", 0.12286))

        buy_p = slot["buy_price"]
        sell_p = slot["sell_price"]
        tax_credit = tax_offset if saldering_active else 0.0
        half_cycle_wear = (abs(delta_wh) / 1000.0) * (cycle_cost * 0.5)

        if delta_wh > 0.0:
            wall_in_wh = delta_wh / charge_eff
            surplus_solar_wh = max(0.0, slot["forecast_wh"] - slot["baseload_wh"])
            solar_used_wh = min(wall_in_wh, surplus_solar_wh)
            grid_used_wh = max(0.0, wall_in_wh - solar_used_wh)

            solar_export_val_p = sell_p + tax_credit
            solar_ref_p = (solar_export_val_p * 0.75) if (prefer_solar and not saldering_active) else solar_export_val_p
            solar_opp_cost = (solar_used_wh / 1000.0) * max(0.0, solar_ref_p)
            grid_cost = (grid_used_wh / 1000.0) * buy_p
            margin_hurdle = (grid_used_wh / 1000.0) * slot_margin
            return -(solar_opp_cost + grid_cost + half_cycle_wear + margin_hurdle)

        ac_out_wh = abs(delta_wh) * discharge_eff
        net_house_load_wh = max(0.0, slot["baseload_wh"] - slot["forecast_wh"])
        self_use_wh = min(ac_out_wh, net_house_load_wh)
        export_wh = max(0.0, ac_out_wh - net_house_load_wh)
        hour = slot["start"].hour
        if zonnebonus_on_batt:
            # Provider integrates 06:00-22:00 Zonnebonus directly into sell_p on P1 export
            batt_feed_in_p = sell_p
        else:
            batt_feed_in_p = (sell_p / 1.5) if (6 <= hour < 22 and sell_p > 0.0) else sell_p
        batt_export_val_p = batt_feed_in_p + tax_credit

        avoided_import_val = (self_use_wh / 1000.0) * buy_p
        export_val = (export_wh / 1000.0) * batt_export_val_p
        return avoided_import_val + export_val - half_cycle_wear

    def solve_dp(
        self,
        slots: list[dict[str, Any]],
        start_soc_pct: float,
        saldering_active: bool,
        plan: dict[str, Any] | None,
        now_: datetime.datetime,
        capacity_wh: float | None = None,
        one_way_eff: float | None = None,
    ) -> tuple[dict[str, dict[str, int]], dict[str, int], list[dict[str, Any]]]:
        if not slots:
            return {}, {}, []

        bcfg = self.cfg.battery
        cap_wh = float(capacity_wh if capacity_wh is not None else bcfg.get("capacity_wh", 7000.0))
        bin_wh = float(bcfg.get("bin_wh", 50.0))
        min_soc_pct = float(bcfg.get("min_soc_pct", 5.0))
        max_soc_pct = float(bcfg.get("max_soc_pct", 95.0))
        max_charge_w = float(bcfg.get("max_charge_w", 3000.0))
        max_discharge_w = float(bcfg.get("max_discharge_w", 800.0))
        if one_way_eff is None:
            rte_pct = max(50.0, min(100.0, float(bcfg.get("round_trip_eff_pct", 82.5))))
            one_way_eff = math.sqrt(rte_pct / 100.0)
        charge_eff = one_way_eff
        discharge_eff = one_way_eff

        num_bins = max(1, int(round(cap_wh / bin_wh)))
        min_bin = max(0, min(num_bins, int(math.ceil((min_soc_pct / 100.0) * cap_wh / bin_wh))))
        max_bin = max(min_bin, min(num_bins, int(math.floor((max_soc_pct / 100.0) * cap_wh / bin_wh))))

        start_wh = (start_soc_pct / 100.0) * cap_wh
        start_bin = max(0, min(num_bins, int(round(start_wh / bin_wh))))

        neg_inf = -1e9
        n_slots = len(slots)
        dp = [neg_inf] * (num_bins + 1)
        dp[start_bin] = 0.0
        parent = [[-1] * (num_bins + 1) for _ in range(n_slots)]

        for idx, slot in enumerate(slots):
            hours = slot["hours"]
            max_chg_bins = int(math.floor((max_charge_w * hours * charge_eff) / bin_wh))
            max_dis_bins = int(math.floor((max_discharge_w * hours / discharge_eff) / bin_wh))
            hours_ahead = max(0.0, (slot["start"] - now_).total_seconds() / 3600.0)
            slot_margin = self._effective_min_margin(hours_ahead)

            step_val = {
                d: self._slot_transition_value(slot, d * bin_wh, saldering_active, slot_margin, one_way_eff=one_way_eff)
                for d in range(-max_dis_bins, max_chg_bins + 1)
            }

            dp_next = [neg_inf] * (num_bins + 1)
            for b in range(num_bins + 1):
                if dp[b] <= neg_inf / 2:
                    continue
                lo = max(min_bin if b >= min_bin else b, b - max_dis_bins)
                hi = min(max_bin, b + max_chg_bins)
                for nb in range(lo, hi + 1):
                    cand = dp[b] + step_val[nb - b]
                    if cand > dp_next[nb]:
                        dp_next[nb] = cand
                        parent[idx][nb] = b
            dp = dp_next

        best_final_bin = start_bin
        best_total = neg_inf
        terminal_price = max(0.0, (plan.get("min_buy", 0.15) if plan else 0.15) * charge_eff)
        for b in range(num_bins + 1):
            if dp[b] <= neg_inf / 2:
                continue
            term_val = ((b * bin_wh) / 1000.0) * terminal_price
            if dp[b] + term_val > best_total:
                best_total = dp[b] + term_val
                best_final_bin = b

        bin_path = [0] * (n_slots + 1)
        bin_path[n_slots] = best_final_bin
        for idx in range(n_slots - 1, -1, -1):
            prev_b = parent[idx][bin_path[idx + 1]]
            bin_path[idx] = prev_b if prev_b >= 0 else bin_path[idx + 1]

        charge_schedule: dict[str, dict[str, int]] = {}
        discharge_schedule: dict[str, int] = {}
        hourly_plan: list[dict[str, Any]] = []

        for idx, slot in enumerate(slots):
            b_from = bin_path[idx]
            b_to = bin_path[idx + 1]
            delta_wh = (b_to - b_from) * bin_wh
            hours = slot["hours"]
            solar_w = grid_w = dis_w = 0

            if delta_wh > 0.0:
                wall_in_wh = delta_wh / charge_eff
                surplus_solar_wh = max(0.0, slot["forecast_wh"] - slot["baseload_wh"])
                solar_used_wh = min(wall_in_wh, surplus_solar_wh)
                grid_used_wh = max(0.0, wall_in_wh - solar_used_wh)
                solar_w = round(solar_used_wh / hours)
                grid_w = round(grid_used_wh / hours)
                charge_schedule[slot["key"]] = {"solar": solar_w, "grid": grid_w}
            elif delta_wh < 0.0:
                ac_out_wh = abs(delta_wh) * discharge_eff
                dis_w = round(ac_out_wh / hours)
                discharge_schedule[slot["key"]] = dis_w

            hourly_plan.append(
                {
                    "key": slot["key"],
                    "soc_end_pct": round((b_to * bin_wh / cap_wh) * 100.0, 1),
                    "charge_solar_w": solar_w,
                    "charge_grid_w": grid_w,
                    "discharge_w": dis_w,
                }
            )
        return charge_schedule, discharge_schedule, hourly_plan

    def load_last_state(self) -> dict[str, Any]:
        path = self.cfg.data_file("solarbank_last_state.json")
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return {"direction": None, "power": 0, "updated_at": None}

    def save_last_state(self, direction: str | None, power: int) -> None:
        path = self.cfg.data_file("solarbank_last_state.json")
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump(
                    {
                        "direction": direction,
                        "power": power,
                        "updated_at": datetime.datetime.now().isoformat(),
                    },
                    f,
                )
        except OSError as exc:
            logger.warning("solarbank state write failed: %s", exc)

    def _resolve_third_party_option(self, actual_usage: dict[str, Any] | None) -> str | None:
        if not actual_usage:
            return None
        options = actual_usage.get("attributes", {}).get("options", [])
        if not isinstance(options, list):
            return None
        target = str(self.cfg.battery.get("third_party_usage_mode", "third_party"))
        if target in options:
            return target
        for opt in options:
            if target.lower() in str(opt).lower():
                return str(opt)
        return None

    @staticmethod
    def _resolve_idle_flow_option(actual_flow: dict[str, Any] | None) -> str | None:
        """Return an explicit idle/stop/standby option if the grid_flow select exposes one."""
        if not actual_flow:
            return None
        options = actual_flow.get("attributes", {}).get("options", [])
        if not isinstance(options, list):
            return None
        for keyword in ("idle", "standby", "pause", "stop", "none", "off"):
            for opt in options:
                if str(opt).strip().lower() == keyword:
                    return str(opt)
        return None

    def apply_control(
        self,
        direction: str | None,
        power: float,
        entities: dict[str, str | None] | None = None,
        *,
        enabled: bool = True,
    ) -> tuple[str | None, int]:
        if not enabled:
            return None, 0

        power_i = max(0, round(power))
        last = self.load_last_state()
        if entities is None:
            entities = self.resolve_entities()

        grid_flow_eid = entities.get("grid_flow")
        power_eid = entities.get("power_control")
        usage_eid = entities.get("usage_mode")

        actual_flow = self.ha.get_state(grid_flow_eid) if grid_flow_eid else None
        actual_dir = actual_flow.get("state") if actual_flow else None
        actual_power_state = self.ha.get_state(power_eid) if power_eid else None
        actual_power = safe_float(actual_power_state.get("state"), None) if actual_power_state else None
        actual_usage = self.ha.get_state(usage_eid) if usage_eid else None
        usage_state = actual_usage.get("state") if actual_usage else None
        target_usage_opt = self._resolve_third_party_option(actual_usage)
        target_flow_opt = direction if direction else self._resolve_idle_flow_option(actual_flow)

        min_hold = int(self.cfg.battery.get("min_hold_seconds", 240))
        age_sec = 9999.0
        stale = True
        if last.get("updated_at"):
            try:
                age_sec = (datetime.datetime.now() - datetime.datetime.fromisoformat(last["updated_at"])).total_seconds()
                stale = age_sec >= 900
            except (ValueError, TypeError):
                stale = True

        # Hold guard only smooths active-to-active power tweaks; never delay a pause/stop (direction is None)
        if direction == last.get("direction") and direction is not None and age_sec < min_hold:
            return last.get("direction"), int(last.get("power", 0))

        # Check live hardware state for BOTH active (charge/discharge) and paused (idle/0 W) states
        hw_dir_mismatch = bool(target_flow_opt and actual_dir and actual_dir != target_flow_opt)
        if power_i == 0:
            hw_power_mismatch = bool(actual_power is not None and actual_power >= 50.0)
        else:
            hw_power_mismatch = bool(actual_power is not None and abs(actual_power - power_i) >= 100.0)
        # Keep 3rd-party control active even when paused at 0 W so Anker self_consumption cannot discharge early
        usage_mismatch = bool(usage_eid and target_usage_opt and usage_state != target_usage_opt)

        if (
            direction != last.get("direction")
            or abs(power_i - int(last.get("power", 0))) >= 100
            or hw_dir_mismatch
            or hw_power_mismatch
            or usage_mismatch
            or stale
        ):
            dry = self.cfg.dry_run
            if usage_eid and target_usage_opt and usage_state != target_usage_opt:
                self.ha.call_service(
                    "select",
                    "select_option",
                    {"entity_id": usage_eid, "option": target_usage_opt},
                    dry_run=dry,
                    reason="solarbank_usage_mode",
                )
            if target_flow_opt and grid_flow_eid and (actual_dir != target_flow_opt or direction != last.get("direction")):
                self.ha.call_service(
                    "select",
                    "select_option",
                    {"entity_id": grid_flow_eid, "option": target_flow_opt},
                    dry_run=dry,
                    reason="solarbank_direction" if direction else "solarbank_pause_flow",
                )
            if power_eid:
                self.ha.call_service(
                    "number",
                    "set_value",
                    {"entity_id": power_eid, "value": power_i},
                    dry_run=dry,
                    reason="solarbank_power" if power_i > 0 else "solarbank_pause_0w",
                )
            if not dry:
                self.save_last_state(direction, power_i)
            return direction, power_i
        return last.get("direction"), int(last.get("power", 0))

    @staticmethod
    def format_schedule_markdown(
        slots: list[dict[str, Any]],
        charge_schedule: dict[str, dict[str, int]],
        discharge_schedule: dict[str, int],
        hourly_plan: list[dict[str, Any]],
        now_: datetime.datetime,
        car_schedule: dict[str, dict[str, int]] | None = None,
    ) -> str:
        if not slots:
            return "No schedule data available."
        soc_by_key = {row["key"]: row.get("soc_end_pct") for row in hourly_plan}
        include_car = car_schedule is not None
        if include_car:
            lines = [
                "| Time | Buy | Sell | Solar | Batt | Car | SoC |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        else:
            lines = [
                "| Time | Buy | Sell | Solar | Batt | SoC |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |",
            ]

        for slot in slots:
            k = slot["key"]
            dt = slot["start"]
            day_prefix = "Tom." if dt.date() > now_.date() else "Today"
            time_label = f"{day_prefix} {dt.strftime('%H:%M')}"
            buy_str = f"€{slot['buy_price']:.3f}"
            sell_str = f"€{slot['sell_price']:.3f}"
            solar_w = round(slot["forecast_wh"] / max(0.05, slot["hours"]))
            if k in charge_schedule:
                c = charge_schedule[k]
                batt_str = f"+{int(c.get('solar', 0) + c.get('grid', 0))} W"
            elif k in discharge_schedule:
                batt_str = f"-{int(discharge_schedule[k])} W"
            else:
                batt_str = "0 W"
            soc_val = soc_by_key.get(k)
            soc_str = f"{soc_val:.0f}%" if soc_val is not None else "-"
            if include_car:
                car_entry = (car_schedule or {}).get(k, {})
                car_w = int(car_entry.get("solar", 0) + car_entry.get("grid", 0))
                lines.append(f"| {time_label} | {buy_str} | {sell_str} | {solar_w} W | {batt_str} | {car_w} W | {soc_str} |")
            else:
                lines.append(f"| {time_label} | {buy_str} | {sell_str} | {solar_w} W | {batt_str} | {soc_str} |")
        return "\n".join(lines)

    def decide(
        self,
        now_: datetime.datetime,
        forecast: dict[datetime.datetime, float],
        cache: dict[str, Any],
        baseload_profile: list[float],
    ) -> tuple[dict[str, Any], str | None, int]:
        entities = self.resolve_entities()
        soc = self.get_battery_soc(entities)
        cap_wh, cap_source = self.get_battery_capacity_wh(entities)
        rte_info = self.estimate_round_trip_efficiency(entities, cap_wh)
        saldering_active = self.is_saldering_active()
        price_info = self.market.current_prices_and_bracket(now_)
        bracket = price_info["bracket"]

        if not self.is_enabled():
            return (
                {
                    "enabled": False,
                    "status": "disabled",
                    "mode": "disabled",
                    "soc": round(soc, 1),
                    "direction": None,
                    "power": 0,
                    "solar_used_w": 0.0,
                    "saldering_active": saldering_active,
                    "bracket": bracket,
                    "avg_charge_price": 0.0,
                    "profitable_day": False,
                    "next_low_hour": "Disabled",
                    "horizon_end": "Disabled",
                    "schedule_table": "Scheduler is turned off.",
                    "price_source": price_info["source"],
                    "tomorrow_is_cloned": True,
                    "entities": entities,
                    "charge_schedule": {},
                    "discharge_schedule": {},
                    "hourly_plan": [],
                },
                None,
                0,
            )

        plan = cache.get("today")
        tomorrow_plan = cache.get("tomorrow")
        if not plan or not plan.get("valid"):
            return (
                {
                    "enabled": True,
                    "status": "no_price_data",
                    "mode": "idle",
                    "soc": round(soc, 1),
                    "direction": None,
                    "power": 0,
                    "solar_used_w": 0.0,
                    "saldering_active": saldering_active,
                    "bracket": bracket,
                    "avg_charge_price": 0.0,
                    "profitable_day": False,
                    "next_low_hour": "None",
                    "horizon_end": "None",
                    "schedule_table": "No price data available.",
                    "price_source": price_info["source"],
                    "tomorrow_is_cloned": True,
                    "entities": entities,
                    "charge_schedule": {},
                    "discharge_schedule": {},
                    "hourly_plan": [],
                },
                None,
                0,
            )

        horizon_end = self.compute_horizon_end(plan, tomorrow_plan, now_)
        assert horizon_end is not None
        slots = self.gather_hour_slots(now_, horizon_end, plan, tomorrow_plan, forecast, baseload_profile)
        charge_schedule, discharge_schedule, hourly_plan = self.solve_dp(
            slots, soc, saldering_active, plan, now_, capacity_wh=cap_wh, one_way_eff=rte_info["one_way_eff"]
        )

        bcfg = self.cfg.battery
        max_soc = float(bcfg.get("max_soc_pct", 95.0))
        min_soc = float(bcfg.get("min_soc_pct", 5.0))
        max_chg_w = float(bcfg.get("max_charge_w", 3000.0))
        max_dis_w = float(bcfg.get("max_discharge_w", 800.0))
        live_min_w = float(bcfg.get("live_solar_min_charge_w", 150.0))
        prefer_solar = bool(bcfg.get("prefer_solar_self_consumption", True))

        slot_key = now_.replace(minute=0, second=0, microsecond=0).isoformat()
        direction: str | None = None
        power = 0
        mode = "idle"
        solar_used_w = 0.0

        if bracket == "negative_buy" and soc < max_soc:
            direction = "charge"
            power = round(max_chg_w)
            mode = "charging_negbuy"
        elif slot_key in charge_schedule:
            entry = charge_schedule[slot_key]
            solar_w = entry.get("solar", 0)
            grid_w = entry.get("grid", 0)
            total_w = solar_w + grid_w
            if total_w > 0 and soc < max_soc:
                direction = "charge"
                power = min(round(max_chg_w), total_w)
                solar_used_w = float(min(power, solar_w))
                mode = "charging" if grid_w > 0 else "charging_solar"
        elif slot_key in discharge_schedule:
            dis_w = discharge_schedule[slot_key]
            if dis_w > 0 and soc > min_soc:
                direction = "discharge"
                power = min(round(max_dis_w), dis_w)
                mode = "discharging"

        if direction is None and soc < max_soc and bracket != "negative_buy":
            last = self.load_last_state()
            own_charge_w = float(last.get("power", 0)) if last.get("direction") == "charge" else 0.0
            live_surplus_w = self.get_available_charge_solar_w(own_charge_w, saldering_active)
            if live_surplus_w >= live_min_w and (prefer_solar or not saldering_active):
                direction = "charge"
                power = min(round(max_chg_w), round(live_surplus_w))
                solar_used_w = float(power)
                mode = "charging_solar_live"

        slot_lookup = {s["key"]: s for s in slots}
        total_grid_wh = 0.0
        total_grid_cost = 0.0
        for k, entry in charge_schedule.items():
            g_w = float(entry.get("grid", 0))
            if g_w > 0 and k in slot_lookup:
                hrs = slot_lookup[k]["hours"]
                total_grid_wh += g_w * hrs
                total_grid_cost += (g_w * hrs / 1000.0) * slot_lookup[k]["buy_price"]
        avg_charge_price = round(total_grid_cost / (total_grid_wh / 1000.0), 3) if total_grid_wh > 0 else 0.0

        next_low_hour = "None"
        if charge_schedule:
            first_dt = datetime.datetime.fromisoformat(min(charge_schedule.keys()))
            day_tag = "Tom. " if first_dt.date() > now_.date() else ""
            next_low_hour = f"{day_tag}{first_dt.strftime('%H:%M')}"

        has_real_tomorrow = bool(tomorrow_plan and tomorrow_plan.get("valid") and not tomorrow_plan.get("is_cloned", True))
        visible_slots = [s for s in slots if has_real_tomorrow or s["start"].date() == now_.date()]
        if visible_slots:
            last_dt = visible_slots[-1]["start"]
            end_tag = "Tom. " if last_dt.date() > now_.date() else "Today "
            horizon_end_str = f"{end_tag}{last_dt.strftime('%H:%M')}"
        else:
            horizon_end_str = "None"

        schedule_md = self.format_schedule_markdown(
            visible_slots, charge_schedule, discharge_schedule, hourly_plan, now_
        )

        result = {
            "enabled": True,
            "status": mode,
            "mode": mode,
            "soc": round(soc, 1),
            "capacity_wh": cap_wh,
            "capacity_source": cap_source,
            "max_charge_w": max_chg_w,
            "max_discharge_w": max_dis_w,
            "round_trip_eff_pct": rte_info["round_trip_eff_pct"],
            "measured_rte_pct": rte_info["measured_rte_pct"],
            "rte_source": rte_info["rte_source"],
            "one_way_eff_pct": rte_info["one_way_eff_pct"],
            "charged_14d_kwh": rte_info["charged_14d_kwh"],
            "discharged_14d_kwh": rte_info["discharged_14d_kwh"],
            "zonnebonus_on_battery_export": bool(bcfg.get("zonnebonus_on_battery_export", True)),
            "direction": direction,
            "power": power,
            "solar_used_w": round(solar_used_w, 1),
            "saldering_active": saldering_active,
            "bracket": bracket,
            "avg_charge_price": avg_charge_price,
            "profitable_day": bool(charge_schedule or discharge_schedule),
            "next_low_hour": next_low_hour,
            "horizon_end": horizon_end_str,
            "schedule_table": schedule_md,
            "price_source": price_info["source"],
            "tomorrow_is_cloned": bool((tomorrow_plan or {}).get("is_cloned", True)),
            "entities": entities,
            "charge_schedule": charge_schedule,
            "discharge_schedule": discharge_schedule,
            "hourly_plan": hourly_plan,
        }
        return result, direction, power
