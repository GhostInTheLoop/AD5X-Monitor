"""python -m ffdash"""
from __future__ import annotations

import logging
import sys

import uvicorn

from .config import ConfigError, Settings
from .server import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except ConfigError as err:
        sys.exit(f"Configuration error: {err}")
    logging.getLogger("ffdash").info(
        "Starting on http://%s:%s (%s, %s)",
        settings.bind, settings.port,
        "MOCK printer" if settings.mock else (f"printer {settings.printer_host}" if settings.printer_host else "printer found by discovery"),
        "read-only" if settings.read_only else "controls enabled",
    )
    uvicorn.run(create_app(settings), host=settings.bind, port=settings.port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
