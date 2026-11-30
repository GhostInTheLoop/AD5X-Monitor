# FlashForge Dashboard

A small self-hosted web UI for monitoring and managing a FlashForge AD5X (also AD5M / 5M Pro; Creator 5
series is monitor-only) over your LAN. It talks to the printer's local HTTP API (port 8898) through the
[`flashforge-python-api`](https://pypi.org/project/flashforge-python-api/) library. No cloud, no telemetry.

**Monitor:** state, progress, layers, elapsed/remaining, temperatures with a history chart, material
station slots and colors, fans, free disk, lifetime stats, G-code thumbnails, live camera.
**Manage:** pause / resume / cancel (confirmed), clear platform, LED, speed override, nozzle and bed targets
(capped), start a print from the printer's file list including AD5X slot mapping (confirmed).

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Enable **LAN Mode** on the printer (Settings -> Network) and note the serial number (with the `SN` prefix)
and the 8-digit check code, then:

```bash
FF_HOST=192.168.1.50 FF_SERIAL=SNxxxxxxxxx FF_CHECK_CODE=12345678 .venv/bin/python -m ffdash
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
| `FF_HOST`, `FF_SERIAL`, `FF_CHECK_CODE` | required | printer address and LAN-mode credentials |
| `FF_MOCK` | off | simulated printer, no network |
| `FF_BIND` / `FF_PORT` | `127.0.0.1` / `8787` | listen address |
| `FF_DASH_PASSWORD` | none | login password (min 8 chars); required when not bound to loopback |
| `FF_ALLOWED_HOSTS` | none | extra Host header names to accept |
| `FF_READ_ONLY` | off | disables every control endpoint (server-side) |
| `FF_POLL_SECONDS` | `5` | printer poll interval (min 2) |
| `FF_MAX_NOZZLE` / `FF_MAX_BED` | `280` / `110` | temperature caps; set these for your model |
| `FF_SESSION_SECRET` | random | set to keep logins across restarts |

## Security model

- The serial number, check code, printer IP/MAC and cloud registration codes are **never sent to the browser**
  (status is a whitelist) and are scrubbed from error messages. Credentials come only from the environment.
- Loopback-only by default; non-loopback bind requires a password. Login is rate limited, sessions are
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
.venv/bin/pip install -r requirements-dev.txt && .venv/bin/python -m pytest
```
