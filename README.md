<img src="https://raw.githubusercontent.com/rapmarz16/starpilot-homeassistant/master/assets/icon.svg" width="64" height="64" alt="StarPilot Home Assistant (Unofficial)">

# StarPilot for Home Assistant (Unofficial)

> **Unofficial community integration** — not affiliated with, endorsed by, or maintained by StarPilotHQ or comma.ai. The StarPilot name, Galaxy branding, and logo assets belong to their respective owners and are excluded from this repository's MIT License (see [`NOTICE`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/NOTICE) and [`LICENSE`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/LICENSE)).

An unofficial custom Home Assistant integration (HACS / HA Marketplace ready) for **[StarPilot](https://github.com/StarPilotHQ/StarPilot)** running on comma.ai hardware (comma 3, 3X, and comma four).

Connects directly to **[StarPilot](https://github.com/StarPilotHQ/StarPilot)** via its native **ZeroG** extension (recommended — instant push telemetry with zero Firestar Link polling) or directly to StarPilot's built-in **Galaxy** server (**Firestar Link**, **Local LAN**, or **Tailscale**) — **no comma.ai cloud dependency and no 90-day JWT rotation**.

<p align="center">
  <img src="https://raw.githubusercontent.com/rapmarz16/starpilot-homeassistant/master/assets/dashboard_preview.png" alt="StarPilot for Home Assistant — Built-in Galaxy Dashboard" width="100%">
</p>

---

## Requirements

- **Home Assistant `2025.12.0` or newer** (local integration brand icons display automatically on **HA `2026.3+`**)
- A comma device running **StarPilot** with **ZeroG** (recommended) or **Galaxy** enabled (**Firestar Link**, **Local LAN**, or **Tailscale IPv4**)

---

## Highlights

- **Native ZeroG Push Module (Recommended — StarPilot `testing`)**: Install **Home Assistant Bridge** directly inside **Galaxy → ZeroG** from this exact same repository (`rapmarz16/starpilot-homeassistant`) for instant push updates on drive start, park, GPS, and local Galaxy stats — with **zero Firestar Link polling**, automatic **Nabu Casa Cloudhook** support, and private on-device secret storage. *(ZeroG is currently on StarPilot `testing`; `stable` users can use Firestar Link, Local LAN, or Tailscale and switch to ZeroG anytime via **Reconfigure**.)*
- **Direct Galaxy Polling Also Supported**: Prefer zero extra software on your comma? Connect directly via **Firestar Link (`galaxy.firestar.link`)**, **Local LAN (`galaxy.local` or private RFC1918 IP)**, or **Tailscale IPv4 (`100.64.0.0/10`)** — or pair ZeroG push with an optional direct fallback for instant parked camera snapshots and on-demand commands.
- **Built for both ignition-only and comma-power setups**:
  - **Without comma power**: Clean offline handling (no noisy log spam), `RestoreSensor`/`RestoreEntity` persistence for both values and attributes so driving stats, last drive, storage, GPS pin, and version stay visible 24/7 while the car is off.
  - **With comma power**: Configurable **parked polling policy** (*Battery-safe heartbeat*, *Pause polling while parked* with slow 30-min 12V safety checks, or *Normal*), automatic **low-12V battery backoff protection**, Sentry Mode alerts/photos, and **cached parked snapshots** that only capture when you explicitly press the capture button or call `starpilot.capture_snapshot` (an open dashboard will never wake the camera).
- **Safety-first boundary**: Never mutates driving behavior or vehicle control toggles. Read-only telemetry plus safe non-driving actions only (check, download, and install parked updates, push/clear navigation destinations, toggle Sentry Mode alerts, explicit parked camera snapshot, manual refresh).
- **Zero-config editable StarPilot Galaxy Dashboard, Drop-in Summary Card & Theme**: Automatically creates an editable **StarPilot** dashboard in your Home Assistant sidebar (pre-wired to each car's real entities—no YAML copy-paste or entity renaming), registers a drop-in **`custom:starpilot-card`** summary tile for your main Home dashboard, and registers the built-in **StarPilot Galaxy**-inspired dark/light theme. Any edits you make in the UI are saved in Home Assistant storage and **never overwritten** when you update StarPilot via HACS.
- **Passive LAN Discovery (mDNS)**: On StarPilot `testing`, Home Assistant automatically discovers your comma on home Wi-Fi (`_sp-galaxy._tcp.local.`) and pre-fills its LAN address for ZeroG (with optional LAN fallback + local Galaxy link) or Local LAN setup.
- **Multi-device ready**: Add one config entry per car with isolated per-car HTTP sessions.

---

## Entities Created

### Driving Insights & Habits (`/api/device/state`, `/api/drives/stats`)
- `binary_sensor.<car>_online`, `binary_sensor.<car>_driving`, `event.<car>_drive` *(fires `finished` in HA Logbook + `starpilot_drive_finished` bus event on each newly analyzed drive)*
- `sensor.<car>_vehicle_state` (`driving`, `standby`, `parked`, `offline`, `unknown`), `sensor.<car>_active_connection`, `sensor.<car>_last_seen` *(disabled by default to minimize recorder writes)*
- **All-Time**: `total_distance`, `total_drive_time`, `total_drives`, `all_time_engagement`, `all_time_always_on_lateral` *(with `personal_records` & per-model breakdown attributes)*
- **Weekly**: `weekly_distance`, `weekly_drive_time`, `weekly_drives`, `weekly_engagement`, `weekly_always_on_lateral`
- **Last Drive**: `last_drive_distance`, `last_drive_duration`, `last_drive_engagement`, `last_drive_always_on_lateral`, `last_drive_distracted_moments`, `last_drive_unresponsive_moments`, `last_drive_model`

### Device & Vehicle Health + Updates (`/api/system/summary`, `/api/software/status`, `/api/models/status`, `/api/maps/status`, `/api/crash-reports`)
- `sensor.<car>_car_battery_voltage`, `cpu_temperature`, `gpu_temperature`, `hotspot_temperature` *(disabled by default)*, `cpu_usage`, `memory_usage`
- `sensor.<car>_internal_storage_used`, `recording_ssd_used` *(comma 3 SSD, disabled by default)*
- `sensor.<car>_active_driving_model`, `software_branch`, `updater_status` *(live updater feedback + `last_checked` / `detail` attributes)*, `crash_reports`, `map_status`
- `update.<car>_starpilot_software` *(one-click download/install while parked and 12V is healthy)* and `update.<car>_agnos_os` *(read-only informational entity)*
- `binary_sensor.<car>_update_available`, `needs_attention` *(hysteresis-filtered sustained overheating, parked low-12V, or low-storage alerts)*, `low_voltage_battery_protection`, `parked_polling_paused`, `cached_parked_snapshot_available`
- `button.<car>_refresh_now`, `button.<car>_check_for_updates`, `button.<car>_check_and_update` *(auto-refreshes updater status after pressing)*

### GPS & Navigation Automations (`/api/navigation/status`, `/api/navigation/action`)
- `device_tracker.<car>_location` *(live GPS over Firestar Link/LAN/Tailscale, persists parked pin while offline)*
- `sensor.<car>_navigation_status`, `sensor.<car>_navigation_destination`, `sensor.<car>_eta_home`, `binary_sensor.<car>_arriving` *(tracks ETA to `zone.home` from active navigation or closing GPS trend)*
- `text.<car>_send_destination` *(inline address/place search box right on the dashboard — accepts HA zones like `zone.work`, `lat, lon`, or free-text queries via configurable OpenStreetMap Nominatim lookup, and clears when emptied)*
- `button.<car>_clear_navigation_destination`
- Services: `starpilot.send_destination` *(accepts a Home Assistant `zone`, an address/place `query`, or explicit lat/lon)*, `starpilot.clear_destination`, `starpilot.check_updates`, `starpilot.refresh`, `starpilot.capture_snapshot`, `starpilot.rebuild_dashboard` *(admin only)*

### Sentry Mode & Explicit Parked Cameras (`/api/sentry/*`, `/api/cameras/snapshot`)
- `sensor.<car>_sentry_events`, `sensor.<car>_latest_sentry_event`
- `image.<car>_latest_sentry_photo` *(fetches and caches the newest Sentry event JPEG while online so it stays viewable offline)*
- `switch.<car>_sentry_motion_alerts`, `switch.<car>_sentry_battery_alerts`
- `button.<car>_capture_parked_wide_snapshot` + `camera.<car>_wide_road_camera_cached_parked_snapshot` *(plus optional disabled-by-default `narrow` and `cabin` cached snapshot cameras — never wakes the camera on dashboard view; rate-limited to 60s and blocked when driving, stale voltage, or low 12V)*
- **Sentry polling cadence note**: In direct polling mode, Sentry events are polled on the parked interval (default `10 min`, or `30+ min` during low-12V backoff) and paused when parked polling mode is set to **Pause**. In ZeroG push mode, Sentry events sync on drive transitions, manual sync, and hourly parked checks (to stay well within comma Prime's 1 MiB/day ZeroG service budget). They are not push-based real-time alerts.

---

## Installation

<!-- ha-marketplace:exclude-start -->
### Via HACS / Home Assistant Marketplace

[![Open in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rapmarz16&repository=starpilot-homeassistant&category=integration)

1. Click the badge above to open the repository in HACS or Home Assistant Marketplace. Confirm adding it as a custom integration if prompted.
2. Download **StarPilot (Unofficial)**.

**Manual alternative:** Open **HACS** (or **Settings → Marketplace** in HA 2026.11+) and add `https://github.com/rapmarz16/starpilot-homeassistant` as a custom **Integration** repository, then download it.
<!-- ha-marketplace:exclude-end -->

### Choosing a Connection Method

Not sure which connection option fits your network? Start with this quick decision guide:

- **Have Nabu Casa Cloud, Tailscale (on both HA and comma), or public HTTPS for HA — and on StarPilot `testing`?**
  - Pick **ZeroG Push** *(recommended)* for instant drive/park updates with zero Firestar Link polling.
  - Want **parked camera snapshots, Sentry JPEG photos, and instant remote commands** too? Pair ZeroG with a fallback (**ZeroG + Local LAN / Tailscale / Firestar Link**).
- **Home Assistant is local-only** *(no Nabu Casa, no Tailscale, no public HTTPS)* **and you want live tracking away from home — or you're on StarPilot `stable`?**
  - Pick **Firestar Link**. Home Assistant initiates outbound HTTPS to `galaxy.firestar.link`, so HA never needs to be exposed externally. *(Trade-off: polling instead of instant ZeroG push, no Galaxy Home status card, and routine polls traverse Firestar's relay.)*
- **Both HA and your comma share a Tailscale tailnet (no ZeroG / on StarPilot `stable`)?**
  - Pick **Tailscale IPv4** for private, WireGuard-encrypted direct polling from anywhere without touching Firestar's relay.
- **Only want updates at home in the driveway/garage (100% local, zero cloud)?**
  - Pick **Local LAN** (or **ZeroG Push** pointed at your local HA LAN IP — silent while away, syncs automatically once the car reconnects to home Wi-Fi).

#### Method Comparison & Trade-Offs

| Criteria | ZeroG Push (Pure) | ZeroG + Fallback (Hybrid) | Firestar Link (Polling) | Tailscale IPv4 (Polling) | Local LAN (Polling) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **StarPilot branch** | `testing` (ZeroG) | `testing` (ZeroG) | Any (`stable` / `testing`) | Any (`stable` / `testing`) | Any (`stable` / `testing`) |
| **HA must be reachable by comma?** | **Yes** — via Nabu Casa Cloudhook, shared Tailscale tailnet, public HTTPS, or home LAN (driveway only) | **Yes** (same as Pure ZeroG) | **No** — HA polls outbound; works behind any private LAN/NAT | **No** — HA polls outbound over your shared Tailnet | **No** — home Wi-Fi subnet only |
| **Works away from home (cellular)?** | Yes *(with Nabu Casa, Tailscale, or public HTTPS)* | Yes *(with Nabu Casa, Tailscale, or public HTTPS)* | **Yes, out of the box** | **Yes** *(over Tailscale)* | **No** *(home Wi-Fi only)* |
| **Where setup happens** | HA **+** direct local Galaxy connection *(StarPilot blocks ZeroG installs over `firestar.link`)* | HA **+** direct local Galaxy connection | **HA only** *(nothing to install on comma)* | **HA only** *(comma + HA on same Tailnet)* | **HA only** *(same home Wi-Fi)* |
| **How updates arrive** | **Instant push** (~1–2s on drive start/park + periodic heartbeat) | **Instant push** (~1–2s); fallback idle while pushes are fresh | **HA polls** (`30s` driving / `10m` parked default) | **HA polls** (`30s` driving / `10m` parked default) | **HA polls** while on home Wi-Fi |
| **Load on Firestar Link relay** | **Zero** | **Near-zero** *(only on-demand snapshots/commands if using Firestar fallback)* | Every poll & command | **Zero** | **Zero** |
| **HA → comma actions** *(nav, Sentry toggles, updates)* | **Queued** until next check-in (`≤30s` driving, `≤15m` parked) or manual Sync | **Immediate** when fallback reachable; auto-queues via ZeroG otherwise | **Immediate** | **Immediate** | **Immediate** *(when on home Wi-Fi)* |
| **Parked camera snapshots & Sentry JPEG photos** | Not included *(counts/metadata only — stays under Prime's 1 MiB/day ZeroG meter)* | **Full support** | **Full support** | **Full support** | **Full support** |
| **12V battery & Prime data impact** | **Lowest** (~630 KiB/day parked via native heartbeats + hourly local Galaxy check) | **Lowest** *(same as Pure ZeroG unless capturing snapshots)* | Light *(battery-safe / pause mode + low-12V backoff)* | Light *(battery-safe / pause mode + low-12V backoff)* | Light *(home Wi-Fi only)* |
| **Galaxy Home status card & Sync button** | **Yes** | **Yes** | No | No | No |

> **Switching later is painless:** You can start with Firestar Link or Local LAN today and switch to ZeroG (or add/remove a fallback) anytime via **Settings → Devices & Services → StarPilot → ⋮ → Reconfigure** without losing your entities or history.

---

### Connection Setup
After installing, restart Home Assistant. If your comma is awake on the same home Wi-Fi (StarPilot `testing`), Home Assistant automatically discovers it under **Settings → Devices & Services** with its LAN address pre-filled for ZeroG or Local LAN; otherwise click **Add Integration** and search for **StarPilot**.

1. **ZeroG Module (Recommended — Real-Time Push, StarPilot `testing`)**:
   - *Prerequisite:* Your comma must be able to reach your Home Assistant webhook URL — either via **Nabu Casa Cloud** (auto-generated HTTPS Cloudhook, no open router ports), a **shared Tailscale tailnet** (`http://100.x.x.x:8123/...`), a **public HTTPS reverse proxy / tunnel**, or **local home LAN** (for home Wi-Fi sync only). If HA isn't reachable remotely and you want away-from-home tracking, use **Firestar Link** below.
   - *Note:* ZeroG is currently available on StarPilot **`testing`**. If you're on StarPilot **`stable`**, use Firestar Link, Local LAN, or Tailscale below.
   - Choose **ZeroG Module (Real-time push, StarPilot testing) — Recommended** in Home Assistant, copy the generated **Webhook URL**, and click **Submit** first so Home Assistant activates the webhook. *(You can view your Webhook URL anytime later via **Reconfigure → ZeroG**.)*
   - Open your comma's **Galaxy** web UI over a **direct local connection** (same Wi-Fi, hotspot, or direct Tailscale IP — *not* `Remote · firestar.link`, as StarPilot intentionally blocks ZeroG module installs and secret edits over the remote relay). Go to **ZeroG → Sources → Add Source** and enter `rapmarz16/starpilot-homeassistant`.
   - Install & enable **Home Assistant Bridge**, then open **ZeroG → Installed → Home Assistant Bridge → Settings** and paste your **Home Assistant Webhook URL** (stored privately on your comma; HTTPS is required outside local/Tailscale networks; loopback Galaxy authenticates automatically on most setups). Tap **Sync to Home Assistant** on the Galaxy Home page to verify `Connected · just now`.
   - *Optional:* Pair ZeroG with a direct fallback (**Local LAN**, **Tailscale**, or **Firestar Link**) if you also want instant parked camera snapshots, Sentry JPEG photos, and immediate on-demand commands between check-ins. In **ZeroG → Settings**, parked OTA software installs are off by default (`Allow Parked Software Updates from HA`) — both ZeroG and hybrid fallback honor this opt-in toggle. Routine parked heartbeats send lightweight native telemetry (default every `15 min`) with hourly local Galaxy 12V/Sentry snapshots so 24/7 parked devices stay well within comma Prime's 1 MiB/day ZeroG service budget.
2. **Firestar Link (`galaxy.firestar.link`)**:
   - Best if your Home Assistant is local-only (no Nabu Casa / Tailscale / public HTTPS) and you still want away-from-home telemetry, or if you're on StarPilot `stable`.
   - The URL field is pre-filled with `https://galaxy.firestar.link/`. Append your 16-character Galaxy slug (or paste your full Firestar Link URL or bare 16-character slug) and enter your Galaxy password.
3. **Local LAN (`galaxy.local` or private RFC1918 LAN IP)**:
   - Enter `galaxy.local` or your comma's private LAN IPv4 address (`10.x.x.x`, `172.16–31.x.x`, `192.168.x.x`) on port `8082`. Password is optional if not enabled in Galaxy. *(Note: Local LAN connects over unencrypted HTTP on your home network.)*
4. **Tailscale IPv4**:
   - Enter your comma device's literal Tailscale IPv4 address in `100.64.0.0/10` (port `8082`) and your Galaxy password (required by StarPilot for non-LAN subnets).
5. **Optional Fallback**:
   - Any primary mode can optionally configure a secondary fallback (e.g., ZeroG push + Local LAN fallback, or Local LAN primary + Firestar Link fallback). Direct primary/fallback pairs are verified to belong to the same vehicle when paired.

---

## Battery-Safe Polling & Geocoding Options

Open **Configure** on your StarPilot integration entry to customize:
- **Active / driving poll interval** (default `30s`) & **heavy stats/updates interval** (default `300s`)
- **Parked polling policy**:
  - `Battery-safe heartbeat` *(default)*: syncs post-drive stats until StarPilot's local analyzer settles, then polls 12V battery + optional Sentry events at the parked interval.
  - `Pause polling while parked`: syncs post-drive stats, then sends only a minimal `/api/device/state` heartbeat plus a slow 30-minute 12V safety check so low-battery protection remains active.
  - `Normal full polling`: polls all endpoints while parked.
- **Low 12V battery backoff threshold** (default `12.0V`): automatically lengthens the poll interval (minimum 30 min), throttles non-essential parked polling, and blocks parked camera snapshots and OTA installs whenever 12V drops below the threshold.
- **Arriving home lead time** (default `5 min`): how many minutes before reaching `zone.home` `binary_sensor.<car>_arriving` turns on.
- **Geocoder URL & Proximity Bias**: Customize the Nominatim-compatible search URL, clear it to disable all external address lookups (HA `zone.*` and `lat, lon` continue to work 100% locally), or toggle coarse regional proximity bias.

---

## Privacy, Security & External Services

- **Credential Storage**: Your ZeroG Webhook ID / Cloudhook URL, Galaxy password, and Firestar Link URL are stored locally in Home Assistant's `.storage/core.config_entries` (and in ZeroG's private on-device secret files on your comma — kept outside normal settings and never logged, though not encrypted at rest on disk) and are automatically redacted from **Download Diagnostics** output and logs.
- **Transport Security**: ZeroG enforces **HTTPS** for all public Home Assistant webhook URLs (including Nabu Casa Cloudhooks) and allows plaintext HTTP only on trusted private LAN / Tailscale networks. Firestar Link uses HTTPS with standard TLS verification (`allow_redirects=False`); Tailscale traffic is encrypted by WireGuard; **Local LAN mode uses plaintext HTTP** on your local subnet (use only on a trusted LAN).
- **Address Geocoding (`© OpenStreetMap contributors`)**: Free-text address searches entered in `text.<car>_send_destination` or `starpilot.send_destination` (`query`) are sent to the configured Nominatim endpoint (`https://nominatim.openstreetmap.org/search` by default) with a 1 req/sec rate limiter, in-memory caching, and (if enabled) a coarsened ~11 km regional `viewbox` bias rather than exact GPS coordinates. You can disable external lookups or point to a self-hosted Nominatim server in **Configure**. Using `zone.*` or `lat, lon` makes **zero** external requests.
- **Dashboard Storage Retention**: Removing the integration unregisters the sidebar panel while intentionally preserving your customized Lovelace storage file (`.storage/lovelace.starpilot-galaxy`) so accidental removals or updates don't lose edits.

---

## Built-In Dashboard, Summary Card, Theme & Automation Blueprints

- **Built-in Editable Sidebar Dashboard & Theme (Automatic)**: Enabled by default—open **StarPilot** in your Home Assistant sidebar right after setup! Uses the auto-registered **StarPilot Galaxy**-inspired theme (`#070712` / `#9d72ff` / `#4de8e8` / `#5ce8d9`) and saves as a native Home Assistant Storage Dashboard so you can edit cards freely and keep your customizations across HACS updates. Admins can run **`starpilot.rebuild_dashboard`** anytime to regenerate it from the latest default template or after adding another car, or hide it in **Configure**.
- **Drop-In Summary Card (`custom:starpilot-card`)**: Auto-registered in Home Assistant's card picker (**Edit Dashboard → Add Card → StarPilot Summary** or `type: custom:starpilot-card`) so you can place a compact vehicle tile (status/ETA, health alerts, 12V/engagement/Sentry-OTA, last drive, quick actions, and a one-tap link to `/starpilot-galaxy`) directly on your main Home dashboard.
- **Optional Editable YAML Copies**:
  - Sample Dashboard: [`dashboards/starpilot_dashboard.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/dashboards/starpilot_dashboard.yaml)
  - Companion Theme: [`examples/themes/starpilot_galaxy.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/examples/themes/starpilot_galaxy.yaml)
- **Automation Blueprints** (import via URL or copy into `/config/blueprints/automation/starpilot/`):
  - [`post_drive_summary.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/blueprints/automation/starpilot/post_drive_summary.yaml)
  - [`sentry_alarm_alert.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/blueprints/automation/starpilot/sentry_alarm_alert.yaml)
  - [`low_battery_alert.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/blueprints/automation/starpilot/low_battery_alert.yaml)
  - [`update_available_alert.yaml`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/blueprints/automation/starpilot/update_available_alert.yaml)

---

## Feedback & Troubleshooting

- Found a bug? Open an issue on [GitHub Issues](https://github.com/rapmarz16/starpilot-homeassistant/issues) and attach **Settings → Devices & Services → StarPilot → ⋮ → Download diagnostics** (sensitive credentials, slugs, and GPS coordinates are automatically redacted).
- Security issue? See [`SECURITY.md`](https://github.com/rapmarz16/starpilot-homeassistant/blob/master/SECURITY.md).

---

## Development & Tests

```bash
pip install -r requirements_test.txt
pytest -v
```
