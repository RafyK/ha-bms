"""Car departure store, recurrence engine, HA helper importer, and trip impact calculator.

Replaces the 5-slot Card.yaml input helpers + 5-minute recurrence automation
with an unlimited, persistent departures store that directly drives EV charging
schedules and away-window lockouts.
"""
from __future__ import annotations

import datetime
import json
import logging
import uuid
from typing import Any

from .config import AppConfig
from .ha_client import HAClient, safe_float

logger = logging.getLogger("hems.departures")

VALID_RECURRENCES = ("None", "Daily", "Weekly")


class DepartureStore:
    """Persists and maintains EV departure schedules in DATA_DIR/departures.json."""

    def __init__(self, config: AppConfig, ha: HAClient) -> None:
        self.cfg = config
        self.ha = ha
        self.path = config.data_file("departures.json")
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                with self.path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    self._items = [self._normalize_item(item) for item in data if isinstance(item, dict)]
                    return
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Failed to load departures.json: %s", exc)
        self._items = []

    def _save(self) -> None:
        try:
            with self.path.open("w", encoding="utf-8") as f:
                json.dump(self._items, f, indent=2)
        except OSError as exc:
            logger.error("Failed to save departures.json: %s", exc)

    @staticmethod
    def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
        rec = str(item.get("recurrence", "None"))
        if rec not in VALID_RECURRENCES:
            rec = "None"
        return {
            "id": str(item.get("id") or uuid.uuid4().hex[:8]),
            "label": str(item.get("label") or "").strip(),
            "departure_time": str(item.get("departure_time") or ""),
            "distance_km": max(0.0, float(safe_float(item.get("distance_km"), 0.0) or 0.0)),
            "duration_hours": max(0.0, float(safe_float(item.get("duration_hours"), 0.0) or 0.0)),
            "recurrence": rec,
            "active": bool(item.get("active", True)),
        }

    def list_all(self) -> list[dict[str, Any]]:
        return sorted(
            [dict(i) for i in self._items],
            key=lambda x: (not x["active"], x["departure_time"] or "9999"),
        )

    def add(self, payload: dict[str, Any]) -> dict[str, Any]:
        item = self._normalize_item({**payload, "id": uuid.uuid4().hex[:8]})
        if not item["departure_time"]:
            default_dt = (datetime.datetime.now() + datetime.timedelta(hours=12)).replace(minute=0, second=0, microsecond=0)
            item["departure_time"] = default_dt.isoformat(timespec="minutes")
        # Validate timestamp
        datetime.datetime.fromisoformat(item["departure_time"])
        self._items.append(item)
        self._save()
        return dict(item)

    def update(self, dep_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        for idx, existing in enumerate(self._items):
            if existing["id"] == dep_id:
                merged = {**existing, **payload, "id": dep_id}
                normalized = self._normalize_item(merged)
                datetime.datetime.fromisoformat(normalized["departure_time"])
                self._items[idx] = normalized
                self._save()
                return dict(normalized)
        return None

    def delete(self, dep_id: str) -> bool:
        before = len(self._items)
        self._items = [i for i in self._items if i["id"] != dep_id]
        if len(self._items) != before:
            self._save()
            return True
        return False

    def import_from_ha_helpers(self, only_if_empty: bool = False) -> int:
        """Import active departure slots 1..5 from legacy HA input_* helpers (Card.yaml)."""
        if only_if_empty and self._items:
            return 0

        existing_signatures = {
            (i["departure_time"][:16], round(i["distance_km"], 1), i["recurrence"])
            for i in self._items
        }
        imported = 0

        for idx in range(1, 6):
            active_state = self.ha.get_state(f"input_boolean.departure_{idx}_active")
            if not active_state or active_state.get("state") != "on":
                continue
            dt_state = self.ha.get_state(f"input_datetime.departure_{idx}")
            dist_state = self.ha.get_state(f"input_number.distance_{idx}")
            dur_state = self.ha.get_state(f"input_number.duration_{idx}")
            rec_state = self.ha.get_state(f"input_select.departure_{idx}_recurrence")

            raw_dt = str((dt_state or {}).get("state", ""))
            if not raw_dt or raw_dt in ("unknown", "unavailable"):
                continue
            try:
                parsed_dt = datetime.datetime.fromisoformat(raw_dt)
            except ValueError:
                continue

            dist_km = safe_float((dist_state or {}).get("state"), 0.0) or 0.0
            dur_val = safe_float((dur_state or {}).get("state"), 0.0) or 0.0
            dur_unit = str((dur_state or {}).get("attributes", {}).get("unit_of_measurement", "h")).strip().lower()
            # Original energy_management.yaml stored duration in days ('d') while Card.yaml labeled it hours
            dur_hours = dur_val * 24.0 if dur_unit in ("d", "day", "days") else dur_val
            rec = str((rec_state or {}).get("state", "None"))
            if rec not in VALID_RECURRENCES:
                rec = "None"

            iso_dt = parsed_dt.isoformat(timespec="minutes")
            sig = (iso_dt[:16], round(dist_km, 1), rec)
            if sig in existing_signatures:
                continue

            self._items.append(
                self._normalize_item(
                    {
                        "label": f"Departure {idx}",
                        "departure_time": iso_dt,
                        "distance_km": dist_km,
                        "duration_hours": round(dur_hours, 2),
                        "recurrence": rec,
                        "active": True,
                    }
                )
            )
            existing_signatures.add(sig)
            imported += 1

        if imported:
            self._save()
            logger.info("Imported %d departure(s) from Home Assistant input helpers", imported)
        return imported

    def advance_and_prune(self, now_: datetime.datetime) -> bool:
        """Advance passed recurring departures and deactivate completed one-off trips.

        Note: One-off or recurring trips where `dep_dt <= now_ < ret_dt` are
        kept at their current window until `ret_dt` passes so away-window lockout
        functions properly.
        """
        changed = False
        for item in self._items:
            if not item.get("active"):
                continue
            try:
                dep_dt = datetime.datetime.fromisoformat(item["departure_time"])
            except (ValueError, TypeError):
                continue

            ret_dt = dep_dt + datetime.timedelta(hours=float(item.get("duration_hours", 0.0)))
            if ret_dt > now_:
                continue

            rec = item.get("recurrence", "None")
            if rec == "Daily":
                while dep_dt <= now_:
                    dep_dt += datetime.timedelta(days=1)
                item["departure_time"] = dep_dt.isoformat(timespec="minutes")
                changed = True
            elif rec == "Weekly":
                while dep_dt <= now_:
                    dep_dt += datetime.timedelta(days=7)
                item["departure_time"] = dep_dt.isoformat(timespec="minutes")
                changed = True
            else:
                item["active"] = False
                changed = True

        if changed:
            self._save()
        return changed

    def get_active_departures(self, now_: datetime.datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return (upcoming_departures, current_away_windows) chronologically sorted."""
        self.advance_and_prune(now_)
        upcoming: list[dict[str, Any]] = []
        away_now: list[dict[str, Any]] = []

        for item in self._items:
            if not item.get("active"):
                continue
            try:
                dep_dt = datetime.datetime.fromisoformat(item["departure_time"])
            except (ValueError, TypeError):
                continue
            dist_km = float(item.get("distance_km", 0.0))
            dur_h = float(item.get("duration_hours", 0.0))
            ret_dt = dep_dt + datetime.timedelta(hours=dur_h)

            entry = {
                "id": item["id"],
                "label": item.get("label") or "",
                "dep_dt": dep_dt,
                "ret_dt": ret_dt,
                "dist_km": dist_km,
                "duration_hours": dur_h,
                "recurrence": item.get("recurrence", "None"),
            }

            if dep_dt <= now_ < ret_dt:
                away_now.append(entry)
            elif dep_dt > now_ and dist_km > 0:
                upcoming.append(entry)

        upcoming.sort(key=lambda x: x["dep_dt"])
        away_now.sort(key=lambda x: x["dep_dt"])
        return upcoming, away_now
