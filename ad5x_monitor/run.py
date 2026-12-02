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
        "FF_CAMERA_URL": str(opts.get("camera_url", "") or "").strip(),
        "FF_SLICER_URL": str(opts.get("slicer_url", "") or "").strip(),
        "FF_SLICER_DIR": str(opts.get("slicer_folder", "/share/orcaslicer") or "").strip(),
        "FF_WEBHOOK_URL": webhook_url(opts),
        # A second, read-only copy of the panel on its own port (for a wall display); needs a password.
        "FF_RO_PORT": "8788" if opts.get("readonly_view") else "0",
        "FF_RO_PASSWORD": str(opts.get("readonly_view_password", "") or ""),
        "FF_EXPERIMENTAL_DELETE": "1" if opts.get("experimental_delete") else "0",
        "FF_CURRENCY": str(opts.get("currency", "£") or "").strip(),
        # The option is in pence/cents (29.9 for 29.9p); the app works in whole currency units (0.299).
        "FF_KWH_PRICE": str(round(float(opts.get("electricity_price", 0) or 0) / 100, 6)),
        "FF_PRINTER_WATTS": str(opts.get("printer_watts", 0) or 0),
        # Entities and events in Home Assistant: needs the Supervisor token that Home Assistant gives every add-on.
        "FF_HA_TOKEN": (os.environ.get("SUPERVISOR_TOKEN", "") if opts.get("ha_entities", True) else ""),
        "FF_COOLED_BELOW": str(opts.get("cooled_below_c", 40)),
        "FF_STALL_MINUTES": str(opts.get("stall_minutes", 20)),
        "FF_THEME": str(opts.get("theme", "dark") or "dark"),
        "FF_PROGRESS_MINUTES": str(opts.get("progress_picture_minutes", 0) or 0),
        "FF_SPOOL_LOW_G": str(opts.get("spool_low_g", 50)),
        "FF_SCAN_NETWORK": str(opts.get("scan_network", "") or "").strip(),
        "FF_READ_ONLY": "1" if opts.get("read_only") else "0",
        "FF_POLL_SECONDS": str(opts.get("poll_seconds", 5)),
        "FF_MAX_NOZZLE": str(opts.get("max_nozzle", 280)),
        "FF_MAX_BED": str(opts.get("max_bed", 110)),
        "FF_DATA_DIR": os.environ.get("FF_DATA_DIR", "/data/ffdash"),
        "FF_INGRESS": "1",
        "FF_BIND": "0.0.0.0",
        "FF_PORT": "8787",
    }


NOBODY = 65534


def prepare_data_dir(path: str) -> bool:
    """Create the data folder and hand it to the unprivileged user the server will run as.

    /data belongs to root, so a server running as 'nobody' could not save anything there (and used to fail silently).
    Links are never followed, so a link planted in the folder cannot redirect the ownership change elsewhere.
    """
    if not path:
        return True
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        if os.geteuid() == 0:
            for root, dirs, files in os.walk(path):
                for name in [root, *(os.path.join(root, n) for n in dirs + files)]:
                    os.chown(name, NOBODY, NOBODY, follow_symlinks=False)
        os.chmod(path, 0o700)
        return True
    except OSError as err:
        print(f"Could not prepare the data folder {path}: {err.__class__.__name__}", file=sys.stderr)
        return False


def drop_privileges() -> None:
    """Options are root-only; once read, the server itself runs as 'nobody'."""
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(NOBODY)
        os.setuid(NOBODY)


def main() -> None:
    try:
        opts = json.loads(OPTIONS.read_text())
    except (OSError, ValueError) as err:
        sys.exit(f"Cannot read add-on options: {err.__class__.__name__}")
    os.environ.update(env_from_options(opts))
    if prepare_data_dir(os.environ.get("FF_DATA_DIR", "")):
        drop_privileges()
    else:                                    # better a less restricted server than losing the data silently
        print("Staying as root so that your data can still be saved.", file=sys.stderr)
    from ffdash.__main__ import main as run_app

    run_app()


if __name__ == "__main__":
    main()
