<img src="assets/icon.svg" width="64" height="64" alt="StarPilot Home Assistant">

# StarPilot for Home Assistant

A custom Home Assistant integration (HACS / HA Marketplace ready) for **[StarPilot](https://github.com/StarPilotHQ/StarPilot)** running on comma.ai hardware (comma 3, 3X, and comma four).

Connects directly to StarPilot's built-in **Galaxy** server—**no extra software on your comma device, no comma.ai cloud dependency, and no 90-day JWT rotation**.

---

## Highlights

- **Zero setup on your comma device**: Uses StarPilot's built-in **Firestar Link (`galaxy.firestar.link`)** by default—no static IP, no Tailscale, and no SSH required. Also supports **Local LAN (`galaxy.local` via mDNS)**, **Tailscale IPv4**, and an optional **primary + fallback** connection pair.
- **Built for both ignition-only and comma-power setups**:
  - **Without comma power**: Clean offline handling (no noisy log spam), `RestoreEntity` state persistence so your driving stats, last drive, storage, GPS pin, and version stay visible 24/7 while the car is off.
  - **With comma power**: Configurable **parked polling policy** (*Battery-safe heartbeat*, *Pause polling while parked*, or *Normal*), automatic **low-12V battery backoff protection**, Sentry Mode alerts/photos, and strictly **on-demand parked camera snapshots** (zero background camera polling).
- **Safety-first boundary**: Never mutates driving behavior or vehicle control toggles. Read-only telemetry plus safe non-driving actions only (check/install parked updates, push/clear navigation destinations, toggle Sentry Mode alerts, manual refresh).
- **Multi-device ready**: Add one config entry per car.

---

## Entities Created

### Driving Insights & Habits (`/api/device/state`, `/api/drives/stats`)
- `binary_sensor.<car>_online`, `binary_sensor.<car>_driving`
- `sensor.<car>_vehicle_state` (`driving`, `standby`, `parked`, `offline`), `sensor.<car>_active_connection`, `sensor.<car>_last_seen`
- **All-Time**: `total_distance`, `total_duration`, `total_drives`, `total_engaged_percent`, `total_aol_percent` *(with `personal_records` & per-model breakdown attributes)*
- **Weekly**: `week_distance`, `week_duration`, `week_drives`, `week_engaged_percent`, `week_aol_percent`
- **Last Drive**: `last_drive_distance`, `last_drive_duration`, `last_drive_engaged_percent`, `last_drive_aol_percent`, `last_drive_distracted`, `last_drive_unresponsive`, `last_drive_model`

### Device & Vehicle Health + Updates (`/api/system/summary`, `/api/software/status`, `/api/models/status`, `/api/maps/status`, `/api/crash-reports`)
- `sensor.<car>_battery_voltage`, `cpu_temp`, `gpu_temp`, `hotspot_temp`, `cpu_percent`, `memory_percent`
- `sensor.<car>_storage_used_percent`, `recording_storage_used_percent` (comma 3 SSD)
- `sensor.<car>_active_model`, `software_branch`, `crash_report_count`, `map_status`
- `update.<car>_starpilot_software` *(supports parked install & progress)* and `update.<car>_agnos_os`
- `binary_sensor.<car>_update_available`, `low_voltage_backoff`, `parked_polling_paused`
- `button.<car>_refresh_now`, `button.<car>_check_for_updates`

### GPS & Navigation Automations (`/api/navigation/status`, `/api/navigation/action`)
- `device_tracker.<car>_location` *(live GPS over Firestar Link/LAN/Tailscale, persists parked pin while offline)*
- `sensor.<car>_navigation_status`, `sensor.<car>_navigation_destination`
- `button.<car>_clear_navigation_destination`
- Services: `starpilot.send_destination`, `starpilot.clear_destination`, `starpilot.check_updates`, `starpilot.refresh`

### Sentry Mode & On-Demand Parked Cameras (`/api/sentry/*`, `/api/cameras/snapshot`)
- `sensor.<car>_sentry_event_count`, `sensor.<car>_latest_sentry_event`
- `image.<car>_latest_sentry_photo` *(fetches and caches the newest Sentry event JPEG)*
- `switch.<car>_sentry_motion_alerts`, `switch.<car>_sentry_battery_alerts`
- `camera.<car>_wide_road_camera_parked_snapshot` *(plus optional disabled-by-default `narrow` and `cabin` snapshot cameras — strictly on-demand, parked-only, skipped during low-voltage backoff)*

---

## Installation

### Via HACS / Home Assistant Marketplace
1. Open **HACS** (or **Settings → Marketplace** in HA 2026.11+).
2. Add this repository URL as a custom **Integration** repository.
3. Download **StarPilot** and restart Home Assistant.
4. Go to **Settings → Devices & Services → Add Integration** and search for **StarPilot**.

### Connection Setup
1. **Firestar Link (Recommended)**:
   - Open Galaxy on your comma device or phone and copy your `https://galaxy.firestar.link/<16-char-slug>` URL (or just the 16-character slug).
   - Enter the URL/slug and your Galaxy password.
2. **Local LAN (`galaxy.local` / IP)**:
   - Works automatically via mDNS discovery on home Wi-Fi (`galaxy.local`, port `8082`). Password is optional if not enabled in Galaxy.
3. **Tailscale IPv4**:
   - Enter your comma device's literal Tailscale IPv4 address (`100.x.y.z`, port `8082`) and your Galaxy password (required by StarPilot for non-LAN subnets).
4. **Optional Fallback**:
   - Any primary mode can optionally configure a secondary fallback (e.g., Local LAN primary + Firestar Link fallback).

---

## Battery-Safe Polling Options

Open **Configure** on your StarPilot integration entry to customize:
- **Active / driving poll interval** (default `30s`) & **heavy stats/updates interval** (default `300s`)
- **Parked polling policy**:
  - `Battery-safe heartbeat` *(default)*: polls 12V battery + optional Sentry events at the parked interval after one post-drive sync.
  - `Pause polling while parked`: performs one post-drive sync when parked, then sends only a minimal `/api/device/state` heartbeat (or press **Refresh now** anytime).
  - `Normal full polling`: polls all endpoints while parked.
- **Low 12V battery backoff threshold** (default `12.0V`): automatically throttles non-essential parked polling and skips parked camera snapshots whenever 12V drops below the threshold.

---

## Ready-Made Blueprints & Sample Dashboard

- **Automation Blueprints** (copy into `/config/blueprints/automation/starpilot/`):
  - [`post_drive_summary.yaml`](blueprints/automation/starpilot/post_drive_summary.yaml) — Mobile summary of distance, engagement %, AOL %, distracted count, and model after each drive.
  - [`sentry_alarm_alert.yaml`](blueprints/automation/starpilot/sentry_alarm_alert.yaml) — Sentry alert notification with attached photo + optional driveway light action.
  - [`low_battery_alert.yaml`](blueprints/automation/starpilot/low_battery_alert.yaml) — 12V battery low-voltage alert.
  - [`update_available_alert.yaml`](blueprints/automation/starpilot/update_available_alert.yaml) — StarPilot / AGNOS update alert.
- **Sample Dashboard**: [`dashboards/starpilot_dashboard.yaml`](dashboards/starpilot_dashboard.yaml)

---

## Live-Testing Checklist (First Run on Your Car + HA)

1. Copy `custom_components/starpilot` into `/config/custom_components/starpilot` (or install via HACS) and restart Home Assistant.
2. Add **StarPilot → Firestar Link** while your comma device is powered on and connected (e.g., parked on Wi-Fi or driving on hotspot).
3. Verify `binary_sensor.<car>_online` turns `on`, `sensor.<car>_vehicle_state` matches your car (`driving`/`standby`/`parked`), and driving stats populate.
4. Turn the car off and confirm `binary_sensor.<car>_online` switches to `off` cleanly with no error spam while `total_distance` and `last_drive_*` retain their values.
5. Test `starpilot.send_destination` from **Developer Tools → Actions** while the device is awake and verify the destination appears in StarPilot navigation.
6. *(Optional, comma power)* Verify `Options → Parked polling policy` and test an on-demand snapshot from `camera.<car>_wide_road_camera_parked_snapshot` while parked.

---

## Development & Tests

```bash
pip install -r requirements_test.txt
pytest -v
```
