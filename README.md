# AD5X Monitor

Two ways to run the same dashboard:

1. **Home Assistant add-on** (recommended if you use HA): a sidebar panel, see below.
2. **Standalone** web app: see [Run standalone](#run-standalone).

## Home Assistant add-on

1. In Home Assistant: **Settings -> Add-ons -> Add-on Store -> (three dots) -> Repositories**, and add
   `https://github.com/GhostInTheLoop/AD5X-Monitor` (the repository must be public, or HA cannot read it).
   To try a branch before it is merged, append it: `https://github.com/GhostInTheLoop/AD5X-Monitor#ha-addon`.
2. Install **AD5X Monitor**, open its **Configuration** tab and fill in the check code (from the printer's LAN
   Mode screen) and either the printer IP or a network to scan, then start it.
3. Open **AD5X** in the sidebar.

The panel is served only through HA ingress (no network port is published), is visible to HA administrators
only, and the add-on accepts connections only from HA's ingress proxy. See
[`ad5x_monitor/DOCS.md`](ad5x_monitor/DOCS.md).

The add-on also publishes the printer to Home Assistant as sensors and fires events for print alerts, ready for dashboards
and automations (see the **Documentation** tab).

### Optional: OrcaSlicer add-on (experimental)

The same repository also offers an **OrcaSlicer** add-on that runs the slicer in your browser and saves sliced files where
AD5X Monitor lists them under **From your slicer**. It needs a password, uses its own port (3001) and has not been run in a
real container yet; read [`orcaslicer/DOCS.md`](orcaslicer/DOCS.md) first.

## Run standalone


A small self-hosted web UI for monitoring and managing a FlashForge AD5X (also AD5M / 5M Pro; Creator 5
series is monitor-only) over your LAN. It talks to the printer's local HTTP API (port 8898) through the
[`flashforge-python-api`](https://pypi.org/project/flashforge-python-api/) library. No cloud, no telemetry.

**Monitor:** state, progress, layers, elapsed/remaining, temperatures with a history chart, material
station slots and colors, fans, free disk, lifetime stats, G-code thumbnails, live camera.
**Manage:** pause / resume / cancel (confirmed), clear platform, LED, speed override, nozzle and bed targets
(capped), start a print from the printer's file list including AD5X slot mapping (confirmed), upload a sliced 3MF /
G-code and send it (with slot mapping), edit filament slot material and color.
**Preview without a camera:** a 3D / top-down drawing of the print so far (for files sent through Upload) and a thumbnail that fills up as layers complete; the upload dialog shows the sliced model's picture.
**Spools:** a built-in filament inventory: record spools, say which is in which slot, and the grams each print used are taken off automatically (estimates), with a low-spool alert and a "needs X g, spool has Y g" check when you send a print.
**From your slicer:** files your slicer (e.g. OrcaSlicer in its own add-on) saves into a shared folder are listed and sent through the same review dialog.
**Also:** print history (kept across restarts), preheat presets, and fan controls.
**Alerts:** optional webhook that reports started / paused / resumed / finished / cancelled / failed, plus bed cooled, filament runout, stalled print, heater lost (nozzle or bed far under its target) and printer offline / reconnected.

## Run

```bash
cd ad5x_monitor && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Enable **LAN Mode** on the printer (Settings -> Network) and note the 8-digit check code. The printer's
address and serial number are found automatically (add `FF_HOST` and `FF_SERIAL` to set them yourself), then:

```bash
FF_CHECK_CODE=12345678 .venv/bin/python -m ffdash
```

Open http://127.0.0.1:8787. To try the UI with no printer: `FF_MOCK=1 .venv/bin/python -m ffdash`.

### To reach it from other devices
Bind to your LAN address **and set a password** (the app refuses to start otherwise):

```bash
FF_BIND=0.0.0.0 FF_DASH_PASSWORD='a long passphrase' FF_ALLOWED_HOSTS=printerdash.lan,192.168.1.20 ...
```

Prefer putting it behind a VPN or a reverse proxy with HTTPS. Do not expose it to the internet.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `FF_CHECK_CODE` | required | the printer's LAN-mode check code |
| `FF_HOST`, `FF_SERIAL` | optional | printer address and serial number; when empty the printer is found on the network |
| `FF_WEBHOOK_URL` | none | http(s) URL that receives print alerts as JSON |
| `FF_DATA_DIR` | none | folder for the saved chart, print history, drawings and spools (add-on: `/data/ffdash`); without it they live in memory only |
| `FF_COOLED_BELOW` / `FF_STALL_MINUTES` | `40` / `20` | bed temperature (C) for the "cooled" alert; minutes without progress for the "stalled" alert |
| `FF_SPOOL_LOW_G` | `50` | grams at or below which a spool counts as low for the "spool_low" alert (0 = off) |
| `FF_SLICER_DIR` | none | read-only folder where a slicer exports sliced files (add-on default: `/share/orcaslicer`) |
| `FF_SLICER_URL` | none | address of your slicer's web page, shown as an "Open OrcaSlicer" link |
| `FF_MAX_UPLOAD_MB` | `250` | largest file accepted by Upload |
| `FF_SCAN_NETWORK` | none | private network to sweep for the printer, e.g. `192.168.1.0/24` (needed from containers) |
| `FF_MOCK` | off | simulated printer, no network |
| `FF_BIND` / `FF_PORT` | `127.0.0.1` / `8787` | listen address |
| `FF_DASH_PASSWORD` | none | login password (min 8 chars); required when not bound to loopback |
| `FF_ALLOWED_HOSTS` | none | extra Host header names to accept |
| `FF_READ_ONLY` | off | disables every control endpoint (server-side) |
| `FF_POLL_SECONDS` | `5` | printer poll interval (min 2) |
| `FF_MAX_NOZZLE` / `FF_MAX_BED` | `280` / `110` | temperature caps; set these for your model |
| `FF_SESSION_SECRET` | random | set to keep logins across restarts |
| `FF_INGRESS` / `FF_INGRESS_PEER` | off / `172.30.32.2` | add-on mode: HA does the login; only that peer may connect |

## Security model

- The serial number, check code, printer IP/MAC and cloud registration codes are **never sent to the browser**
  (status is a whitelist) and are scrubbed from error messages. Credentials come only from the environment.
- Loopback-only by default; non-loopback bind requires a password (or ingress mode, which accepts only HA's proxy). Login is rate limited, sessions are
  HMAC-signed `HttpOnly; SameSite=Strict` cookies.
- Every state-changing request needs a custom header plus a matching `Origin`, so other websites cannot drive it.
  Host header is checked to block DNS rebinding. Strict CSP (`script-src 'self'`, no inline code), no CDNs.
- Cancel and start-print need explicit confirmation server-side, not just in the UI. Temperatures and speed are
  range-checked. Thumbnails are only fetched for file names the printer itself listed. The camera proxy only
  connects to the printer's own host.
- File names and other printer-supplied text are rendered as text, never HTML.
- Control actions are written to the `ffdash.audit` log with the client address.
- Anyone who can log in can cancel prints and heat the nozzle. Use `FF_READ_ONLY=1` for view-only access.

## Tests

```bash
# from the repository root
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest
```
