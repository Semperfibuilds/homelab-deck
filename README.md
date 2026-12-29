# Homelab Deck

A self-hosted, single-service Progressive Web App (PWA) for monitoring and controlling your **Tailscale** homelab from any desktop or phone. Built with Python's standard library (zero heavy backend frameworks), optional **Beszel** agent metrics, optional **Ollama** local LLM controls, an embedded interactive **Network Map** powered by [The One File](theonefile-networkening.html), **7 built-in color themes**, and an optional **Bot Map** for AI agent fleets.

![Homelab Deck desktop view in Sunset theme](docs/screenshots/demo-desktop.png)

## Features

- **Automatic Tailscale discovery** — discovers every online and offline peer on your tailnet (Windows, macOS, Linux, iOS, Android), showing direct vs. relay status, latency, and traffic counters.
- **Per-device Details & Controls** — expandable **Details** drawer (CPU/RAM/Storage sparklines, OS, IPs, DNS, uptime) and **Controls** bar on every device:
  - **Ping**, **Copy IP**, **Copy DNS**
  - Owner-only preferences: **Favorite**, **Rename**, **Hide** (persisted locally)
  - **Ollama controls** attached automatically to whichever host runs Ollama (**Speed test** & **Unload model from VRAM**)
  - **Opt-in cross-OS host power controls** (**Lock**, **Sleep**, **Restart**) for the dashboard host — **off by default** (`"enable_host_power_controls": false`), supporting Windows, macOS, and Linux (non-root where supported) with explicit confirmation dialogs.
- **7 Built-In Themes** — switch live from the header picker (**Sunset**, **Frost (Light)**, **Synthwave**, **Terminal**, **Ocean**, **Forest**, **High Contrast**). Persists in `localStorage`, updates the PWA `theme-color`, keeps sparklines readable across dark and light modes, and syncs the embedded Network Map theme.
- **Interactive Network Map** — pre-loads your live Tailscale topology into [The One File](theonefile-networkening.html).
- **Optional Bot Map** — hidden by default on live installs (shown in `--demo` mode). Feed it from a local JSON file (`bot_map_file`) or an optional token-protected push endpoint (`POST /api/bot-map/ingest`), with Bot Inspector, Needs You, Open Handoffs, prompt editing/copying, and configurable agent deep links (`bot_open_url_template`). See [`docs/bot-map-schema.md`](docs/bot-map-schema.md).
- **Installable PWA** — works as a standalone app on iOS, Android, macOS, Windows, and Linux.

| Frost (Light) Theme | Optional Bot Map (Demo) | Mobile View |
| :---: | :---: | :---: |
| ![Frost light theme](docs/screenshots/demo-themes-frost.png) | ![Optional Bot Map demo](docs/screenshots/demo-bot-map.png) | ![Mobile view](docs/screenshots/demo-phone.png) |

---

## Quick Start

### Try Demo Mode (No Tailscale Required)

Run with synthetic sample devices, demo Ollama models, and a fictional demo Bot Map:

- **macOS / Linux:**
  ```bash
  ./install.sh --demo --no-serve
  ```
- **Windows (PowerShell):**
  ```powershell
  .\install.ps1 -Demo -NoServe
  ```
- **Directly with Python 3.10+:**
  ```bash
  HOMELAB_DECK_DEMO=1 python3 deck/server.py
  ```

### Live Install (macOS, Linux, Windows, Docker)

- **macOS / Linux** (installs autostart via LaunchAgent or systemd user service and optionally configures `tailscale serve`):
  ```bash
  ./install.sh
  ```
- **Windows** (installs a Scheduled Task and optionally configures `tailscale serve`):
  ```powershell
  .\install.ps1
  ```
- **Docker Compose:**
  ```bash
  cp config.example.json config.json
  docker compose up -d
  ```

---

## Configuration (`config.json`)

Copy `config.example.json` to `config.json` (all keys are optional; environment variables override file values):

| Key | Default | Description |
| --- | --- | --- |
| `demo` | `false` | Run with synthetic sample data and demo Bot Map. |
| `port` | `8787` | Local bind port (`127.0.0.1`). |
| `ollama_url` | `"auto"` | `"auto"` probes localhost & online Tailscale peers on port 11434, or set an explicit URL / `"off"`. |
| `ollama_label` | `""` | Optional display name for the Ollama host. |
| `owner_tailscale_login` | `""` | Owner Tailscale login email/handle. Auto-detected from `tailscale status --json` when left blank. |
| `enable_host_power_controls` | `false` | Set to `true` to opt in to **Lock**, **Sleep**, and **Restart** controls on the dashboard host. |
| `bot_map_file` | `""` | Optional path to a JSON file matching [`docs/bot-map-schema.md`](docs/bot-map-schema.md). |
| `bot_open_url_template` | `""` | Optional URL template with `{id}` (e.g. `"https://agents.example.com/open/{id}"`) for **Open Agent** buttons. |
| `bot_dashboard_url` | `""` | Optional external HTTP(S) dashboard link shown in the Bot Map header. |
| `lan_devices` | `[]` | Optional list of LAN-only ping targets (e.g. router, NAS). |
| `device_labels` | `{}` | Optional map of device slug/id to custom subtitle. |
| `beszel_url`, `beszel_email`, `beszel_password` | `""` | Optional Beszel Hub credentials for remote CPU/RAM/Disk metrics. |

---

## Security Model

- **Localhost bind by default** (`127.0.0.1`), intended to be published privately on your tailnet via `tailscale serve` (never Tailscale Funnel).
- **Fail-closed Tailscale owner authentication** — mutating endpoints (`/api/device-prefs`, `/api/device-action`, `/api/speedtest`, `/api/bot-action`) verify loopback proxy, reject `Tailscale-Funnel-Request`, and match `Tailscale-User-Login` against the configured or auto-detected owner login.
- **CSRF & allowlist enforcement** — every POST requires `X-Deck-Action: 1`, same-origin `Origin`/`Referer`, a fixed action allowlist, explicit server-side confirmation for destructive/power actions, and 10-minute `action_id` replay protection (`409 Conflict`) on Bot Map actions.
- **Opt-in host power controls** — `lock`, `sleep`, and `restart` are disabled unless `enable_host_power_controls: true` is explicitly set.
- **Isolated Bot Map ingest** — `POST /api/bot-map/ingest` is disabled (`404`) unless `<DATA_DIR>/bot-map-ingest.json` is configured with a SHA-256 token hash and allowed source IP; the ingest token grants zero device-control permissions.

---

## Testing

```bash
python3 -m unittest tests/test_deck.py -v
python3 tests/check_css.py
```

GitHub Actions automatically runs the unit/security/theme test suite plus end-to-end installer tests on **Ubuntu**, **macOS**, and **Windows** (both git and zip archives, including standard-user Windows installs).

## License

See [LICENSE](LICENSE).
