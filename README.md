# Home Energy Manager (HEMS) — Home Assistant App Repository

Custom Home Assistant App repository for **Home Energy Manager (HEMS)** (`ha_bms`), coordinating:

- **Home Battery (Anker SOLIX Solarbank)**: Dynamic-programming optimizer with auto-deduced capacity, empirical round-trip efficiency (`82.5%` baseline), and `06:00–22:00` Zonnebonus export support.
- **EV Smart Charging (Easee)**: Chronological departure-first scheduler, unlimited recurring departures, away-window lockouts, multi-week price trough charging, and solar surplus allocation.
- **Solar Inverter (Growatt)**: Negative-sell active power curtailment matching live local demand.
- **Ingress Web UI**: Live energy metrics, Car Departures manager, interactive 3-level zoom (`Current` / `7 Days` / `14 Days`) discrete step price chart, and entity diagnostics.

## Install in Home Assistant

1. Go to **Settings → Apps → App Store → ⋮ (top right) → Repositories**.
2. Add this repository URL:
   ```text
   https://github.com/RafyK/ha-bms
   ```
3. Refresh the App Store, open **Home Energy Manager (HEMS)**, and click **Install**.
4. See [ha_bms/README.md](ha_bms/README.md) for full configuration and dry-run testing instructions.
