"""Home Assistant add-on entrypoint: translate /data/options.json into settings and start the app."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

OPTIONS = Path(os.environ.get("FF_OPTIONS_FILE", "/data/options.json"))


def env_from_options(opts: dict) -> dict[str, str]:
    """Map add-on options to the app's environment. Ingress mode is always on."""
    return {
        "FF_HOST": str(opts.get("printer_host", "")).strip(),
        "FF_SERIAL": str(opts.get("serial_number", "")).strip(),
        "FF_CHECK_CODE": str(opts.get("check_code", "")).strip(),
        "FF_SCAN_NETWORK": str(opts.get("scan_network", "") or "").strip(),
        "FF_READ_ONLY": "1" if opts.get("read_only") else "0",
        "FF_POLL_SECONDS": str(opts.get("poll_seconds", 5)),
        "FF_MAX_NOZZLE": str(opts.get("max_nozzle", 280)),
        "FF_MAX_BED": str(opts.get("max_bed", 110)),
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
