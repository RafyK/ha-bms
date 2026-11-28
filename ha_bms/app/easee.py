"""Easee EV charger scheduler, departure planner, and controller.

Schedules EV charging across negative-buy hours, idle baseline targets,
29-day multi-week price troughs (P10/P20), and registered car departures
(including 15-day EUPP forward price deferral and away-window lockouts).
"""
from __future__ import annotations

import datetime
import json
import logging
from typing import Any

from .config import AppConfig
from .departures import DepartureStore
from .ha_client import HAClient, safe_float
from .price_store import MarketDataService
from .solarbank import SolarbankController

logger = logging.getLogger("hems.easee")


class EaseeController:
    def __init__(
        self,
        config: AppConfig,
        ha: HAClient,
        market: MarketDataService,
        departures: DepartureStore,
        solarbank: SolarbankController,
    ) -> None:
        self.cfg = config
        self.ha = ha
        self.market = market
        self.departures = departures
        self.solarbank = solarbank

    def is_enabled(self) -> bool:
        if "ev_enabled" in self.cfg.overrides:
            return bool(self.cfg.overrides["ev_enabled"])
        if not self.cfg.ev_charger.get("enabled", True):
            return False
        eid = (self.cfg.ev_charger.get("smart_charging_enabled_entity") or "").strip()
        if eid:
            st = self.ha.get_state(eid)
            if st and str(st.get("state", "")).lower() == "off":
                return False
        return True

    def get_car_soc(self) -> tuple[float, float]:
        """Return (usable_soc, raw_soc)."""
        usable_eid = self.cfg.sensors.get("ev_usable_soc")
        raw_eid = self.cfg.sensors.get("ev_battery_soc")
        usable: float | None = None
        raw: float | None = None

        for idx, eid in enumerate((usable_eid, raw_eid)):
            data = self.ha.get_state(eid)
            if data:
                val = safe_float(data.get("state"), None)
                if val is not None and 0.0 <= val <= 100.0:
                    if idx == 0:
                        usable = val
                    else:
                        raw = val

        eff_usable = usable if usable is not None else (raw if raw is not None else 50.0)
        eff_raw = raw if raw is not None else eff_usable
        return round(eff_usable, 1), round(eff_raw, 1)

    def get_charge_limit_soc(self) -> float:
        return self.ha.get_sensor_float(self.cfg.sensors.get("ev_charge_limit"), 90.0)

    def get_rated_range_km(self) -> float:
        return self.ha.get_sensor_float(self.cfg.sensors.get("ev_rated_range"), 300.0)

    def get_live_ev_w(self) -> float:
        eid = self.cfg.sensors.get("ev_power")
        if eid:
            data = self.ha.get_state(eid)
            if data:
                val = safe_float(data.get("state"), None)
                if val is not None:
                    unit = str(data.get("attributes", {}).get("unit_of_measurement", "W")).strip().lower()
                    return max(0.0, val * 1000.0 if unit == "kw" else val)
        last = self.load_last_state()
        if last.get("command") == "start":
            return self.current_own_draw_w(last)
        return 0.0

    def selected_phase(self) -> str:
        if self.cfg.overrides.get("single_phase") in ("L1", "L2", "L3"):
            return str(self.cfg.overrides["single_phase"])
        eid = (self.cfg.sensors.get("ev_single_phase_entity") or "").strip()
        if eid:
            st = (self.ha.get_state(eid) or {}).get("state")
            if st in ("L1", "L2", "L3"):
                return str(st)
        default_p = str(self.cfg.ev_charger.get("default_single_phase", "L1"))
        return default_p if default_p in ("L1", "L2", "L3") else "L1"

    def forced_phase_mode(self) -> str:
        if self.cfg.overrides.get("phase_mode") in ("Auto", "1-Phase", "3-Phase"):
            return str(self.cfg.overrides["phase_mode"])
        eid = (self.cfg.sensors.get("ev_phase_mode_entity") or "").strip()
        if eid:
            st = (self.ha.get_state(eid) or {}).get("state")
            if st in ("Auto", "1-Phase", "3-Phase"):
                return str(st)
        return str(self.cfg.ev_charger.get("default_phase_mode", "Auto"))

    def phase_limits(self, amps: int, phases: int, forced: str | None = None) -> tuple[int, int, int]:
        if forced is None:
            forced = self.forced_phase_mode()
        if forced == "1-Phase":
            phases = 1
        elif forced == "3-Phase":
            phases = 3
        if phases == 3:
            return (amps, amps, amps)
        return {"L1": (amps, 0, 0), "L2": (0, amps, 0), "L3": (0, 0, amps)}[self.selected_phase()]

    def amps_for(self, power_w: float, phases: int) -> int:
        voltage = int(self.cfg.ev_charger.get("voltage", 230))
        min_a = int(self.cfg.ev_charger.get("min_amps", 5))
        max_a = int(self.cfg.ev_charger.get("max_amps", 16))
        per_phase = power_w / max(1, phases)
        return max(min_a, min(max_a, int(per_phase / voltage)))

    def current_own_draw_w(self, last_state: dict[str, Any]) -> float:
        voltage = int(self.cfg.ev_charger.get("voltage", 230))
        return sum((int(last_state.get("p1", 0)), int(last_state.get("p2", 0)), int(last_state.get("p3", 0)))) * voltage

    def load_last_state(self) -> dict[str, Any]:
        path = self.cfg.data_file("easee_last_state.json")
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return {"p1": 0, "p2": 0, "p3": 0, "command": "stop", "mode": "idle", "last_change": None}

    def save_last_state(
        self,
        p1: int,
        p2: int,
        p3: int,
        command: str,
        mode: str = "idle",
        last_change: str | None = None,
    ) -> None:
        old = self.load_last_state()
        if last_change is None:
            last_change = datetime.datetime.now().isoformat() if command != old.get("command") else old.get("last_change")
        path = self.cfg.data_file("easee_last_state.json")
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump(
                    {
                        "p1": p1,
                        "p2": p2,
                        "p3": p3,
                        "command": command,
                        "mode": mode,
                        "last_change": last_change,
                    },
                    f,
                )
        except OSError as exc:
            logger.warning("easee state write failed: %s", exc)

    def apply_limits_and_command(
        self,
        p1: int,
        p2: int,
        p3: int,
        command: str,
        is_charging: bool = False,
        mode: str = "idle",
    ) -> None:
        last = self.load_last_state()
        charger_id = str(self.cfg.ev_charger.get("charger_id", "EMVV5SCC"))
        dry = self.cfg.dry_run

        if (p1, p2, p3) != (last.get("p1"), last.get("p2"), last.get("p3")):
            self.ha.call_service(
                "easee",
                "set_circuit_dynamic_limit",
                {"charger_id": charger_id, "current_p1": p1, "current_p2": p2, "current_p3": p3},
                dry_run=dry,
                reason=f"easee_limits ({mode})",
            )

        cmd_changed = command != last.get("command")
        if cmd_changed or (command == "start" and not is_charging):
            self.ha.call_service(
                "easee",
                "action_command",
                {"charger_id": charger_id, "action_command": command},
                dry_run=dry,
                reason=f"easee_command ({mode})",
            )

        if not dry:
            last_change = datetime.datetime.now().isoformat() if cmd_changed else last.get("last_change")
            self.save_last_state(p1, p2, p3, command, mode, last_change)

    def get_smoothed_solar_w(self, current_solar_w: float, now_: datetime.datetime) -> float:
        path = self.cfg.data_file("solar_history.json")
        history: list[dict[str, Any]] = []
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    history = json.load(f)
            except (json.JSONDecodeError, OSError):
                history = []
        cutoff = (now_ - datetime.timedelta(minutes=15)).isoformat()
        history = [h for h in history if h.get("time", "") >= cutoff]
        history.append({"time": now_.isoformat(), "watts": current_solar_w})
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump(history, f)
        except OSError:
            pass
        return sum(float(h.get("watts", 0.0)) for h in history) / len(history) if history else current_solar_w

    def _available_1phase_solar_w(self, smoothed_pool_w: float, saldering_active: bool) -> float:
        if saldering_active:
            return smoothed_pool_w
        phase_map = {
            "L1": self.cfg.sensors.get("grid_export_l1"),
            "L2": self.cfg.sensors.get("grid_export_l2"),
            "L3": self.cfg.sensors.get("grid_export_l3"),
        }
        return self.ha.get_power_w(phase_map[self.selected_phase()], 0.0)

    def solar_plan(
        self,
        smoothed_solar_w: float,
        is_charging: bool,
        last_state: dict[str, Any],
        saldering_active: bool,
        forced: str,
    ) -> tuple[int, int, int] | None:
        ecfg = self.cfg.ev_charger
        voltage = int(ecfg.get("voltage", 230))
        min_a = int(ecfg.get("min_amps", 5))
        max_a = int(ecfg.get("max_amps", 16))
        start_a = int(ecfg.get("solar_start_amps", 6))
        hyst_w = int(ecfg.get("stop_hysteresis_w", 250))

        min_1p_w = min_a * voltage
        start_1p_w = start_a * voltage
        min_3p_w = min_a * voltage * 3
        start_3p_w = min_a * voltage * 3
        solar_3p_w = max_a * voltage
        running_3phase = int(last_state.get("p2", 0)) > 0 or int(last_state.get("p3", 0)) > 0

        if forced == "1-Phase":
            avail = self._available_1phase_solar_w(smoothed_solar_w, saldering_active)
            min_req = (min_1p_w - hyst_w) if is_charging else start_1p_w
            return self.phase_limits(self.amps_for(avail, 1), 1, forced) if avail >= min_req else None

        if forced == "3-Phase":
            avail = smoothed_solar_w
            min_req = (min_3p_w - (hyst_w * 3)) if is_charging else start_3p_w
            return self.phase_limits(self.amps_for(avail, 3), 3, forced) if avail >= min_req else None

        if is_charging:
            phases = 3 if running_3phase else 1
            avail = smoothed_solar_w if phases == 3 else self._available_1phase_solar_w(smoothed_solar_w, saldering_active)
            if (avail / phases) < (min_1p_w - hyst_w):
                return None
            return self.phase_limits(self.amps_for(avail, phases), phases, forced)

        avail1 = self._available_1phase_solar_w(smoothed_solar_w, saldering_active)
        if start_1p_w <= avail1 < solar_3p_w:
            return self.phase_limits(self.amps_for(avail1, 1), 1, forced)
        if smoothed_solar_w >= max(solar_3p_w, start_3p_w):
            return self.phase_limits(self.amps_for(smoothed_solar_w, 3), 3, forced)
        if avail1 >= start_1p_w:
            return self.phase_limits(self.amps_for(avail1, 1), 1, forced)
        return None

    @staticmethod
    def _book_slot_wh(
        schedule: dict[str, dict[str, int]],
        slot: dict[str, Any],
        wh: float,
        battery_schedule: dict[str, dict[str, int]],
        winter_low_solar: bool,
    ) -> None:
        key = slot["key"]
        hours = slot["hours"]
        if key in schedule:
            schedule[key]["grid"] += round(wh / hours)
        else:
            if winter_low_solar:
                avail_solar_wh = 0.0
            else:
                batt_solar_w = battery_schedule.get(key, {}).get("solar", 0)
                avail_solar_wh = max(0.0, slot["forecast_wh"] - (batt_solar_w * hours))
            solar = min(avail_solar_wh, wh)
            schedule[key] = {"solar": round(solar / hours), "grid": round((wh - solar) / hours)}

    def build_car_schedule(
        self,
        now_: datetime.datetime,
        soc: float,
        rated_range: float,
        saldering_active: bool,
        cache: dict[str, Any],
        forecast: dict[datetime.datetime, float],
        baseload_profile: list[float],
        battery_schedule: dict[str, dict[str, int]],
        charge_limit_soc: float,
        trend: dict[datetime.datetime, float],
        price_stats: dict[str, Any],
        winter_low_solar: bool,
        forced_mode: str,
        upcoming_deps: list[dict[str, Any]],
        away_windows: list[dict[str, Any]],
    ) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]], list[dict[str, Any]]]:
        plan = cache.get("today")
        tomorrow_plan = cache.get("tomorrow")
        if not plan or not plan.get("valid"):
            return {}, {}, []

        tomorrow_known = bool(tomorrow_plan and not tomorrow_plan.get("is_cloned"))
        effective_tomorrow = tomorrow_plan if tomorrow_known else None
        horizon_end = self.solarbank.compute_horizon_end(plan, effective_tomorrow, now_)
        if horizon_end is None:
            return {}, {}, []

        slots = self.solarbank.gather_hour_slots(now_, horizon_end, plan, effective_tomorrow, forecast, baseload_profile)
        all_windows = away_windows + upcoming_deps

        avail_slots: list[dict[str, Any]] = []
        for s in slots:
            s_start = datetime.datetime.fromisoformat(str(s["key"]))
            s_end = s_start + datetime.timedelta(hours=1)
            is_away = any(s_start < d["ret_dt"] and s_end > d["dep_dt"] for d in all_windows)
            if not is_away:
                avail_slots.append(s)

        ecfg = self.cfg.ev_charger
        voltage = int(ecfg.get("voltage", 230))
        max_a = int(ecfg.get("max_amps", 16))
        car_cap_wh = float(ecfg.get("car_capacity_kwh", 70.0)) * 1000.0
        eff = float(ecfg.get("charging_efficiency", 0.90))
        idle_soc = float(ecfg.get("idle_target_soc", 50.0))
        mod_soc = float(ecfg.get("moderate_target_soc", 65.0))
        opp_soc = float(ecfg.get("opportunistic_target_soc", 80.0))
        winter_opp_soc = float(ecfg.get("winter_opportunistic_target_soc", 90.0))
        reserve_km = float(ecfg.get("reserve_range_km", 35.0))
        urgent_h = float(ecfg.get("urgent_hours", 1.5))

        active_phases = 1 if forced_mode == "1-Phase" else 3
        max_hour_wh = max_a * voltage * active_phases
        schedule: dict[str, dict[str, int]] = {}
        trend_schedule: dict[str, dict[str, int]] = {}

        # 1. Negative buy slots unconditionally
        for s in avail_slots:
            if s["bracket"] == "negative_buy":
                if winter_low_solar:
                    avail_solar_wh = 0.0
                else:
                    batt_solar_w = battery_schedule.get(s["key"], {}).get("solar", 0)
                    avail_solar_wh = max(0.0, s["forecast_wh"] - (batt_solar_w * s["hours"]))
                solar = min(avail_solar_wh, max_hour_wh)
                schedule[s["key"]] = {
                    "solar": round(solar / s["hours"]),
                    "grid": round((max_hour_wh - solar) / s["hours"]),
                }

        max_range_km = (rated_range / (soc / 100.0)) if soc > 0 else 400.0
        reserve_wh = (reserve_km / max_range_km) * car_cap_wh if max_range_km > 0 else 0.0
        start_wh = (soc / 100.0) * car_cap_wh
        idle_wh = (idle_soc / 100.0) * car_cap_wh
        slot_hours_map = {s["key"]: s["hours"] for s in avail_slots}

        def _projected_wh_before(target_dt: datetime.datetime) -> float:
            """Compute true chronological battery Wh right before `target_dt`,
            counting ONLY energy booked in slots strictly before `target_dt`
            and subtracting ONLY trips departing strictly before `target_dt`."""
            wh = start_wh
            for k, entry in schedule.items():
                dt_k = datetime.datetime.fromisoformat(k)
                if dt_k < target_dt:
                    hrs = slot_hours_map.get(k, 1.0)
                    wh += (entry.get("solar", 0) + entry.get("grid", 0)) * hrs * eff
            for k, entry in trend_schedule.items():
                dt_k = datetime.datetime.fromisoformat(k)
                if dt_k < target_dt:
                    wh += (entry.get("solar", 0) + entry.get("grid", 0)) * 1.0 * eff
            for prev_d in upcoming_deps:
                if prev_d["dep_dt"] < target_dt:
                    prev_trip_wh = (prev_d["dist_km"] / max_range_km) * car_cap_wh if max_range_km > 0 else 0.0
                    wh = max(0.0, wh - prev_trip_wh)
            return min(car_cap_wh, wh)

        # 2. Forward departure simulation FIRST (chronological! Never fooled by afternoon idle slots)
        departure_impacts: list[dict[str, Any]] = []
        for away in away_windows:
            departure_impacts.append(
                {
                    "id": away["id"],
                    "label": away["label"],
                    "departure_time": away["dep_dt"].isoformat(timespec="minutes"),
                    "return_time": away["ret_dt"].isoformat(timespec="minutes"),
                    "distance_km": away["dist_km"],
                    "duration_hours": away["duration_hours"],
                    "recurrence": away["recurrence"],
                    "hours_until": 0.0,
                    "trip_kwh": round(((away["dist_km"] / max_range_km) * car_cap_wh) / 1000.0, 2) if max_range_km > 0 else 0.0,
                    "required_soc_pct": 0.0,
                    "projected_soc_pct": round(soc, 1),
                    "planned_da_kwh": 0.0,
                    "deferred_trend_kwh": 0.0,
                    "est_grid_cost_eur": 0.0,
                    "planned_slots": [],
                    "status": "away",
                }
            )

        for d in upcoming_deps:
            trip_wh = (d["dist_km"] / max_range_km) * car_cap_wh if max_range_km > 0 else 0.0
            target_wh = min(car_cap_wh, trip_wh + reserve_wh)
            required_soc_pct = min(100.0, round((target_wh / car_cap_wh) * 100.0, 1))
            hours_until = round((d["dep_dt"] - now_).total_seconds() / 3600.0, 2)
            start_wh_before_trip = _projected_wh_before(d["dep_dt"])
            cur_wh_before_trip = start_wh_before_trip

            planned_da_wall_wh = 0.0
            deferred_trend_wall_wh = 0.0
            est_cost_eur = 0.0
            chosen_slots: list[str] = []

            if cur_wh_before_trip < target_wh:
                deficit_wall_wh = (target_wh - cur_wh_before_trip) / eff
                window = [s for s in avail_slots if datetime.datetime.fromisoformat(str(s["key"])) < d["dep_dt"]]

                if d["dep_dt"] > horizon_end:
                    cursor = horizon_end
                    while cursor < d["dep_dt"]:
                        is_away = any(cursor < x["ret_dt"] and cursor + datetime.timedelta(hours=1) > x["dep_dt"] for x in all_windows)
                        if not is_away and cursor in trend:
                            window.append(
                                {
                                    "key": cursor.isoformat(),
                                    "hours": 1.0,
                                    "buy_price": trend[cursor],
                                    "forecast_wh": 0.0,
                                    "is_trend": True,
                                }
                            )
                        cursor += datetime.timedelta(hours=1)

                for s in sorted(window, key=lambda x: x["buy_price"]):
                    if deficit_wall_wh <= 0:
                        break
                    if s.get("is_trend"):
                        already_trend = (
                            trend_schedule[s["key"]]["grid"] if s["key"] in trend_schedule else 0
                        )
                        avail_trend_cap = max_hour_wh - already_trend
                        if avail_trend_cap <= 0:
                            continue
                        take_wall = min(avail_trend_cap, deficit_wall_wh)
                        deficit_wall_wh -= take_wall
                        deferred_trend_wall_wh += take_wall
                        est_cost_eur += (take_wall / 1000.0) * float(s["buy_price"])
                        if s["key"] in trend_schedule:
                            trend_schedule[s["key"]]["grid"] += round(take_wall)
                        else:
                            trend_schedule[s["key"]] = {"solar": 0, "grid": round(take_wall)}
                        cur_wh_before_trip += take_wall * eff
                    else:
                        booked_wh = (schedule[s["key"]]["solar"] + schedule[s["key"]]["grid"]) * s["hours"] if s["key"] in schedule else 0.0
                        avail_cap = (max_hour_wh * s["hours"]) - booked_wh
                        if avail_cap <= 0:
                            continue
                        take_wall = min(avail_cap, deficit_wall_wh)
                        self._book_slot_wh(schedule, s, take_wall, battery_schedule, winter_low_solar)
                        deficit_wall_wh -= take_wall
                        planned_da_wall_wh += take_wall
                        est_cost_eur += (take_wall / 1000.0) * float(s["buy_price"])
                        chosen_slots.append(s["key"])
                        cur_wh_before_trip += take_wall * eff

            projected_soc_pct = round(min(100.0, (cur_wh_before_trip / car_cap_wh) * 100.0), 1)
            is_trip_urgent = hours_until <= urgent_h and ((soc / 100.0) * car_cap_wh) < target_wh
            if is_trip_urgent:
                trip_status = "urgent"
            elif start_wh_before_trip >= target_wh:
                trip_status = "ready"
            elif cur_wh_before_trip + 50.0 < target_wh:
                trip_status = "insufficient"
            elif deferred_trend_wall_wh > 0 and planned_da_wall_wh <= 0:
                trip_status = "deferred_cheap_future"
            else:
                trip_status = "scheduled"

            departure_impacts.append(
                {
                    "id": d["id"],
                    "label": d["label"],
                    "departure_time": d["dep_dt"].isoformat(timespec="minutes"),
                    "return_time": d["ret_dt"].isoformat(timespec="minutes"),
                    "distance_km": d["dist_km"],
                    "duration_hours": d["duration_hours"],
                    "recurrence": d["recurrence"],
                    "hours_until": hours_until,
                    "trip_kwh": round(trip_wh / 1000.0, 2),
                    "required_soc_pct": required_soc_pct,
                    "projected_soc_pct": projected_soc_pct,
                    "planned_da_kwh": round(planned_da_wall_wh / 1000.0, 2),
                    "deferred_trend_kwh": round(deferred_trend_wall_wh / 1000.0, 2),
                    "est_grid_cost_eur": round(est_cost_eur, 2),
                    "planned_slots": sorted(chosen_slots),
                    "status": trip_status,
                }
            )

        # 3. Idle baseline target (after pre-departure slots are secured!)
        current_wh = _projected_wh_before(horizon_end)
        if current_wh < idle_wh:
            deficit_wall_wh = (idle_wh - current_wh) / eff
            for s in sorted(avail_slots, key=lambda x: x["buy_price"]):
                if deficit_wall_wh <= 0:
                    break
                booked_wh = (schedule[s["key"]]["solar"] + schedule[s["key"]]["grid"]) * s["hours"] if s["key"] in schedule else 0.0
                avail_cap = (max_hour_wh * s["hours"]) - booked_wh
                if avail_cap <= 0:
                    continue
                take_wall = min(avail_cap, deficit_wall_wh)
                self._book_slot_wh(schedule, s, take_wall, battery_schedule, winter_low_solar)
                deficit_wall_wh -= take_wall
                current_wh += take_wall * eff

        # 4. Opportunistic multi-week trough fill
        trough_cap_soc = winter_opp_soc if winter_low_solar else opp_soc
        deep_target_wh = (min(trough_cap_soc, charge_limit_soc) / 100.0) * car_cap_wh
        mod_target_wh = (min(mod_soc, charge_limit_soc) / 100.0) * car_cap_wh

        for s in sorted(avail_slots, key=lambda x: x["buy_price"]):
            if s["buy_price"] <= price_stats["p10"]:
                target_wh = deep_target_wh
            elif s["buy_price"] <= price_stats["p20"]:
                target_wh = mod_target_wh
            else:
                continue
            if current_wh >= target_wh:
                continue
            booked_wh = (schedule[s["key"]]["solar"] + schedule[s["key"]]["grid"]) * s["hours"] if s["key"] in schedule else 0.0
            avail_cap = (max_hour_wh * s["hours"]) - booked_wh
            if avail_cap <= 0:
                continue
            needed_wall_wh = (target_wh - current_wh) / eff
            take_wall = min(avail_cap, needed_wall_wh)
            self._book_slot_wh(schedule, s, take_wall, battery_schedule, winter_low_solar)
            current_wh += take_wall * eff

        return schedule, trend_schedule, departure_impacts

    def decide(
        self,
        now_: datetime.datetime,
        solar_override: float,
        discharging_now: bool,
        battery_schedule: dict[str, dict[str, int]],
        forecast: dict[datetime.datetime, float],
        cache: dict[str, Any],
        baseload_profile: list[float],
    ) -> tuple[dict[str, Any], str, tuple[int, int, int], bool]:
        ecfg = self.cfg.ev_charger
        voltage = int(ecfg.get("voltage", 230))
        min_a = int(ecfg.get("min_amps", 5))
        max_a = int(ecfg.get("max_amps", 16))
        start_a = int(ecfg.get("solar_start_amps", 6))
        min_session_min = int(ecfg.get("min_session_minutes", 10))
        neg_sell_buf_w = float(ecfg.get("negative_sell_buffer_w", 400.0))
        car_cap_wh = float(ecfg.get("car_capacity_kwh", 70.0)) * 1000.0
        reserve_km = float(ecfg.get("reserve_range_km", 35.0))
        urgent_h = float(ecfg.get("urgent_hours", 1.5))
        opp_soc = float(ecfg.get("opportunistic_target_soc", 80.0))
        winter_opp_soc = float(ecfg.get("winter_opportunistic_target_soc", 90.0))
        solar_3p_w = max_a * voltage
        start_1p_w = start_a * voltage

        saldering_active = self.solarbank.is_saldering_active()
        price_info = self.market.current_prices_and_bracket(now_)
        bracket = price_info["bracket"]
        real_buy_map = self.market.get_real_buy_price_map(now_)
        slot_dt = now_.replace(minute=0, second=0, microsecond=0)
        price = real_buy_map.get(slot_dt, price_info["buy_price"])

        trend = self.market.get_eupp_trend_prices(real_buy_map)
        price_stats = self.market.compute_price_thresholds(trend)
        effective_threshold = price_stats["p10"]
        winter_low_solar, avg_daily_solar_kwh = self.market.is_winter_low_solar(forecast)
        forced_mode = self.forced_phase_mode()
        single_phase = self.selected_phase()

        soc, raw_soc = self.get_car_soc()
        charge_limit_soc = self.get_charge_limit_soc()
        rated_range = self.get_rated_range_km()
        upcoming_deps, away_windows = self.departures.get_active_departures(now_)

        car_schedule, car_trend_schedule, departure_impacts = self.build_car_schedule(
            now_=now_,
            soc=soc,
            rated_range=rated_range,
            saldering_active=saldering_active,
            cache=cache,
            forecast=forecast,
            baseload_profile=baseload_profile,
            battery_schedule=battery_schedule,
            charge_limit_soc=charge_limit_soc,
            trend=trend,
            price_stats=price_stats,
            winter_low_solar=winter_low_solar,
            forced_mode=forced_mode,
            upcoming_deps=upcoming_deps,
            away_windows=away_windows,
        )

        # Schedule summary metrics
        planned_solar_wh = sum(v.get("solar", 0) for v in car_schedule.values())
        planned_grid_wh = sum(v.get("grid", 0) for v in car_schedule.values())
        car_planned_kwh = round((planned_solar_wh + planned_grid_wh) / 1000.0, 2)
        car_est_cost_eur = 0.0
        for k, v in car_schedule.items():
            g_w = v.get("grid", 0)
            if g_w > 0:
                dt_k = datetime.datetime.fromisoformat(k)
                car_est_cost_eur += (g_w / 1000.0) * real_buy_map.get(dt_k, price)

        car_next_charge_hour = "None"
        if car_schedule:
            first_dt = datetime.datetime.fromisoformat(min(car_schedule.keys()))
            tag = "Tom. " if first_dt.date() > now_.date() else "Today "
            car_next_charge_hour = f"{tag}{first_dt.strftime('%H:%M')}"

        plugged_state = (self.ha.get_state(self.cfg.sensors.get("ev_plugged_in")) or {}).get("state", "off")
        plugged_in = str(plugged_state).lower() == "on"
        is_charging = str((self.ha.get_state(self.cfg.sensors.get("ev_status")) or {}).get("state", "")).lower() == "charging"
        smoothed_solar_w = self.get_smoothed_solar_w(solar_override, now_)

        base_metrics = {
            "soc": soc,
            "raw_soc": raw_soc,
            "charge_limit_soc": charge_limit_soc,
            "rated_range_km": round(rated_range, 1),
            "plugged_in": plugged_in,
            "is_charging": is_charging,
            "next_distance_km": upcoming_deps[0]["dist_km"] if upcoming_deps else None,
            "hours_to_departure": round((upcoming_deps[0]["dep_dt"] - now_).total_seconds() / 3600.0, 2) if upcoming_deps else None,
            "next_departure_label": upcoming_deps[0]["label"] if upcoming_deps else None,
            "price": round(price, 4),
            "effective_price_threshold": effective_threshold,
            "price_p20_threshold": price_stats["p20"],
            "price_avg_29d": price_stats["avg"],
            "winter_low_solar": winter_low_solar,
            "avg_daily_solar_kwh": avg_daily_solar_kwh,
            "solar_w": round(solar_override, 1),
            "smoothed_solar_w": round(smoothed_solar_w, 1),
            "saldering_active": saldering_active,
            "bracket": bracket,
            "phase_mode": forced_mode,
            "single_phase": single_phase,
            "car_schedule": car_schedule,
            "car_trend_schedule": car_trend_schedule,
            "car_next_charge_hour": car_next_charge_hour,
            "car_planned_kwh": car_planned_kwh,
            "car_planned_solar_kwh": round(planned_solar_wh / 1000.0, 2),
            "car_planned_grid_kwh": round(planned_grid_wh / 1000.0, 2),
            "car_est_cost_eur": round(car_est_cost_eur, 2),
            "trend_points": len(trend),
            "long_forecast": bool(trend),
            "departure_impacts": departure_impacts,
        }

        if not self.is_enabled():
            return (
                {**base_metrics, "enabled": False, "status": "disabled", "mode": "disabled", "limits": [0, 0, 0], "command": "stop", "is_urgent": False},
                "stop",
                (0, 0, 0),
                False,
            )

        if not plugged_in:
            return (
                {**base_metrics, "enabled": True, "status": "unplugged", "mode": "unplugged", "limits": [0, 0, 0], "command": "stop", "is_urgent": False},
                "stop",
                (0, 0, 0),
                False,
            )

        is_urgent = False
        if upcoming_deps:
            first = upcoming_deps[0]
            hours_to_dep = (first["dep_dt"] - now_).total_seconds() / 3600.0
            max_range_km = (rated_range / (soc / 100.0)) if soc > 0 else 400.0
            trip_wh = (first["dist_km"] / max_range_km) * car_cap_wh if max_range_km > 0 else 0.0
            reserve_wh = (reserve_km / max_range_km) * car_cap_wh if max_range_km > 0 else 0.0
            current_wh = (soc / 100.0) * car_cap_wh
            if hours_to_dep <= urgent_h and current_wh < (trip_wh + reserve_wh):
                is_urgent = True

        trough_cap_soc = winter_opp_soc if winter_low_solar else opp_soc
        emergency_floor = float(ecfg.get("emergency_floor_soc", 8.0))
        last_state = self.load_last_state()
        limits: tuple[int, int, int] = (0, 0, 0)
        mode = "idle"
        should_charge = False

        if emergency_floor > 0.0 and soc < emergency_floor:
            limits, mode, should_charge, is_urgent = self.phase_limits(10, 3, forced_mode), "emergency_floor_boost", True, True
        elif emergency_floor > 0.0 and soc < (emergency_floor + 0.5) and last_state.get("mode") == "emergency_floor_boost":
            mode = "emergency_floor_satisfied"
        elif soc >= charge_limit_soc:
            mode = "at_charge_limit"
        elif bracket == "negative_buy":
            limits, mode, should_charge = self.phase_limits(max_a, 3, forced_mode), "negbuy_max_3phase", True
        elif is_urgent:
            limits, mode, should_charge = self.phase_limits(max_a, 3, forced_mode), "departure_urgency_boost", True
        else:
            slot_key = slot_dt.isoformat()
            planned = car_schedule.get(slot_key)
            is_away = bool(away_windows)

            if is_away:
                mode, should_charge = "away_window_lockout", False
            elif planned:
                planned_w = planned["solar"] + planned["grid"]
                phases = 3 if planned_w > solar_3p_w else 1
                limits = self.phase_limits(self.amps_for(planned_w, phases), phases, forced_mode)
                mode, should_charge = "departure_scheduled_charge", True
            elif price <= effective_threshold and soc < min(trough_cap_soc, charge_limit_soc):
                limits, mode, should_charge = self.phase_limits(max_a, 3, forced_mode), "grid_cheap_3phase", True
            elif bracket == "negative_sell":
                neg_sell_w = max(smoothed_solar_w + neg_sell_buf_w, start_1p_w)
                phases = 3 if neg_sell_w > solar_3p_w else 1
                limits = self.phase_limits(self.amps_for(neg_sell_w, phases), phases, forced_mode)
                mode, should_charge = "negsell_solar_absorb", True
            elif not winter_low_solar:
                plan = self.solar_plan(smoothed_solar_w, is_charging, last_state, saldering_active, forced_mode)
                if plan:
                    limits, mode, should_charge = plan, "solar_excess", True

        if should_charge and not is_urgent and discharging_now:
            should_charge, limits = False, (0, 0, 0)
            mode += "_blocked_battery_discharging"

        mins_since_change = 999.0
        if last_state.get("last_change"):
            try:
                last_dt = datetime.datetime.fromisoformat(str(last_state["last_change"]))
                mins_since_change = (now_ - last_dt).total_seconds() / 60.0
            except (ValueError, TypeError):
                pass

        if not is_urgent and mins_since_change < min_session_min:
            last_cmd = last_state.get("command", "stop")
            last_mode = last_state.get("mode", "")
            if (
                last_cmd == "start"
                and last_mode in ("solar_excess", "solar_excess_cooldown_hold")
                and mode == "idle"
                and not should_charge
            ):
                should_charge = True
                limits = self.phase_limits(min_a, 1, forced_mode)
                mode = "solar_excess_cooldown_hold"
            elif last_cmd == "stop" and should_charge and mode == "solar_excess":
                should_charge = False
                limits = (0, 0, 0)
                mode = "solar_excess_start_lockout"

        command = "start" if should_charge else "stop"
        result = {
            **base_metrics,
            "enabled": True,
            "status": mode,
            "mode": mode,
            "limits": list(limits),
            "command": command,
            "commanded_w": sum(limits) * voltage,
            "is_urgent": is_urgent,
        }
        return result, command, limits, is_charging
