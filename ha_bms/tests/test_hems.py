"""End-to-end smoke tests for the HEMS Home Assistant App (run in demo mode)."""
from __future__ import annotations

import datetime
import os
import tempfile
import unittest
from pathlib import Path

os.environ["HEMS_DEMO_MODE"] = "1"

from app.config import AppConfig
from app.orchestrator import HEMSOrchestrator


class TestHEMSApp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = AppConfig(data_dir=Path(self.tmp.name))
        self.orch = HEMSOrchestrator(self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_orchestrator_runs_and_builds_metrics_and_schedule(self) -> None:
        out = self.orch.run_once()
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["dry_run"])
        self.assertIn("live", out)
        self.assertIn("market", out)
        self.assertIn("solarbank", out)
        self.assertIn("easee", out)
        self.assertIn("growatt", out)
        self.assertEqual(out["solarbank"]["capacity_wh"], 7000.0)
        self.assertTrue(out["solarbank"]["capacity_source"].startswith("entity:"))
        self.assertEqual(out["solarbank"]["max_charge_w"], 3000.0)
        self.assertEqual(out["solarbank"]["max_discharge_w"], 800.0)
        self.assertEqual(out["solarbank"]["round_trip_eff_pct"], 82.5)
        self.assertEqual(out["solarbank"]["rte_source"], "config")
        self.assertTrue(out["solarbank"]["zonnebonus_on_battery_export"])
        self.assertGreater(len(out["schedule_rows"]), 0)
        self.assertGreater(len(out["extended_schedule_rows"]), len(out["schedule_rows"]))
        self.assertGreaterEqual(len(out["extended_schedule_rows"]), 200)
        for row in out["extended_schedule_rows"]:
            self.assertIn("buy_price", row)
            self.assertIn("sell_price", row)
        self.assertGreater(len(out["resolved_entities"]), 10)

    def test_departure_drives_ev_schedule_and_impacts(self) -> None:
        dep_dt = (datetime.datetime.now() + datetime.timedelta(hours=10)).replace(minute=0, second=0, microsecond=0)
        created = self.orch.departures.add(
            {
                "label": "Long Roadtrip",
                "departure_time": dep_dt.isoformat(timespec="minutes"),
                "distance_km": 320,
                "duration_hours": 12,
                "recurrence": "None",
                "active": True,
            }
        )
        out = self.orch.run_once()
        impacts = out["departure_impacts"]
        self.assertEqual(len(impacts), 1)
        self.assertEqual(impacts[0]["id"], created["id"])
        self.assertGreater(impacts[0]["trip_kwh"], 40.0)
        self.assertGreater(out["easee"]["car_planned_kwh"], 0.0)

        # Ensure away window is reflected in schedule_rows
        away_rows = [r for r in out["schedule_rows"] if r["car_away"]]
        self.assertGreater(len(away_rows), 0)

    def test_recurring_departure_advances_after_passing(self) -> None:
        past_dt = (datetime.datetime.now() - datetime.timedelta(hours=26)).replace(minute=0, second=0, microsecond=0)
        self.orch.departures.add(
            {
                "label": "Daily Commute",
                "departure_time": past_dt.isoformat(timespec="minutes"),
                "distance_km": 80,
                "duration_hours": 8,
                "recurrence": "Daily",
                "active": True,
            }
        )
        upcoming, _ = self.orch.departures.get_active_departures(datetime.datetime.now())
        self.assertEqual(len(upcoming), 1)
        self.assertGreater(upcoming[0]["dep_dt"], datetime.datetime.now())

    def test_empirical_rte_calculation_with_soc_correction(self) -> None:
        sb = self.orch.solarbank
        # Mock 30 kWh charged, 24.5 kWh discharged, +10% SoC rise on 7 kWh pack (+0.7 kWh stored)
        # Expected adj_out = 24.5 + 0.7 * sqrt(0.825) = 25.136 -> RTE = 25.136 / 30.0 = 83.8%
        entities = {
            "soc": "sensor.mock_soc",
            "charged_energy": "sensor.mock_chg",
            "discharged_energy": "sensor.mock_dis",
        }
        orig_get_state = self.orch.ha.get_state
        orig_get_hist = self.orch.ha.get_history
        try:
            self.orch.ha.get_state = lambda eid, **kw: {"state": "100", "attributes": {"unit_of_measurement": "kWh"}}
            def mock_hist(eid: str, days: int = 14):
                if eid == "sensor.mock_chg":
                    return [{"state": "100.0"}, {"state": "130.0"}]
                if eid == "sensor.mock_dis":
                    return [{"state": "50.0"}, {"state": "74.5"}]
                if eid == "sensor.mock_soc":
                    return [{"state": "40"}, {"state": "50"}]
                return []
            self.orch.ha.get_history = mock_hist
            info = sb.estimate_round_trip_efficiency(entities, cap_wh=7000.0)
            self.assertEqual(info["rte_source"], "measured")
            self.assertAlmostEqual(info["round_trip_eff_pct"], 83.8, places=1)
        finally:
            self.orch.ha.get_state = orig_get_state
            self.orch.ha.get_history = orig_get_hist

    def test_zonnebonus_and_rte_triggers_charge_on_high_price_day(self) -> None:
        sb = self.orch.solarbank
        base_day = datetime.datetime(2026, 11, 26, 11, 0, 0)
        table = [
            (11, 0.517, 0.574, 545, 420),
            (12, 0.509, 0.562, 632, 450),
            (13, 0.526, 0.589, 577, 420),
            (14, 0.538, 0.606, 357, 420),
            (15, 0.567, 0.649, 237, 460),
            (16, 0.583, 0.673,  52, 580),
            (17, 0.595, 0.692,   0, 780),
            (18, 0.589, 0.682,   0, 820),
            (19, 0.576, 0.663,   0, 750),
            (20, 0.522, 0.582,   0, 650),
            (21, 0.494, 0.540,   0, 520),
            (22, 0.464, 0.320,   0, 400),
            (23, 0.425, 0.281,   0, 320),
        ]
        slots = [
            {
                "key": base_day.replace(hour=h).isoformat(),
                "start": base_day.replace(hour=h),
                "hours": 1.0,
                "buy_price": b,
                "sell_price": s,
                "forecast_wh": float(sol),
                "baseload_wh": float(bl),
                "bracket": "peak" if h in (15, 16, 17, 18, 19) else "average",
            }
            for h, b, s, sol, bl in table
        ]
        plan = {"min_buy": 0.425, "day_avg_sell": 0.55}
        chg, dis, _ = sb.solve_dp(slots, start_soc_pct=16.7, saldering_active=True, plan=plan, now_=base_day, capacity_wh=7200.0)
        self.assertGreater(len(chg), 0, "Should charge during 11:00-12:00 with integrated Zonnebonus")
        self.assertGreater(len(dis), 1, "Should discharge across afternoon Zonnebonus peak hours")

    def test_apply_control_enforces_pause_when_hw_still_discharging(self) -> None:
        sb = self.orch.solarbank
        # Simulate last_state already believing we paused at 0W, while hardware is still
        # stuck discharging at 727W in self_consumption mode
        sb.save_last_state(None, 0)
        entities = {
            "grid_flow": "select.mock_grid_flow",
            "power_control": "number.mock_power_control",
            "usage_mode": "select.mock_usage_mode",
        }
        orig_get_state = self.orch.ha.get_state
        try:
            def mock_state(eid: str, **kw):
                if eid == "select.mock_grid_flow":
                    return {"state": "discharge", "attributes": {"options": ["charge", "discharge"]}}
                if eid == "number.mock_power_control":
                    return {"state": "727", "attributes": {"unit_of_measurement": "W"}}
                if eid == "select.mock_usage_mode":
                    return {"state": "self_consumption", "attributes": {"options": ["self_consumption", "third_party"]}}
                return None

            self.orch.ha.get_state = mock_state
            self.orch.ha.recorded_actions = []
            applied_dir, applied_power = sb.apply_control(None, 0, entities, enabled=True)
            self.assertIsNone(applied_dir)
            self.assertEqual(applied_power, 0)
            services = [(a["service"], a["data"]) for a in self.orch.ha.recorded_actions]
            self.assertIn(("select.select_option", {"entity_id": "select.mock_usage_mode", "option": "third_party"}), services)
            self.assertIn(("number.set_value", {"entity_id": "number.mock_power_control", "value": 0}), services)

            # When scheduler is disabled, apply_control must not send any commands
            self.orch.ha.recorded_actions = []
            sb.apply_control(None, 0, entities, enabled=False)
            self.assertEqual(self.orch.ha.recorded_actions, [])
        finally:
            self.orch.ha.get_state = orig_get_state

    def test_low_soc_schedules_cheapest_overnight_slot_before_morning_departure(self) -> None:
        """Replay user's 00:00-23:00 scenario: 10% SoC, 44.5km range, 08:00 Voetbal (50km).
        Must NOT trigger emergency_floor_boost at 00:00 (€0.373), and MUST book 06:00 (€0.357)
        before the 08:00 departure instead of hallucinating afternoon 11:00-23:00 idle charge."""
        base_day = datetime.datetime(2026, 11, 28, 0, 10, 0)
        buy_24 = [
            0.373, 0.381, 0.375, 0.373, 0.371, 0.369,
            0.357, 0.367, 0.382, 0.375, 0.351, 0.336,
            0.333, 0.340, 0.354, 0.373, 0.390, 0.403,
            0.377, 0.364, 0.355, 0.351, 0.348, 0.333,
        ]
        sell_24 = [0.22] * 24
        cache = {
            "today": {
                "valid": True,
                "is_cloned": False,
                "buy_hourly": buy_24,
                "sell_hourly": sell_24,
                "day_avg_buy": sum(buy_24) / 24.0,
                "day_avg_sell": 0.22,
                "min_buy": min(buy_24),
                "max_buy": max(buy_24),
                "max_sell": 0.22,
            },
            "tomorrow": None,
        }
        upcoming = [
            {
                "id": "voetbal",
                "label": "Voetbal",
                "dep_dt": datetime.datetime(2026, 11, 28, 8, 0, 0),
                "ret_dt": datetime.datetime(2026, 11, 28, 10, 0, 0),
                "dist_km": 50.0,
                "duration_hours": 2.0,
                "recurrence": "Weekly",
            }
        ]
        sched, _, impacts = self.orch.easee.build_car_schedule(
            now_=base_day,
            soc=10.0,
            rated_range=44.5,
            saldering_active=True,
            cache=cache,
            forecast={},
            baseload_profile=[400.0] * 24,
            battery_schedule={},
            charge_limit_soc=80.0,
            trend={},
            price_stats={"p10": 0.13, "p20": 0.20, "avg": 0.30},
            winter_low_solar=True,
            forced_mode="Auto",
            upcoming_deps=upcoming,
            away_windows=[],
        )
        # Cheapest pre-08:00 hour is 06:00 (€0.357) — MUST be booked for Voetbal!
        key_06 = datetime.datetime(2026, 11, 28, 6, 0, 0).isoformat()
        self.assertIn(key_06, sched, f"Expected overnight 06:00 slot to be scheduled, got {sorted(sched.keys())}")
        self.assertEqual(impacts[0]["status"], "scheduled")
        self.assertIn(key_06, impacts[0]["planned_slots"])
        # 00:00 (€0.373) should NOT be booked when 06:00 (€0.357) is cheaper
        key_00 = datetime.datetime(2026, 11, 28, 0, 0, 0).isoformat()
        self.assertNotIn(key_00, sched)


if __name__ == "__main__":
    unittest.main()
