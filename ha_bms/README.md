# Home Energy Manager (HEMS) — Local Home Assistant App

Unified Home Energy Management System packaged as a native **Home Assistant App** (formerly Add-on) with Ingress Web UI, configurable sensors/forecasts/prices, live telemetry metrics, and built-in Car Departure management.

## What This App Does

1. **Home Battery Optimizer (Anker SOLIX Solarbank)**
   - Dynamic-programming scheduler across today + confirmed tomorrow prices using 100 Wh bins.
   - Prioritizes daytime solar surplus and preventive evening peak-shaving discharge.
   - Respects saldering tax offset, Zonnebonus, battery wear cost, and live solar surplus fallback.
2. **Departure-Aware EV Smart Charging (Easee)**
   - Built-in **Car Departures** manager (unlimited trips, Daily/Weekly recurrence, away-window lockout, and one-click migration from your existing `Card.yaml` input helpers).
   - Calculates per-trip energy demand (with reserve range), schedules charging in the cheapest confirmed Day-Ahead hours, or defers to cheaper future windows using 15-day EU Power Prices trend data.
   - Receives only leftover solar surplus after home battery allocation and pauses non-urgent charging while the home battery is discharging.
3. **Solar Inverter Curtailment (Growatt)**
   - Curtails active power rate (%) during negative sell-price hours to match true local demand (`inverter + grid_import - grid_export`) and restores 100% outside negative-sell hours.
4. **Ingress Web UI & Published Home Assistant Sensors**
   - Pin directly to your Home Assistant sidebar (**Energy Manager**).
   - Displays live power flow, prices, forecasts, battery & EV metrics, departure impact cards, an interactive hourly chart + schedule table, and entity diagnostics.
   - Automatically publishes `sensor.hems_orchestrator`, `sensor.hems_solarbank`, `sensor.hems_easee`, and `sensor.hems_growatt` to Home Assistant.

## Installing Locally in Home Assistant OS

1. Copy the entire `ha_bms` folder into your Home Assistant `/addons/` directory so the path is:
   ```text
   /addons/ha_bms/config.yaml
   ```
   *(You can use the Samba Share app, SSH/Terminal, or Studio Code Server in HA.)*
2. In Home Assistant, go to **Settings → Apps → App Store**.
3. Click the **⋮** menu (top right) → **Check for updates** (or reload).
4. Scroll to **Local apps** and select **Home Energy Manager (HEMS)** → click **Install**.
5. Open the **Configuration** tab and verify your entity IDs under:
   - **Sensors & Entities** (P1 meter, battery, EV, inverter — blank fields auto-discover)
   - **Solar Forecasts** (Solcast sensors)
   - **Electricity Prices** (ENTSO-E / NextEnergy, Nordpool fallbacks, EUPP trend)
   - **Battery / EV Charger / Inverter** tuning parameters
6. Keep **`general.dry_run: true`** for your first test run so you can verify all resolved sensors, prices, forecasts, schedules, and planned hardware commands without touching your devices.
7. Click **Start**, toggle **Show in sidebar** on, and open **Energy Manager**.
8. Once everything looks right in **Diagnostics** and the schedule table, disable **Dry-Run Safe Mode** (either in the Web UI or in the App Configuration) and disable your old `command_line` sensor / `orchestrator_precision_timer` automation so only this App controls your devices.

## Optional Lovelace Summary Card

Because the App publishes `sensor.hems_*` entities to Home Assistant, you can also keep a compact summary card on any Lovelace dashboard:

```yaml
type: entities
title: Home Energy Manager
entities:
  - entity: sensor.hems_orchestrator
    name: Solar Surplus Pool
  - entity: sensor.hems_solarbank
    name: Solarbank Status
  - entity: sensor.hems_easee
    name: EV Smart Charging
  - entity: sensor.hems_growatt
    name: Growatt Active Power Limit
```

## Running Standalone for Local Dev / Demo

You can also run the app outside Home Assistant with Docker or Python:

```bash
# Synthetic demo mode (no HA required)
HEMS_DEMO_MODE=1 uvicorn app.main:app --port 8099

# Connect to a remote Home Assistant instance
HA_URL="http://homeassistant.local:8123" HA_TOKEN="YOUR_LONG_LIVED_TOKEN" uvicorn app.main:app --port 8099
```
