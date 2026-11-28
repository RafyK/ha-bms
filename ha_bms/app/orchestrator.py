"""Master Home Energy Management System (HEMS) Orchestrator.

Coordinates Solarbank, Easee EV charger, and Growatt inverter in a single
thread-safe deterministic pass, computes dashboard metrics and hourly schedule
tables, and optionally publishes live summary sensors back to Home Assistant.
"""
from __future__ import annotations

import datetime
import logging
import threading
from typing import Any

from .config import AppConfig
from .departures import DepartureStore
from .easee import EaseeController
from .growatt import GrowattController
from .ha_client import HAClient
from .price_store import MarketDataService
from .solarbank import SolarbankController

logger = logging.getLogger("hems.orchestrator")


class HEMSOrchestrator:
    def __init__(self, config: AppConfig) -> None:
        self.cfg = config
        self.ha = HAClient()
        self.market = MarketDataService(config, self.ha)
        self.departures = DepartureStore(config, self.ha)
        self.solarbank = SolarbankController(config, self.ha, self.market)
        self.easee = EaseeController(config, self.ha, self.market, self.departures, self.solarbank)
        self.growatt = GrowattController(config, self.ha)
        self._lock = threading.Lock()
        self._initial_import_done = False
        self.last_output: dict[str, Any] | None = None

    def _compute_total_solar_surplus_w(self, saldering_active: bool, batt_entities: dict[str, str | None]) -> float:
        export_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_export"), 0.0))
        import_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_import"), 0.0))

        last_bank = self.solarbank.load_last_state()
        batt_solar_draw_w = self.solarbank.get_live_charge_w(batt_entities) if last_bank.get("direction") == "charge" else 0.0

        last_easee = self.easee.load_last_state()
        ev_solar_draw_w = (
            self.easee.get_live_ev_w()
            if last_easee.get("command") == "start"
            and last_easee.get("mode") in ("solar_excess", "solar_excess_cooldown_hold", "negsell_solar_absorb")
            else 0.0
        )

        own_loads = batt_solar_draw_w + ev_solar_draw_w
        if saldering_active:
            return max(0.0, export_w + own_loads - import_w)
        return max(0.0, export_w + own_loads)

    def _expand_away_windows(
        self,
        now_: datetime.datetime,
        horizon_end: datetime.datetime,
    ) -> list[dict[str, Any]]:
        """Expand active one-off and recurring departures into all away windows up to horizon_end."""
        windows: list[dict[str, Any]] = []
        for item in self.departures.list_all():
            if not item.get("active"):
                continue
            try:
                dep_dt = datetime.datetime.fromisoformat(item["departure_time"])
            except (ValueError, TypeError):
                continue
            dur_h = float(item.get("duration_hours", 0.0))
            if dur_h <= 0:
                continue
            rec = item.get("recurrence", "None")
            step_days = 1 if rec == "Daily" else (7 if rec == "Weekly" else 0)
            cur = dep_dt
            while cur < horizon_end:
                ret = cur + datetime.timedelta(hours=dur_h)
                if ret > now_:
                    windows.append(
                        {
                            "label": item.get("label") or "Away",
                            "dep_dt": cur,
                            "ret_dt": ret,
                        }
                    )
                if step_days <= 0:
                    break
                cur += datetime.timedelta(days=step_days)
        return windows

    def _build_schedule_rows(
        self,
        now_: datetime.datetime,
        cache: dict[str, Any],
        forecast: dict[datetime.datetime, float],
        bank_result: dict[str, Any],
        easee_result: dict[str, Any],
        max_days: int | None = None,
        trend_buy: dict[datetime.datetime, float] | None = None,
        trend_sell: dict[datetime.datetime, float] | None = None,
    ) -> list[dict[str, Any]]:
        plan = cache.get("today")
        tomorrow_plan = cache.get("tomorrow") or {}
        if not plan or not plan.get("valid"):
            return []

        tomorrow_is_cloned = bool(tomorrow_plan.get("is_cloned", False))
        effective_tomorrow = None if tomorrow_is_cloned else tomorrow_plan
        da_horizon_end = self.solarbank.compute_horizon_end(plan, effective_tomorrow, now_)
        if da_horizon_end is None:
            return []

        cursor_start = now_.replace(minute=0, second=0, microsecond=0)
        if max_days is None:
            horizon_end = da_horizon_end
        else:
            horizon_end = max(da_horizon_end, cursor_start + datetime.timedelta(days=max_days))

        away_windows = self._expand_away_windows(now_, horizon_end)

        today_date = now_.date()
        tomorrow_date = today_date + datetime.timedelta(days=1)
        batt_charge = bank_result.get("charge_schedule", {})
        batt_discharge = bank_result.get("discharge_schedule", {})
        batt_hourly = {row["key"]: row for row in bank_result.get("hourly_plan", [])}
        car_sched = easee_result.get("car_schedule", {})
        car_trend_sched = easee_result.get("car_trend_schedule", {})
        t_buy = trend_buy or {}
        t_sell = trend_sell or {}

        # Daily average buy price for classifying trend brackets
        trend_day_buckets: dict[datetime.date, list[float]] = {}
        for dt_k, p_val in t_buy.items():
            trend_day_buckets.setdefault(dt_k.date(), []).append(p_val)
        trend_day_avg = {
            d: (sum(vals) / len(vals)) for d, vals in trend_day_buckets.items() if vals
        }

        rows: list[dict[str, Any]] = []
        cursor = cursor_start
        while cursor < horizon_end:
            slot_end = cursor + datetime.timedelta(hours=1)
            h = cursor.hour
            slot_key = cursor.isoformat()
            is_confirmed_da = False

            if cursor.date() == today_date:
                day_p = plan
                day_prefix = "Today"
                is_confirmed_da = True
                buy_p = round(float(day_p["buy_hourly"][h]), 4)
                sell_p = round(float(day_p["sell_hourly"][h]), 4)
                day_avg = float(day_p["day_avg_buy"])
            elif cursor.date() == tomorrow_date and effective_tomorrow and effective_tomorrow.get("valid"):
                day_p = effective_tomorrow
                day_prefix = "Tom."
                is_confirmed_da = True
                buy_p = round(float(day_p["buy_hourly"][h]), 4)
                sell_p = round(float(day_p["sell_hourly"][h]), 4)
                day_avg = float(day_p["day_avg_buy"])
            elif max_days is not None and cursor in t_buy:
                day_prefix = cursor.strftime("%a %d")
                buy_p = round(float(t_buy[cursor]), 4)
                sell_p = round(float(t_sell.get(cursor, max(0.0, buy_p - 0.14))), 4)
                day_avg = trend_day_avg.get(cursor.date(), buy_p)
            else:
                if max_days is None:
                    break
                cursor = slot_end
                continue

            solar_w = round(self.market.forecast_watts_at(forecast, cursor))

            if buy_p < 0.0:
                bracket = "negative_buy"
            elif sell_p < 0.0:
                bracket = "negative_sell"
            elif buy_p <= day_avg * 0.85:
                bracket = "cheap"
            elif buy_p >= day_avg * 1.15:
                bracket = "peak"
            else:
                bracket = "average"

            if is_confirmed_da and slot_key in batt_charge:
                b_entry = batt_charge[slot_key]
                b_sol = int(b_entry.get("solar", 0))
                b_grd = int(b_entry.get("grid", 0))
                batt_w = b_sol + b_grd
                batt_source = "solar" if b_grd == 0 else ("grid+solar" if b_sol > 0 else "grid")
            elif is_confirmed_da and slot_key in batt_discharge:
                b_sol = 0
                b_grd = 0
                batt_w = -int(batt_discharge[slot_key])
                batt_source = "discharge"
            else:
                b_sol = b_grd = batt_w = 0
                batt_source = "idle"

            car_is_trend = False
            if slot_key in car_sched:
                c_entry = car_sched[slot_key]
            elif not is_confirmed_da and slot_key in car_trend_sched:
                c_entry = car_trend_sched[slot_key]
                car_is_trend = True
            else:
                c_entry = {}
            c_sol = int(c_entry.get("solar", 0))
            c_grd = int(c_entry.get("grid", 0))
            car_w = c_sol + c_grd
            batt_soc_end = batt_hourly.get(slot_key, {}).get("soc_end_pct") if is_confirmed_da else None

            away_match = next(
                (d for d in away_windows if cursor < d["ret_dt"] and slot_end > d["dep_dt"]),
                None,
            )

            rows.append(
                {
                    "time": f"{day_prefix} {h:02d}:00",
                    "hour_label": f"{h:02d}:00",
                    "day": day_prefix,
                    "date": cursor.date().isoformat(),
                    "key": slot_key,
                    "is_confirmed_da": is_confirmed_da,
                    "bracket": bracket,
                    "buy_price": buy_p,
                    "sell_price": sell_p,
                    "solar_w": solar_w,
                    "batt_w": batt_w,
                    "batt_solar_w": b_sol,
                    "batt_grid_w": b_grd,
                    "batt_mode": batt_source,
                    "batt_soc_pct": batt_soc_end,
                    "car_w": car_w,
                    "car_solar_w": c_sol,
                    "car_grid_w": c_grd,
                    "car_is_trend_plan": car_is_trend,
                    "car_away": away_match is not None,
                    "car_away_label": (away_match.get("label") or "Away") if away_match else "",
                }
            )
            cursor = slot_end
        return rows

    def _collect_entity_diagnostics(
        self,
        batt_entities: dict[str, str | None],
        growatt_result: dict[str, Any],
    ) -> list[dict[str, Any]]:
        buy_eid, sell_eid = self.market.resolve_price_entities()
        s = self.cfg.sensors
        entries = [
            ("Grid", "Grid Import", s.get("grid_import")),
            ("Grid", "Grid Export", s.get("grid_export")),
            ("Grid", "Saldering Entity", s.get("saldering_entity")),
            ("Prices", "Buy Price (Resolved)", buy_eid),
            ("Prices", "Sell Price (Resolved)", sell_eid),
            ("Prices", "EUPP Trend", self.cfg.prices.get("eupp_trend_entity")),
            ("Forecast", "Solar Today", (self.cfg.forecasts.get("solar_entities") or [None])[0]),
            ("Inverter", "Inverter Power", growatt_result.get("power_entity_id")),
            ("Inverter", "Inverter Rate Limit", growatt_result.get("entity_id")),
            ("Battery", "Battery SoC", batt_entities.get("soc")),
            ("Battery", "Battery Capacity", batt_entities.get("capacity")),
            ("Battery", "Battery AC Power", batt_entities.get("ac_power")),
            ("Battery", "Battery Charged Energy (RTE)", batt_entities.get("charged_energy")),
            ("Battery", "Battery Discharged Energy (RTE)", batt_entities.get("discharged_energy")),
            ("Battery", "Battery Grid Flow", batt_entities.get("grid_flow")),
            ("Battery", "Battery Power Control", batt_entities.get("power_control")),
            ("Battery", "Battery Usage Mode", batt_entities.get("usage_mode")),
            ("EV", "EV Power", s.get("ev_power")),
            ("EV", "EV Status", s.get("ev_status")),
            ("EV", "EV Plugged In", s.get("ev_plugged_in")),
            ("EV", "EV Usable SoC", s.get("ev_usable_soc")),
            ("EV", "EV Charge Limit", s.get("ev_charge_limit")),
            ("EV", "EV Rated Range", s.get("ev_rated_range")),
        ]
        diagnostics = []
        for group, label, eid in entries:
            st = self.ha.get_state(eid) if eid else None
            val = st.get("state") if st else None
            unit = (st.get("attributes") or {}).get("unit_of_measurement", "") if st else ""
            ok = bool(st is not None and str(val).lower() not in ("", "unknown", "unavailable", "none"))
            diagnostics.append(
                {
                    "group": group,
                    "label": label,
                    "entity_id": eid or "(not found)",
                    "state": val if val is not None else "missing",
                    "unit": unit,
                    "ok": ok,
                }
            )
        return diagnostics

    def _publish_ha_sensors(self, output: dict[str, Any]) -> None:
        if not self.cfg.general.get("publish_ha_sensors", True):
            return
        sb = output["solarbank"]
        ev = output["easee"]
        gr = output["growatt"]
        live = output["live"]
        mkt = output["market"]

        self.ha.publish_sensor(
            "sensor.hems_orchestrator",
            round(live["total_solar_surplus_w"], 1),
            {
                "friendly_name": "HEMS Energy Orchestrator",
                "unit_of_measurement": "W",
                "device_class": "power",
                "icon": "mdi:solar-power-variant",
                "timestamp": output["timestamp"],
                "dry_run": output["dry_run"],
                "bracket": mkt["bracket"],
                "saldering_active": output["saldering_active"],
                "buy_price": mkt["buy_price"],
                "sell_price": mkt["sell_price"],
                "leftover_solar_w": live["leftover_solar_w"],
                "growatt_rate_pct": gr["target_rate_pct"],
                "solarbank_mode": sb["mode"],
                "easee_mode": ev["mode"],
                "schedule_table": output["schedule_table"],
            },
        )
        self.ha.publish_sensor(
            "sensor.hems_solarbank",
            sb["status"],
            {
                "friendly_name": "HEMS Solarbank Scheduler",
                "icon": "mdi:battery-clock",
                "power": sb.get("applied_power", sb.get("power", 0)),
                "direction": sb.get("applied_direction", sb.get("direction")),
                "soc": sb.get("soc"),
                "capacity_wh": sb.get("capacity_wh"),
                "capacity_source": sb.get("capacity_source"),
                "round_trip_eff_pct": sb.get("round_trip_eff_pct"),
                "rte_source": sb.get("rte_source"),
                "bracket": sb.get("bracket"),
                "profitable_day": sb.get("profitable_day"),
                "avg_charge_price": sb.get("avg_charge_price"),
                "next_low_hour": sb.get("next_low_hour"),
                "horizon_end": sb.get("horizon_end"),
                "price_source": sb.get("price_source"),
                "schedule_table": output["schedule_table"],
            },
        )
        self.ha.publish_sensor(
            "sensor.hems_easee",
            ev["status"],
            {
                "friendly_name": "HEMS Easee Smart Charging",
                "icon": "mdi:ev-station",
                "soc": ev.get("soc"),
                "raw_soc": ev.get("raw_soc"),
                "plugged_in": ev.get("plugged_in"),
                "price": ev.get("price"),
                "effective_price_threshold": ev.get("effective_price_threshold"),
                "price_p20_threshold": ev.get("price_p20_threshold"),
                "solar_w": ev.get("solar_w"),
                "smoothed_solar_w": ev.get("smoothed_solar_w"),
                "limits": ev.get("limits"),
                "command": ev.get("command"),
                "is_urgent": ev.get("is_urgent"),
                "phase_mode": ev.get("phase_mode"),
                "single_phase": ev.get("single_phase"),
                "rated_range_km": ev.get("rated_range_km"),
                "next_distance_km": ev.get("next_distance_km"),
                "hours_to_departure": ev.get("hours_to_departure"),
                "charge_limit_soc": ev.get("charge_limit_soc"),
                "car_next_charge_hour": ev.get("car_next_charge_hour"),
                "car_planned_kwh": ev.get("car_planned_kwh"),
                "car_est_cost_eur": ev.get("car_est_cost_eur"),
                "trend_points": ev.get("trend_points"),
                "active_departures": len([d for d in output["departures"] if d.get("active")]),
            },
        )
        self.ha.publish_sensor(
            "sensor.hems_growatt",
            gr["target_rate_pct"],
            {
                "friendly_name": "HEMS Growatt Curtailment",
                "unit_of_measurement": "%",
                "icon": "mdi:solar-power",
                "curtailing": gr["curtailing"],
                "inverter_w": gr["inverter_w"],
                "local_load_w": gr["local_load_w"],
            },
        )

    def run_once(self) -> dict[str, Any]:
        with self._lock:
            self.ha.clear_cache()
            self.ha.get_all_states()

            if not self._initial_import_done:
                if self.cfg.ev_charger.get("sync_ha_departure_helpers", True):
                    self.departures.import_from_ha_helpers(only_if_empty=True)
                self._initial_import_done = True

            now_ = datetime.datetime.now()
            saldering_active = self.solarbank.is_saldering_active()
            price_info = self.market.current_prices_and_bracket(now_)
            bracket = price_info["bracket"]
            forecast = self.market.get_forecast_series()
            forecast_summary = self.market.forecast_daily_summary(forecast, now_)
            cache = self.market.load_or_build_cache(now_)
            baseload_profile = self.market.load_or_build_baseload_profile()

            batt_entities = self.solarbank.resolve_entities()
            inv_w = self.growatt.get_live_inverter_w()
            grid_import_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_import"), 0.0))
            grid_export_w = max(0.0, self.ha.get_power_w(self.cfg.sensors.get("grid_export"), 0.0))
            local_load_w = max(0.0, inv_w + grid_import_w - grid_export_w)
            ev_live_w = self.easee.get_live_ev_w()
            batt_live_w = self.solarbank.get_live_charge_w(batt_entities)
            total_solar_surplus_w = self._compute_total_solar_surplus_w(saldering_active, batt_entities)

            # 1. Home battery first priority on solar surplus
            bank_result, direction, power = self.solarbank.decide(now_, forecast, cache, baseload_profile)
            applied_dir, applied_power = self.solarbank.apply_control(
                direction, power, batt_entities, enabled=bool(bank_result.get("enabled", True))
            )
            bank_result["applied_direction"] = applied_dir
            bank_result["applied_power"] = applied_power

            # 2. EV charger receives only leftover solar surplus
            batt_solar_w = float(bank_result.get("solar_used_w", 0.0))
            leftover_solar_w = max(0.0, total_solar_surplus_w - batt_solar_w)
            is_discharging = applied_dir == "discharge" and applied_power > 0

            easee_result, cmd, limits, is_charging = self.easee.decide(
                now_=now_,
                solar_override=leftover_solar_w,
                discharging_now=is_discharging,
                battery_schedule=bank_result.get("charge_schedule", {}),
                forecast=forecast,
                cache=cache,
                baseload_profile=baseload_profile,
            )
            self.easee.apply_limits_and_command(*limits, cmd, is_charging, mode=easee_result["mode"])

            # 3. Growatt active power rate curtailment
            voltage = int(self.cfg.ev_charger.get("voltage", 230))
            ev_active_w = (sum(limits) * voltage) if cmd == "start" else ev_live_w
            batt_charge_w = float(applied_power) if applied_dir == "charge" else 0.0
            growatt_result = self.growatt.apply_curtailment(
                bracket, inv_w, grid_import_w, grid_export_w, ev_active_w, batt_charge_w
            )
            growatt_result["total_solar_surplus_w"] = round(total_solar_surplus_w, 1)
            growatt_result["leftover_solar_w"] = round(leftover_solar_w, 1)

            # 4. Unified schedule rows (current confirmed DA + 14-day extended) & markdown table
            real_buy_map = self.market.get_real_buy_price_map(now_)
            trend_buy, trend_sell = self.market.get_eupp_trend_buy_sell(real_buy_map)
            schedule_rows = self._build_schedule_rows(
                now_, cache, forecast, bank_result, easee_result, max_days=None
            )
            extended_schedule_rows = self._build_schedule_rows(
                now_,
                cache,
                forecast,
                bank_result,
                easee_result,
                max_days=14,
                trend_buy=trend_buy,
                trend_sell=trend_sell,
            )

            plan = cache.get("today")
            tomorrow_plan = cache.get("tomorrow") or {}
            tomorrow_is_cloned = bool(tomorrow_plan.get("is_cloned", True))
            effective_tomorrow = None if tomorrow_is_cloned else tomorrow_plan
            horizon_end = self.solarbank.compute_horizon_end(plan, effective_tomorrow, now_)
            combined_md = bank_result.get("schedule_table", "")
            if horizon_end is not None and plan:
                visible_slots = self.solarbank.gather_hour_slots(
                    now_, horizon_end, plan, effective_tomorrow, forecast, baseload_profile
                )
                combined_md = self.solarbank.format_schedule_markdown(
                    visible_slots,
                    bank_result.get("charge_schedule", {}),
                    bank_result.get("discharge_schedule", {}),
                    bank_result.get("hourly_plan", []),
                    now_,
                    car_schedule=easee_result.get("car_schedule", {}),
                )
                bank_result["schedule_table"] = combined_md

            output = {
                "status": "ok" if not self.ha.last_error else "ha_error",
                "ha_error": self.ha.last_error,
                "connection_mode": self.ha.connection_mode,
                "dry_run": self.cfg.dry_run,
                "timestamp": now_.isoformat(timespec="seconds"),
                "saldering_active": saldering_active,
                "live": {
                    "inverter_w": round(inv_w, 1),
                    "grid_import_w": round(grid_import_w, 1),
                    "grid_export_w": round(grid_export_w, 1),
                    "local_load_w": round(local_load_w, 1),
                    "ev_w": round(ev_live_w, 1),
                    "battery_charge_w": round(batt_live_w, 1),
                    "total_solar_surplus_w": round(total_solar_surplus_w, 1),
                    "leftover_solar_w": round(leftover_solar_w, 1),
                },
                "market": {
                    "buy_price": price_info["buy_price"],
                    "sell_price": price_info["sell_price"],
                    "day_avg_buy": price_info.get("day_avg_buy"),
                    "bracket": bracket,
                    "price_source": price_info["source"],
                    "tomorrow_is_cloned": tomorrow_is_cloned,
                    "p10_threshold": easee_result.get("effective_price_threshold"),
                    "p20_threshold": easee_result.get("price_p20_threshold"),
                    "avg_29d": easee_result.get("price_avg_29d"),
                    "winter_low_solar": easee_result.get("winter_low_solar"),
                    "forecast": forecast_summary,
                },
                "solarbank": bank_result,
                "easee": easee_result,
                "growatt": growatt_result,
                "departures": self.departures.list_all(),
                "departure_impacts": easee_result.get("departure_impacts", []),
                "schedule_rows": schedule_rows,
                "extended_schedule_rows": extended_schedule_rows,
                "schedule_table": combined_md,
                "resolved_entities": self._collect_entity_diagnostics(batt_entities, growatt_result),
                "recent_actions": list(self.ha.recorded_actions),
                "overrides": dict(self.cfg.overrides),
                "interval_seconds": int(self.cfg.general.get("run_interval_seconds", 300)),
            }

            self._publish_ha_sensors(output)
            self.last_output = output
            return output
