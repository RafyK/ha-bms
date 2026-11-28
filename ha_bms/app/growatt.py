"""Growatt solar inverter active power curtailment controller."""
from __future__ import annotations

import datetime
import json
import logging
from typing import Any

from .config import AppConfig
from .ha_client import HAClient, safe_float

logger = logging.getLogger("hems.growatt")


class GrowattController:
    def __init__(self, config: AppConfig, ha: HAClient) -> None:
        self.cfg = config
        self.ha = ha

    def get_power_entity(self) -> str | None:
        explicit = (self.cfg.sensors.get("inverter_power") or "").strip()
        if explicit:
            return explicit
        return self.ha.find_entity(
            "sensor",
            include_any=("growatt", "inverter", "shine"),
            include_any_2=("output_power", "pac", "ac_power"),
            exclude_any=("battery", "anker", "easee", "grid", "solcast", "forecast", "today", "total", "energy", "voltage", "current", "temp", "frequency"),
            device_class="power",
        ) or self.ha.find_entity(
            "sensor",
            include_any=("growatt", "inverter", "shine"),
            exclude_any=("battery", "anker", "easee", "grid", "solcast", "forecast", "today", "total", "energy", "voltage", "current", "temp", "frequency"),
            device_class="power",
        )

    def get_rate_entity(self) -> str | None:
        explicit = (self.cfg.sensors.get("inverter_rate") or "").strip()
        if explicit:
            return explicit
        return self.ha.find_entity(
            "number",
            include_any=("growatt", "inverter", "shine"),
            include_any_2=("active_power_rate", "power_rate", "export_limit"),
            exclude_any=("anker", "solarbank", "easee", "tesly"),
        ) or self.ha.find_entity(
            "number",
            include_any=("growatt", "inverter", "shine"),
            exclude_any=("anker", "solarbank", "easee", "tesly"),
        )

    def get_live_inverter_w(self) -> float:
        eid = self.get_power_entity()
        return max(0.0, self.ha.get_power_w(eid, 0.0)) if eid else 0.0

    def compute_rate(
        self,
        inv_w: float,
        grid_import_w: float,
        grid_export_w: float,
        ev_active_w: float = 0.0,
        batt_charge_w: float = 0.0,
    ) -> int:
        max_w = max(100.0, float(self.cfg.inverter.get("max_w", 7000.0)))
        min_pct = int(self.cfg.inverter.get("min_curtail_pct", 0))
        local_load_w = max(0.0, inv_w + grid_import_w - grid_export_w)
        target_w = max(local_load_w, ev_active_w + batt_charge_w)
        pct = int(round((target_w / max_w) * 100.0))
        return max(min_pct, min(100, pct))

    def _load_state(self) -> dict[str, Any]:
        path = self.cfg.data_file("growatt_last_state.json")
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                pass
        return {"rate_pct": None, "updated_at": None}

    def _save_state(self, rate_pct: int) -> None:
        path = self.cfg.data_file("growatt_last_state.json")
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump({"rate_pct": rate_pct, "updated_at": datetime.datetime.now().isoformat()}, f)
        except OSError as exc:
            logger.warning("growatt state write failed: %s", exc)

    def apply_curtailment(
        self,
        bracket: str,
        inv_w: float,
        grid_import_w: float,
        grid_export_w: float,
        ev_w: float,
        batt_charge_w: float,
    ) -> dict[str, Any]:
        power_entity = self.get_power_entity()
        rate_entity = self.get_rate_entity()
        local_load_w = max(0.0, inv_w + grid_import_w - grid_export_w)
        enabled = bool(self.cfg.inverter.get("enabled", True))

        if not enabled or not rate_entity:
            return {
                "enabled": enabled,
                "power_entity_id": power_entity,
                "entity_id": rate_entity,
                "curtailing": False,
                "target_rate_pct": 100,
                "inverter_w": round(inv_w, 1),
                "local_load_w": round(local_load_w, 1),
                "ev_active_w": round(ev_w, 1),
                "batt_charge_w": round(batt_charge_w, 1),
            }

        current_rate = safe_float((self.ha.get_state(rate_entity) or {}).get("state"), None)
        last = self._load_state()

        if bracket == "negative_sell":
            target_pct = self.compute_rate(inv_w, grid_import_w, grid_export_w, ev_w, batt_charge_w)
            curtailing = True
        else:
            target_pct = 100
            curtailing = False

        hw_mismatch = current_rate is not None and abs(current_rate - target_pct) >= 2
        if target_pct != last.get("rate_pct") or hw_mismatch:
            dry = self.cfg.dry_run
            self.ha.call_service(
                "number",
                "set_value",
                {"entity_id": rate_entity, "value": target_pct},
                dry_run=dry,
                reason="growatt_curtailment" if curtailing else "growatt_restore_100",
            )
            if not dry:
                self._save_state(target_pct)

        return {
            "enabled": enabled,
            "power_entity_id": power_entity,
            "entity_id": rate_entity,
            "curtailing": curtailing,
            "target_rate_pct": target_pct,
            "current_rate_pct": current_rate,
            "inverter_w": round(inv_w, 1),
            "local_load_w": round(local_load_w, 1),
            "ev_active_w": round(ev_w, 1),
            "batt_charge_w": round(batt_charge_w, 1),
        }
