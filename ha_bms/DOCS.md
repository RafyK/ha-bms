# Home Energy Manager (HEMS)

## Configuration Overview

All inputs are configured directly in this App's **Configuration** tab:

- **General**: Run interval (default 300s aligned to `:00 / :05 / :10`), `dry_run` safety toggle, default saldering flag, and HA sensor publishing.
- **Sensors & Entities**: P1 grid import/export sensors, per-phase export sensors, optional overrides for Anker SOLIX Solarbank and Growatt inverter entities (leave empty to auto-discover), and Easee / EV sensors.
- **Solar Forecasts**: List of Solcast (or compatible) forecast entities (`detailedForecast`, `detailedHourly`, `forecast`, or `watts` attributes) and winter low-solar threshold (`kWh/day`).
- **Electricity Prices**: Primary ENTSO-E / NextEnergy buy & sell sensors, Nordpool fallback sensors, 15-day EU Power Prices (`eupp_trend_entity` or optional API key), VAT/tax calibration, and P10/P20 trough percentiles.
- **Home Battery / EV Charger / Inverter**: Capacities, efficiency, power/amp limits, SoC targets, reserve range, and urgent departure window.

## Managing Car Departures

Open the **Energy Manager** Web UI from the sidebar (or click **Open Web UI**):

- Add unlimited departures with **Trip Label**, **When**, **Distance (km)**, **Duration (hours away)**, and **Repeat (`None` / `Daily` / `Weekly`)**.
- Click **Import HA Helpers** to migrate active slots from legacy `input_boolean.departure_1..5_active` helpers.
- Every departure card shows energy required (including reserve range), projected SoC at departure, planned charging kWh & estimated grid cost, and whether charging was deferred to a cheaper future EUPP window.
- Every add/edit/remove immediately recalculates the EV charging plan.

## Safe Testing Workflow

1. Start with **`dry_run: true`** (the default).
2. Open **Diagnostics** at the bottom of the Web UI to verify every configured/auto-discovered sensor is green (`OK`) and inspect the exact service calls logged under **Last Tick Service Actions**.
3. Turn off **Dry-Run Safe Mode** once verified, and pause any legacy scripts/automations that previously controlled the same devices.
