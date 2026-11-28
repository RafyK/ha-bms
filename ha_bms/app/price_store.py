"""Electricity price store, solar forecast parser, and 29-day trough analytics.

Implements the 3-tier price hierarchy (ENTSO-E -> Nordpool -> calibrated EUPP)
with midnight rollover freeze, persistent date-keyed caching, and Solcast
7-day solar forecast aggregation.
"""
from __future__ import annotations

import datetime
import json
import logging
from typing import Any

import requests

from .config import AppConfig
from .ha_client import HAClient, safe_float

logger = logging.getLogger("hems.prices")

CACHE_SCHEMA = 8
PRICE_POLL_INTERVAL_MINUTES = 30
MIDNIGHT_FREEZE_START = (23, 45)
MIDNIGHT_FREEZE_END = (0, 25)
EUPP_BASE = "https://api.eupowerprices.com"
EUPP_CACHE_HOURS = 6

SOURCE_PRIORITY = {
    "entsoe": 3,
    "nordpool": 2,
    "eupp_fallback": 1,
}

DEFAULT_BASELOAD_HOURLY_W = [
    280.0, 260.0, 250.0, 250.0, 260.0, 300.0,
    420.0, 550.0, 500.0, 420.0, 400.0, 420.0,
    450.0, 420.0, 420.0, 460.0, 580.0, 780.0,
    820.0, 750.0, 650.0, 520.0, 400.0, 320.0,
]


def parse_local_timestamp(ts_str: Any) -> datetime.datetime | None:
    """Parse an ISO timestamp string into a naive local datetime."""
    try:
        s = str(ts_str).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None


def _is_midnight_freeze_window(now_: datetime.datetime) -> bool:
    hm = (now_.hour, now_.minute)
    return hm >= MIDNIGHT_FREEZE_START or hm <= MIDNIGHT_FREEZE_END


def _parse_hourly_list(raw_val: Any) -> list[float] | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if s.lower() in ("", "none", "unknown", "unavailable", "null"):
            return None
        if s.startswith("[") and s.endswith("]"):
            try:
                raw_val = json.loads(s)
            except json.JSONDecodeError:
                raw_val = [x.strip() for x in s[1:-1].split(",") if x.strip()]
        else:
            raw_val = [x.strip() for x in s.split(",") if x.strip()]
    if not isinstance(raw_val, list) or len(raw_val) != 24:
        return None
    out: list[float] = []
    for item in raw_val:
        v = safe_float(item, None)
        if v is None:
            return None
        out.append(round(v, 5))
    return out


