"""Home Assistant add-on entrypoint: translate /data/options.json into settings and start the app."""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

OPTIONS = Path(os.environ.get("FF_OPTIONS_FILE", "/data/options.json"))


HA_WEBHOOK = "http://homeassistant:8123/api/webhook/"
_WEBHOOK_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def webhook_url(opts: dict) -> str:
    """Build the internal Home Assistant webhook URL from the configured webhook ID."""
    wid = str(opts.get("webhook_id", "") or "").strip()
    if not wid:
        return ""
    if not _WEBHOOK_ID.match(wid):
        sys.exit("Invalid webhook ID: use 8-128 letters, digits, '-' or '_' (the ID from your automation's webhook trigger)")
    return HA_WEBHOOK + wid


def env_from_options(opts: dict) -> dict[str, str]:
    """Map add-on options to the app's environment. Ingress mode is always on."""
    return {
        "FF_HOST": str(opts.get("printer_host", "")).strip(),
        "FF_SERIAL": str(opts.get("serial_number", "")).strip(),
        "FF_CHECK_CODE": str(opts.get("check_code", "")).strip(),
        "FF_WEBHOOK_URL": webhook_url(opts),
        "FF_COOLED_BELOW": str(opts.get("cooled_below_c", 40)),
        "FF_STALL_MINUTES": str(opts.get("stall_minutes", 20)),
        "FF_SPOOL_LOW_G": str(opts.get("spool_low_g", 50)),
        "FF_SCAN_NETWORK": str(opts.get("scan_network", "") or "").strip(),
        "FF_READ_ONLY": "1" if opts.get("read_only") else "0",
        "FF_POLL_SECONDS": str(opts.get("poll_seconds", 5)),
        "FF_MAX_NOZZLE": str(opts.get("max_nozzle", 280)),
        "FF_MAX_BED": str(opts.get("max_bed", 110)),
        "FF_DATA_DIR": os.environ.get("FF_DATA_DIR", "/data"),
        "FF_INGRESS": "1",
        "FF_BIND": "0.0.0.0",
        "FF_PORT": "8787",
    }


def drop_privileges() -> None:
    """Options are root-only; once read, the server itself runs as 'nobody'."""
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)


def main() -> None:
    try:
        opts = json.loads(OPTIONS.read_text())
    except (OSError, ValueError) as err:
        sys.exit(f"Cannot read add-on options: {err.__class__.__name__}")
    os.environ.update(env_from_options(opts))
    drop_privileges()
    from ffdash.__main__ import main as run_app

    run_app()


if __name__ == "__main__":
    main()
