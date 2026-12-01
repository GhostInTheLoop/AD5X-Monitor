"""python -m ffdash"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import secrets
import sys

import uvicorn

from .backend import make_backend
from .config import ConfigError, Settings
from .server import create_app


class FollowerServer(uvicorn.Server):
    """A server that leaves signal handling to the main one, so that both stop together."""

    @contextlib.contextmanager
    def capture_signals(self):                       # uvicorn 0.29+
        yield


def read_only_settings(settings: Settings) -> Settings:
    """The settings of the read-only copy: listens on its own port with its own password, and can control nothing."""
    return dataclasses.replace(
        settings, read_only=True, ingress=False, bind="0.0.0.0", port=settings.ro_port, password=settings.ro_password,
        ro_port=0, ro_password="", allowed_hosts=(), session_secret=secrets.token_hex(32), slicer_dir="", experimental_delete=False,
    )


def build_servers(settings: Settings, backend=None) -> tuple[uvicorn.Server, FollowerServer | None]:
    """The main server and, when enabled, the read-only one sharing the same printer connection."""
    backend = backend or make_backend(settings)
    main = uvicorn.Server(uvicorn.Config(create_app(settings, backend), host=settings.bind, port=settings.port, log_level="info", access_log=False))
    if not settings.ro_port:
        return main, None
    ro_settings = read_only_settings(settings)
    ro_settings.validate()
    follower = FollowerServer(uvicorn.Config(create_app(ro_settings, backend, manage_backend=False), host=ro_settings.bind,
                                             port=ro_settings.port, log_level="info", access_log=False))
    return main, follower


async def run_servers(main: uvicorn.Server, follower: FollowerServer | None) -> None:
    if follower is None:
        await main.serve()
        return
    logging.getLogger("ffdash").info("Read-only view on port %s (password required)", follower.config.port)
    task = asyncio.create_task(follower.serve())
    try:
        await main.serve()
    finally:
        follower.should_exit = True
        await asyncio.gather(task, return_exceptions=True)


async def serve(settings: Settings) -> None:
    await run_servers(*build_servers(settings))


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
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