class MarketDataService:
    """Handles price sensors, EUPP trend data, Solcast forecasts, and baseload profiles."""

    def __init__(self, config: AppConfig, ha: HAClient) -> None:
        self.cfg = config
        self.ha = ha

    # ---------- Solar Forecasts ----------

    def get_forecast_series(self) -> dict[datetime.datetime, float]:
        """Parse configured Solcast / compatible solar forecast entities into {dt: watts}."""
        parsed: dict[datetime.datetime, float] = {}
        entities = self.cfg.forecasts.get("solar_entities") or []
        for entity_id in entities:
            data = self.ha.get_state(entity_id)
            if not data:
                continue
            attrs = data.get("attributes", {})

            # Solcast formats: detailedForecast, detailedHourly, or forecast
            solcast_data = (
                attrs.get("detailedForecast")
                or attrs.get("detailedHourly")
                or attrs.get("forecast")
            )
            if isinstance(solcast_data, list):
                for item in solcast_data:
                    if not isinstance(item, dict):
                        continue
                    ts_str = item.get("period_start") or item.get("datetime") or item.get("time")
                    raw_kw = item.get("pv_estimate")
                    if raw_kw is None:
                        raw_kw = item.get("pv_estimate10")
                    kw_val = safe_float(raw_kw, None)
                    if ts_str and kw_val is not None:
                        dt = parse_local_timestamp(ts_str)
                        if dt is not None:
                            parsed[dt] = kw_val * 1000.0
                continue

            # Legacy forecast.solar format: {"watts": {iso_ts: watts}}
            watts = attrs.get("watts", {})
            if isinstance(watts, dict):
                for k, v in watts.items():
                    dt = parse_local_timestamp(k)
                    val = safe_float(v, None)
                    if dt is not None and val is not None:
                        parsed[dt] = val

        return parsed

    @staticmethod
    def forecast_watts_at(series: dict[datetime.datetime, float], dt: datetime.datetime) -> float:
        val = 0.0
        for k in sorted(series.keys()):
            if k <= dt:
                val = series[k]
            else:
                break
        return val

    @classmethod
    def forecast_wh_between(
        cls,
        series: dict[datetime.datetime, float],
        start_dt: datetime.datetime,
        end_dt: datetime.datetime,
    ) -> float:
        if not series or end_dt <= start_dt:
            return 0.0
        total = 0.0
        step = datetime.timedelta(minutes=15)
        t = start_dt
        while t < end_dt:
            total += cls.forecast_watts_at(series, t) * 0.25
            t += step
        return total

    def is_winter_low_solar(self, series: dict[datetime.datetime, float] | None = None) -> tuple[bool, float]:
        """Return (is_winter_low_solar, avg_daily_kwh)."""
        if series is None:
            series = self.get_forecast_series()
        threshold = float(self.cfg.forecasts.get("winter_low_solar_kwh", 8.0))
        if not series:
            return True, 0.0
        keys = sorted(series.keys())
        span_days = max(1.0, (keys[-1] - keys[0]).total_seconds() / 86400.0)
        total_wh = self.forecast_wh_between(series, keys[0], keys[-1] + datetime.timedelta(minutes=30))
        avg_daily_kwh = round((total_wh / 1000.0) / span_days, 2)
        return avg_daily_kwh < threshold, avg_daily_kwh

    def forecast_daily_summary(
        self,
        series: dict[datetime.datetime, float],
        now_: datetime.datetime,
    ) -> dict[str, float]:
        today_start = datetime.datetime.combine(now_.date(), datetime.time.min)
        tom_start = today_start + datetime.timedelta(days=1)
        day3_start = tom_start + datetime.timedelta(days=1)
        today_kwh = round(self.forecast_wh_between(series, today_start, tom_start) / 1000.0, 2)
        remaining_today_kwh = round(self.forecast_wh_between(series, now_, tom_start) / 1000.0, 2)
        tomorrow_kwh = round(self.forecast_wh_between(series, tom_start, day3_start) / 1000.0, 2)
        _, avg_daily_kwh = self.is_winter_low_solar(series)
        return {
            "today_total_kwh": today_kwh,
            "today_remaining_kwh": remaining_today_kwh,
            "tomorrow_total_kwh": tomorrow_kwh,
            "avg_daily_kwh": avg_daily_kwh,
            "data_points": len(series),
        }

    # ---------- Baseload Profile ----------

    def load_or_build_baseload_profile(self) -> list[float]:
        today = datetime.date.today().isoformat()
        cache_file = self.cfg.data_file("baseload_profile.json")
        if cache_file.exists():
            try:
                with cache_file.open("r", encoding="utf-8") as f:
                    cached = json.load(f)
                if (
                    cached.get("date") == today
                    and isinstance(cached.get("hourly_w"), list)
                    and len(cached["hourly_w"]) == 24
                ):
                    return cached["hourly_w"]
            except (json.JSONDecodeError, OSError):
                pass

        hourly_samples: dict[int, list[float]] = {h: [] for h in range(24)}
        import_eid = self.cfg.sensors.get("grid_import", "")
        rows = self.ha.get_history(import_eid, days=7)
        for row in rows:
            val = safe_float(row.get("state"), None)
            ts = row.get("last_changed") or row.get("last_updated")
            if val is None or ts is None:
                continue
            if 50.0 <= val <= 3000.0:
                dt = parse_local_timestamp(ts)
                if dt is not None:
                    hourly_samples[dt.hour].append(val)

        profile: list[float] = []
        for h in range(24):
            if len(hourly_samples[h]) >= 4:
                s = sorted(hourly_samples[h])
                profile.append(round(s[len(s) // 2], 1))
            else:
                profile.append(DEFAULT_BASELOAD_HOURLY_W[h])

        try:
            with cache_file.open("w", encoding="utf-8") as f:
                json.dump({"date": today, "hourly_w": profile}, f)
        except OSError as exc:
            logger.warning("baseload cache write failed: %s", exc)
        return profile

    # ---------- Price Store & Resolution ----------

    def _load_price_store(self) -> dict[str, Any]:
        store: dict[str, Any] = {"last_poll": None, "buy": {}, "sell": {}, "source": {}}
        path = self.cfg.data_file("entsoe_price_store.json")
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    store["last_poll"] = loaded.get("last_poll")
                    store["buy"] = loaded.get("buy", {}) if isinstance(loaded.get("buy"), dict) else {}
                    store["sell"] = loaded.get("sell", {}) if isinstance(loaded.get("sell"), dict) else {}
                    store["source"] = loaded.get("source", {}) if isinstance(loaded.get("source"), dict) else {}
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("price store read failed: %s", exc)

        cutoff = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        for side in ("buy", "sell"):
            store[side] = {
                d: vals
                for d, vals in store[side].items()
                if d >= cutoff and isinstance(vals, list) and len(vals) == 24
            }
        store["source"] = {d: src for d, src in store["source"].items() if d >= cutoff}
        return store

    def _save_price_store(self, store: dict[str, Any]) -> None:
        path = self.cfg.data_file("entsoe_price_store.json")
        try:
            with path.open("w", encoding="utf-8") as f:
                json.dump(store, f)
        except OSError as exc:
            logger.warning("price store write failed: %s", exc)

    def resolve_price_entities(self) -> tuple[str, str]:
        buy_primary = self.cfg.prices.get("buy_price_entity", "")
        sell_primary = self.cfg.prices.get("sell_price_entity", "")
        np_buy_cfg = self.cfg.prices.get("nordpool_buy_entity", "")
        np_sell_cfg = self.cfg.prices.get("nordpool_sell_entity", "")

        def _has_list(data: dict[str, Any] | None) -> bool:
            if not data:
                return False
            attrs = data.get("attributes", {})
            for k in ("prices_today", "prices_tomorrow", "prices", "raw_today", "raw_tomorrow", "data"):
                val = attrs.get(k)
                if isinstance(val, list) and len(val) > 0:
                    return True
            return False

        buy_eid = buy_primary if _has_list(self.ha.get_state(buy_primary)) else None
        sell_eid = sell_primary if _has_list(self.ha.get_state(sell_primary)) else None

        if not buy_eid or not sell_eid:
            for item in self.ha.get_all_states():
                eid = item.get("entity_id", "")
                if not eid.startswith("sensor."):
                    continue
                if not any(tok in eid for tok in ("nextenergy", "entso")):
                    continue
                if not _has_list(item):
                    continue
                if not buy_eid and "buy" in eid:
                    buy_eid = eid
                if not sell_eid and "sell" in eid:
                    sell_eid = eid

        if not buy_eid and np_buy_cfg:
            np_buy = self.ha.get_state(np_buy_cfg)
            if np_buy and _parse_hourly_list(np_buy.get("attributes", {}).get("today")):
                buy_eid = np_buy_cfg

        if not sell_eid and np_sell_cfg:
            np_sell = self.ha.get_state(np_sell_cfg)
            if np_sell and _parse_hourly_list(np_sell.get("attributes", {}).get("today")):
                sell_eid = np_sell_cfg

        return buy_eid or np_buy_cfg or buy_primary, sell_eid or np_sell_cfg or sell_primary

    def _extract_complete_days_from_entity(self, entity_id: str) -> dict[str, list[float]]:
        data = self.ha.get_state(entity_id)
        if not data:
            return {}
        attrs = data.get("attributes", {})
        raw_entries: list[Any] = []
        for key in ("prices_today", "prices_tomorrow", "prices", "raw_today", "raw_tomorrow", "data"):
            entries = attrs.get(key)
            if isinstance(entries, list):
                raw_entries.extend(entries)

        seen_exact: set[tuple[datetime.datetime, float]] = set()
        day_buckets: dict[str, dict[int, list[float]]] = {}

        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            try:
                raw_ts = next(
                    (entry[k] for k in ("time", "start", "start_time", "datetime", "period_start") if k in entry),
                    None,
                )
                raw_val = next(
                    (entry[k] for k in ("price", "value", "val", "eur_kwh") if k in entry),
                    None,
                )
                if raw_ts is None or raw_val is None:
                    continue
                dt = parse_local_timestamp(raw_ts)
                if dt is None:
                    continue
                val = float(raw_val)
                exact_key = (dt, val)
                if exact_key in seen_exact:
                    continue
                seen_exact.add(exact_key)

                d_str = dt.date().isoformat()
                if d_str not in day_buckets:
                    day_buckets[d_str] = {h: [] for h in range(24)}
                day_buckets[d_str][dt.hour].append(val)
            except (ValueError, KeyError, TypeError):
                continue

        complete_days: dict[str, list[float]] = {}
        for d_str, buckets in day_buckets.items():
            if all(len(buckets[h]) > 0 for h in range(24)):
                complete_days[d_str] = [round(sum(buckets[h]) / len(buckets[h]), 5) for h in range(24)]
        return complete_days

    def _extract_nordpool_days(
        self,
        now_: datetime.datetime,
        store: dict[str, Any],
    ) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
        today_str = now_.date().isoformat()
        yesterday_str = (now_.date() - datetime.timedelta(days=1)).isoformat()
        tomorrow_str = (now_.date() + datetime.timedelta(days=1)).isoformat()

        buy_days: dict[str, list[float]] = {}
        sell_days: dict[str, list[float]] = {}

        np_buy_eid = self.cfg.prices.get("nordpool_buy_entity") or self.ha.find_entity(
            "sensor", include_all=("nextenergy", "buy", "price")
        )
        np_sell_eid = self.cfg.prices.get("nordpool_sell_entity") or self.ha.find_entity(
            "sensor", include_all=("nextenergy", "sell", "price")
        )

        buy_data = self.ha.get_state(np_buy_eid) if np_buy_eid else None
        sell_data = self.ha.get_state(np_sell_eid) if np_sell_eid else None

        invalid = ("unavailable", "unknown", "none", "")
        if (
            buy_data
            and sell_data
            and str(buy_data.get("state", "")).lower() not in invalid
            and str(sell_data.get("state", "")).lower() not in invalid
        ):
            b_attrs = buy_data.get("attributes", {})
            s_attrs = sell_data.get("attributes", {})
            b_today = _parse_hourly_list(b_attrs.get("today"))
            s_today = _parse_hourly_list(s_attrs.get("today"))

            past_grace = not (now_.hour == 0 and now_.minute < 5)
            not_stale = b_today != store.get("buy", {}).get(yesterday_str)
            if b_today and s_today and past_grace and not_stale:
                buy_days[today_str] = b_today
                sell_days[today_str] = s_today

            b_tv = str(b_attrs.get("tomorrow_valid", "")).lower() == "true"
            s_tv = str(s_attrs.get("tomorrow_valid", "")).lower() == "true"
            b_tom = _parse_hourly_list(b_attrs.get("tomorrow")) if b_tv else None
            s_tom = _parse_hourly_list(s_attrs.get("tomorrow")) if s_tv else None
            if b_tom and s_tom:
                buy_days[tomorrow_str] = b_tom
                sell_days[tomorrow_str] = s_tom
            return buy_days, sell_days

        raw_np_eid = self.cfg.prices.get("nordpool_raw_entity", "")
        raw_np = self.ha.get_state(raw_np_eid)
        if raw_np and str(raw_np.get("state", "")).lower() not in invalid:
            np_attrs = raw_np.get("attributes", {})
            addon = float(self.cfg.prices.get("nordpool_buy_addon_eur", 0.12286))

            def _convert(raw_arr: Any) -> tuple[list[float] | None, list[float] | None]:
                if not isinstance(raw_arr, list) or len(raw_arr) not in (24, 96):
                    return None, None
                step = len(raw_arr) // 24
                b_out, s_out = [], []
                for h in range(24):
                    chunk = [safe_float(x, None) for x in raw_arr[h * step : (h + 1) * step]]
                    if any(v is None for v in chunk):
                        return None, None
                    base = sum(chunk) / len(chunk)  # type: ignore[arg-type]
                    b_out.append(round(base + addon, 5))
                    s_val = (base * 1.5) if (6 <= h < 22 and base > 0.0) else (base - 0.01)
                    s_out.append(round(s_val, 5))
                return b_out, s_out

            past_grace = not (now_.hour == 0 and now_.minute < 5)
            b_today, s_today = _convert(np_attrs.get("today"))
            if b_today and s_today and past_grace and b_today != store.get("buy", {}).get(yesterday_str):
                buy_days[today_str] = b_today
                sell_days[today_str] = s_today

            if str(np_attrs.get("tomorrow_valid", "")).lower() == "true":
                b_tom, s_tom = _convert(np_attrs.get("tomorrow"))
                if b_tom and s_tom:
                    buy_days[tomorrow_str] = b_tom
                    sell_days[tomorrow_str] = s_tom

        return buy_days, sell_days

    def _extract_eupp_fallback_days(self) -> tuple[dict[str, list[float]], dict[str, list[float]]]:
        eupp_eid = self.cfg.prices.get("eupp_trend_entity", "")
        data = self.ha.get_state(eupp_eid)
        if not data:
            return {}, {}
        series = data.get("attributes", {}).get("series", [])
        if not isinstance(series, list):
            return {}, {}

        vat = float(self.cfg.prices.get("retail_vat_mult", 1.21))
        tax = float(self.cfg.prices.get("retail_tax_and_fee_eur", 0.12286))
        buy_buckets: dict[str, dict[int, list[float]]] = {}
        sell_buckets: dict[str, dict[int, list[float]]] = {}

        for row in series:
            if not isinstance(row, dict):
                continue
            ts = row.get("ts_local") or row.get("ts_utc")
            raw_mwh = row.get("price_eur_mwh")
            if ts is None or raw_mwh is None:
                continue
            dt = parse_local_timestamp(ts)
            epex = safe_float(raw_mwh, None)
            if dt is None or epex is None:
                continue
            if abs(epex) > 5.0:
                epex /= 1000.0
            buy_val = (epex * vat) + tax
            zonnebonus = (epex * 0.5) if (epex > 0.0 and 6 <= dt.hour < 22) else 0.0
            sell_val = epex + zonnebonus
            d_str = dt.date().isoformat()
            if d_str not in buy_buckets:
                buy_buckets[d_str] = {h: [] for h in range(24)}
                sell_buckets[d_str] = {h: [] for h in range(24)}
            buy_buckets[d_str][dt.hour].append(buy_val)
            sell_buckets[d_str][dt.hour].append(sell_val)

        buy_days, sell_days = {}, {}
        for d_str in buy_buckets:
            if all(len(buy_buckets[d_str][h]) > 0 for h in range(24)):
                buy_days[d_str] = [
                    round(sum(buy_buckets[d_str][h]) / len(buy_buckets[d_str][h]), 5) for h in range(24)
                ]
                sell_days[d_str] = [
                    round(sum(sell_buckets[d_str][h]) / len(sell_buckets[d_str][h]), 5) for h in range(24)
                ]
        return buy_days, sell_days

    @staticmethod
    def _upsert_price_days(
        store: dict[str, Any],
        buy_days: dict[str, list[float]],
        sell_days: dict[str, list[float]],
        source_name: str,
    ) -> None:
        new_rank = SOURCE_PRIORITY.get(source_name, 0)
        for d_str in set(buy_days.keys()) & set(sell_days.keys()):
            existing_rank = SOURCE_PRIORITY.get(store["source"].get(d_str, ""), 0)
            if new_rank > existing_rank:
                store["buy"][d_str] = buy_days[d_str]
                store["sell"][d_str] = sell_days[d_str]
                store["source"][d_str] = source_name

    def sync_price_store(self, now_: datetime.datetime | None = None) -> dict[str, Any]:
        if now_ is None:
            now_ = datetime.datetime.now()
        today_str = now_.date().isoformat()
        tomorrow_str = (now_.date() + datetime.timedelta(days=1)).isoformat()

        store = self._load_price_store()
        have_real_today = (
            today_str in store["buy"]
            and today_str in store["sell"]
            and store["source"].get(today_str) == "entsoe"
        )
        have_real_tomorrow = (
            tomorrow_str in store["buy"]
            and tomorrow_str in store["sell"]
            and store["source"].get(tomorrow_str) == "entsoe"
        )
        if have_real_today and have_real_tomorrow:
            return store

        if today_str in store["buy"] and today_str in store["sell"] and _is_midnight_freeze_window(now_):
            return store

        buy_entity = self.cfg.prices.get("buy_price_entity", "")
        sell_entity = self.cfg.prices.get("sell_price_entity", "")

        entsoe_buy = self._extract_complete_days_from_entity(buy_entity)
        entsoe_sell = self._extract_complete_days_from_entity(sell_entity)
        self._upsert_price_days(store, entsoe_buy, entsoe_sell, "entsoe")

        need_np_today = SOURCE_PRIORITY.get(store["source"].get(today_str, ""), 0) < SOURCE_PRIORITY["nordpool"]
        need_np_tomorrow = SOURCE_PRIORITY.get(store["source"].get(tomorrow_str, ""), 0) < SOURCE_PRIORITY["nordpool"]
        if need_np_today or need_np_tomorrow:
            np_buy, np_sell = self._extract_nordpool_days(now_, store)
            self._upsert_price_days(store, np_buy, np_sell, "nordpool")

        if today_str not in store["buy"] or today_str not in store["sell"] or (
            now_.hour >= 14 and (tomorrow_str not in store["buy"] or tomorrow_str not in store["sell"])
        ):
            fb_buy, fb_sell = self._extract_eupp_fallback_days()
            self._upsert_price_days(store, fb_buy, fb_sell, "eupp_fallback")

        should_poll = True
        if store.get("last_poll"):
            try:
                last_dt = datetime.datetime.fromisoformat(store["last_poll"])
                if (now_ - last_dt).total_seconds() < PRICE_POLL_INTERVAL_MINUTES * 60:
                    should_poll = False
            except (ValueError, TypeError):
                pass

        if should_poll:
            store["last_poll"] = now_.isoformat()
            still_missing_today = store["source"].get(today_str) != "entsoe"
            still_missing_tom = now_.hour >= 13 and now_.minute >= 30 and store["source"].get(tomorrow_str) != "entsoe"
            if (still_missing_today or still_missing_tom) and not self.ha.demo_mode:
                if buy_entity:
                    self.ha.call_service("homeassistant", "update_entity", {"entity_id": buy_entity}, dry_run=False, reason="refresh_prices")
                if sell_entity:
                    self.ha.call_service("homeassistant", "update_entity", {"entity_id": sell_entity}, dry_run=False, reason="refresh_prices")

        self._save_price_store(store)
        return store

    def get_today_tomorrow_prices(
        self,
        now_: datetime.datetime | None = None,
    ) -> tuple[list[float] | None, list[float] | None, list[float] | None, list[float] | None, dict[str, Any]]:
        if now_ is None:
            now_ = datetime.datetime.now()
        store = self.sync_price_store(now_)
        today_str = now_.date().isoformat()
        tom_str = (now_.date() + datetime.timedelta(days=1)).isoformat()
        return (
            store["buy"].get(today_str),
            store["buy"].get(tom_str),
            store["sell"].get(today_str),
            store["sell"].get(tom_str),
            store,
        )

    def get_real_buy_price_map(self, now_: datetime.datetime | None = None) -> dict[datetime.datetime, float]:
        store = self.sync_price_store(now_)
        price_map: dict[datetime.datetime, float] = {}
        for d_str, hourly in store.get("buy", {}).items():
            if not isinstance(hourly, list) or len(hourly) != 24:
                continue
            try:
                base_date = datetime.date.fromisoformat(d_str)
                for h, val in enumerate(hourly):
                    dt = datetime.datetime.combine(base_date, datetime.time(hour=h))
                    price_map[dt] = float(val)
            except (ValueError, TypeError):
                continue
        return price_map

    def current_prices_and_bracket(self, now_: datetime.datetime | None = None) -> dict[str, Any]:
        if now_ is None:
            now_ = datetime.datetime.now()
        buy_today, _, sell_today, _, store = self.get_today_tomorrow_prices(now_)
        today_str = now_.date().isoformat()
        source = store.get("source", {}).get(today_str, "unknown")

        if not buy_today or not sell_today:
            buy_eid, sell_eid = self.resolve_price_entities()
            b = self.ha.get_sensor_float(buy_eid, 0.25)
            s = self.ha.get_sensor_float(sell_eid, 0.05)
            return {
                "buy_price": round(b, 4),
                "sell_price": round(s, 4),
                "bracket": "average",
                "source": source,
            }

        b = buy_today[now_.hour]
        s = sell_today[now_.hour]
        avg_b = sum(buy_today) / 24.0
        if b < 0.0:
            bracket = "negative_buy"
        elif s < 0.0:
            bracket = "negative_sell"
        elif b <= avg_b * 0.85:
            bracket = "cheap"
        elif b >= avg_b * 1.15:
            bracket = "peak"
        else:
            bracket = "average"
        return {
            "buy_price": round(b, 4),
            "sell_price": round(s, 4),
            "day_avg_buy": round(avg_b, 4),
            "bracket": bracket,
            "source": source,
        }

    @staticmethod
    def build_day_plan(buy_hourly: list[float] | None, sell_hourly: list[float] | None) -> dict[str, Any] | None:
        if not buy_hourly or not sell_hourly or len(buy_hourly) != 24 or len(sell_hourly) != 24:
            return None
        return {
            "valid": True,
            "is_cloned": False,
            "buy_hourly": list(buy_hourly),
            "sell_hourly": list(sell_hourly),
            "day_avg_buy": round(sum(buy_hourly) / 24.0, 5),
            "day_avg_sell": round(sum(sell_hourly) / 24.0, 5),
            "min_buy": round(min(buy_hourly), 5),
            "max_buy": round(max(buy_hourly), 5),
            "max_sell": round(max(sell_hourly), 5),
        }

    def load_or_build_cache(self, now_: datetime.datetime | None = None) -> dict[str, Any]:
        if now_ is None:
            now_ = datetime.datetime.now()
        today = now_.date().isoformat()
        cache_path = self.cfg.data_file("solarbank_cache.json")
        cache: dict[str, Any] | None = None
        if cache_path.exists():
            try:
                with cache_path.open("r", encoding="utf-8") as f:
                    cache = json.load(f)
            except (json.JSONDecodeError, OSError):
                cache = None

        buy_today, buy_tom, sell_today, sell_tom, _ = self.get_today_tomorrow_prices(now_)

        if not cache or cache.get("schema") != CACHE_SCHEMA or cache.get("date") != today:
            cache = {
                "schema": CACHE_SCHEMA,
                "date": today,
                "today": self.build_day_plan(buy_today, sell_today) if buy_today and sell_today else None,
                "tomorrow": None,
            }

        if buy_today and sell_today:
            if (
                not cache.get("today")
                or not cache["today"].get("valid")
                or cache["today"].get("buy_hourly") != list(buy_today)
            ):
                cache["today"] = self.build_day_plan(buy_today, sell_today)

        if (cache.get("tomorrow") is None or cache["tomorrow"].get("is_cloned")) and buy_tom and sell_tom:
            real_tom = self.build_day_plan(buy_tom, sell_tom)
            if real_tom:
                real_tom["is_cloned"] = False
                cache["tomorrow"] = real_tom

        if cache.get("tomorrow") is None and cache.get("today"):
            cache["tomorrow"] = dict(cache["today"])
            cache["tomorrow"]["is_cloned"] = True

        if cache.get("tomorrow") and cache.get("today"):
            if cache["tomorrow"].get("buy_hourly") == cache["today"].get("buy_hourly"):
                cache["tomorrow"]["is_cloned"] = True

        try:
            with cache_path.open("w", encoding="utf-8") as f:
                json.dump(cache, f)
        except OSError as exc:
            logger.warning("cache write failed: %s", exc)
        return cache

    # ---------- EUPP Long-Range Trend & 29-Day Trough Stats ----------

    def fit_retail_offset(
        self,
        raw_wholesale_map: dict[datetime.datetime, float],
        real_buy_map: dict[datetime.datetime, float],
    ) -> float:
        vat = float(self.cfg.prices.get("retail_vat_mult", 1.21))
        default_offset = float(self.cfg.prices.get("retail_tax_and_fee_eur", 0.12286))
        offsets = [
            real_price - (raw_wholesale_map[dt] * vat)
            for dt, real_price in real_buy_map.items()
            if dt in raw_wholesale_map
        ]
        if len(offsets) >= 6:
            return sum(offsets) / len(offsets)
        return default_offset

    def get_eupp_trend_buy_sell(
        self,
        real_buy_map: dict[datetime.datetime, float] | None = None,
    ) -> tuple[dict[datetime.datetime, float], dict[datetime.datetime, float]]:
        """Return calibrated (buy_map, sell_map) across the 15-day EUPP forecast horizon."""
        if real_buy_map is None:
            real_buy_map = self.get_real_buy_price_map()

        api_key = str(self.cfg.prices.get("eupp_api_key", "") or "").strip()
        vat = float(self.cfg.prices.get("retail_vat_mult", 1.21))
        raw_prices: dict[datetime.datetime, float] = {}

        # 1. Try EUPP direct API + local cache if API key configured
        if api_key and not self.ha.demo_mode:
            eupp_cache = self.cfg.data_file("eupp_cache.json")
            if eupp_cache.exists():
                try:
                    with eupp_cache.open("r", encoding="utf-8") as f:
                        cached = json.load(f)
                    fetched = datetime.datetime.fromisoformat(cached["fetched_at"])
                    if (datetime.datetime.now() - fetched).total_seconds() < EUPP_CACHE_HOURS * 3600:
                        raw_prices = {
                            datetime.datetime.fromisoformat(k): float(v)
                            for k, v in cached["raw_prices"].items()
                        }
                except Exception:
                    raw_prices = {}

            if not raw_prices:
                area = str(self.cfg.prices.get("eupp_area", "NL"))
                try:
                    resp = requests.get(
                        f"{EUPP_BASE}/v1/forecasts/{area}/latest",
                        headers={"X-API-Key": api_key},
                        timeout=20,
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    rows = payload if isinstance(payload, list) else None
                    if rows is None and isinstance(payload, dict):
                        for k in ("forecast", "forecasts", "data", "prices", "values", "series"):
                            if isinstance(payload.get(k), list):
                                rows = payload[k]
                                break
                    for row in rows or []:
                        if not isinstance(row, dict):
                            continue
                        ts = next(
                            (row[k] for k in ("timestamp", "time", "datetime", "start", "start_time", "period_start", "hour") if k in row),
                            None,
                        )
                        val = next(
                            (row[k] for k in ("price", "value", "forecast", "price_eur_mwh", "eur_mwh", "price_eur_kwh") if k in row),
                            None,
                        )
                        dt = parse_local_timestamp(ts)
                        w = safe_float(val, None)
                        if dt is None or w is None:
                            continue
                        dt = dt.replace(minute=0, second=0, microsecond=0)
                        if abs(w) > 5.0:
                            w /= 1000.0
                        raw_prices[dt] = w
                    if raw_prices:
                        with eupp_cache.open("w", encoding="utf-8") as f:
                            json.dump(
                                {
                                    "fetched_at": datetime.datetime.now().isoformat(),
                                    "raw_prices": {k.isoformat(): v for k, v in raw_prices.items()},
                                },
                                f,
                            )
                except Exception as exc:
                    logger.warning("EUPP API fetch failed: %s", exc)

        # 2. Fallback to HA EUPP trend sensor
        if not raw_prices:
            eupp_eid = self.cfg.prices.get("eupp_trend_entity", "")
            data = self.ha.get_state(eupp_eid)
            if data:
                for row in data.get("attributes", {}).get("series", []) or []:
                    if not isinstance(row, dict):
                        continue
                    ts = row.get("ts_local") or row.get("ts_utc")
                    price = row.get("price_eur_mwh")
                    dt = parse_local_timestamp(ts)
                    w = safe_float(price, None)
                    if dt is None or w is None:
                        continue
                    dt = dt.replace(minute=0, second=0, microsecond=0)
                    if abs(w) > 5.0:
                        w /= 1000.0
                    raw_prices[dt] = w

        if not raw_prices:
            return {}, {}
        offset = self.fit_retail_offset(raw_prices, real_buy_map)
        buy_map: dict[datetime.datetime, float] = {}
        sell_map: dict[datetime.datetime, float] = {}
        for dt, w in raw_prices.items():
            buy_map[dt] = round((w * vat) + offset, 5)
            zonnebonus = (w * 0.5) if (w > 0.0 and 6 <= dt.hour < 22) else 0.0
            sell_map[dt] = round(w + zonnebonus, 5)
        return buy_map, sell_map

    def get_eupp_trend_prices(
        self,
        real_buy_map: dict[datetime.datetime, float] | None = None,
    ) -> dict[datetime.datetime, float]:
        buy_map, _ = self.get_eupp_trend_buy_sell(real_buy_map)
        return buy_map

    def load_historical_prices(self) -> list[float]:
        today = datetime.date.today().isoformat()
        cache_path = self.cfg.data_file("easee_price_stats.json")
        if cache_path.exists():
            try:
                with cache_path.open("r", encoding="utf-8") as f:
                    cached = json.load(f)
                if cached.get("date") == today and isinstance(cached.get("prices"), list):
                    return cached["prices"]
            except (json.JSONDecodeError, OSError):
                pass

        buy_eid, _ = self.resolve_price_entities()
        rows = self.ha.get_history(buy_eid, days=14)
        prices: list[float] = []
        for row in rows:
            val = safe_float(row.get("state"), None)
            if val is not None and -1.0 < val < 5.0:
                prices.append(round(val, 4))

        try:
            with cache_path.open("w", encoding="utf-8") as f:
                json.dump({"date": today, "prices": prices}, f)
        except OSError:
            pass
        return prices

    def compute_price_thresholds(
        self,
        trend: dict[datetime.datetime, float] | None = None,
        avail_slots: list[dict[str, Any]] | None = None,
    ) -> dict[str, float]:
        fallback_floor = float(self.cfg.prices.get("fallback_price_threshold", 0.13))
        p10_pct = float(self.cfg.prices.get("deep_trough_percentile", 0.10))
        p20_pct = float(self.cfg.prices.get("moderate_percentile", 0.20))

        combined = list(self.load_historical_prices())
        if trend:
            combined.extend(trend.values())
        if avail_slots:
            combined.extend(s["buy_price"] for s in avail_slots)

        if len(combined) >= 24:
            combined.sort()
            idx_10 = max(0, min(len(combined) - 1, int(len(combined) * p10_pct)))
            idx_20 = max(0, min(len(combined) - 1, int(len(combined) * p20_pct)))
            p10 = combined[idx_10]
            p20 = combined[idx_20]
            avg_p = sum(combined) / len(combined)
        else:
            p10 = fallback_floor
            p20 = fallback_floor
            avg_p = fallback_floor

        return {
            "p10": round(max(fallback_floor, p10), 4),
            "p20": round(max(fallback_floor, p20), 4),
            "avg": round(avg_p, 4),
            "sample_count": len(combined),
        }
