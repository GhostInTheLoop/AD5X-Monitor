"""Settings, read from environment variables only.

Nothing sensitive is ever read from or written to a file by this app, and the
printer's serial number and check code are never sent to the browser.
"""
from __future__ import annotations

import ipaddress
import os
import secrets
from dataclasses import dataclass, field
from typing import Mapping


class ConfigError(Exception):
    """Raised for an unsafe or incomplete configuration."""


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def is_loopback(host: str) -> bool:
    if host in {"localhost", ""}:
        return host == "localhost"
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _progress_minutes(raw: str) -> int:
    """0 = off; otherwise 5 to 120 minutes (a smaller number is taken as 5: a picture every few seconds would keep the camera busy)."""
    value = int(float(raw or 0))
    return 0 if value <= 0 else max(5, min(120, value))


THEMES = ("dark", "light", "auto")


def _theme(raw: str) -> str:
    """dark, light, or auto (follow the device); anything else is the default, dark."""
    value = (raw or "").strip().lower()
    return value if value in THEMES else "dark"


@dataclass(frozen=True)
class Settings:
    printer_host: str = ""
    serial: str = field(default="", repr=False)
    check_code: str = field(default="", repr=False)
    mock: bool = False
    bind: str = "127.0.0.1"
    port: int = 8787
    password: str | None = field(default=None, repr=False)
    read_only: bool = False
    poll_seconds: float = 5.0
    max_nozzle: int = 280
    max_bed: int = 110
    min_speed: int = 50
    max_speed: int = 150
    allowed_hosts: tuple[str, ...] = ()
    session_secret: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)
    session_ttl: int = 12 * 3600
    # Home Assistant ingress: HA authenticates the user, so only HA's proxy may connect.
    ingress: bool = False
    ingress_peer: str = "172.30.32.2"
    # Optional private network to sweep for the printer, e.g. 192.168.1.0/24.
    scan_network: str = ""
    # Optional webhook that receives print alerts (started, paused, finished, ...).
    webhook_url: str = ""
    max_upload_mb: int = 250
    # Folder (read-only) where a slicer exports files, e.g. /share/orcaslicer. Empty = feature off.
    slicer_dir: str = ""
    # Address of your slicer's web page (e.g. the OrcaSlicer add-on), shown as an "Open OrcaSlicer" link. Empty = no link.
    slicer_url: str = ""
    camera_url: str = ""                 # a camera that is not served by the printer itself (http(s), MJPEG)
    ha_token: str = field(default="", repr=False)     # Supervisor token: lets the add-on publish entities to Home Assistant
    ha_api: str = "http://supervisor/core/api"
    currency: str = "£"                  # shown in front of costs
    kwh_price: float = 0.0               # price of one kWh; with printer_watts it gives the electricity cost of a print
    experimental_delete: bool = False    # show a Delete button in the file list (the printer may not support it)
    ro_port: int = 0                     # a second, read-only copy of the panel on this port (0 = off); needs ro_password
    ro_password: str = field(default="", repr=False)
    printer_watts: int = 0               # the printer's average power draw while printing (0 = do not count electricity)
    cooled_below: int = 40        # "bed cooled" alert: bed temperature (C) the bed must drop below after a print
    stall_minutes: int = 20       # "stalled" alert: minutes without progress while printing
    theme: str = "dark"           # the look of the page: "dark", "light", or "auto" (follow the device)
    progress_minutes: int = 0     # a camera picture every this many minutes during a print (0 = off)
    spool_low_g: int = 50         # "spool_low" alert: remaining grams at or below which a spool counts as low (0 = off)
    # Where history and the print log are kept (the add-on's /data). Empty: print log in memory only.
    data_dir: str = ""

    @property
    def auth_required(self) -> bool:
        return self.password is not None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env
        s = cls(
            printer_host=e.get("FF_HOST", "").strip(),
            serial=e.get("FF_SERIAL", "").strip(),
            check_code=e.get("FF_CHECK_CODE", "").strip(),
            mock=_flag(e.get("FF_MOCK")),
            bind=e.get("FF_BIND", "127.0.0.1").strip(),
            port=int(e.get("FF_PORT", "8787")),
            password=e.get("FF_DASH_PASSWORD") or None,
            read_only=_flag(e.get("FF_READ_ONLY")),
            poll_seconds=max(2.0, float(e.get("FF_POLL_SECONDS", "5"))),
            max_nozzle=int(e.get("FF_MAX_NOZZLE", "280")),
            max_bed=int(e.get("FF_MAX_BED", "110")),
            allowed_hosts=tuple(
                h.strip().lower() for h in e.get("FF_ALLOWED_HOSTS", "").split(",") if h.strip()
            ),
            session_secret=e.get("FF_SESSION_SECRET") or secrets.token_hex(32),
            ingress=_flag(e.get("FF_INGRESS")),
            ingress_peer=e.get("FF_INGRESS_PEER", "172.30.32.2").strip(),
            scan_network=e.get("FF_SCAN_NETWORK", "").strip(),
            webhook_url=e.get("FF_WEBHOOK_URL", "").strip(),
            max_upload_mb=max(1, min(2000, int(e.get("FF_MAX_UPLOAD_MB", "250")))),
            slicer_dir=e.get("FF_SLICER_DIR", "").strip(),
            slicer_url=e.get("FF_SLICER_URL", "").strip(),
            camera_url=e.get("FF_CAMERA_URL", "").strip(),
            ha_token=e.get("FF_HA_TOKEN", "").strip(),
            ha_api=e.get("FF_HA_API", "http://supervisor/core/api").strip(),
            currency=e.get("FF_CURRENCY", "£").strip(),
            experimental_delete=_flag(e.get("FF_EXPERIMENTAL_DELETE")),
            ro_port=int(float(e.get("FF_RO_PORT", "0") or 0)),
            ro_password=e.get("FF_RO_PASSWORD", ""),
            kwh_price=max(0.0, min(10.0, float(e.get("FF_KWH_PRICE", "0") or 0))),
            printer_watts=max(0, min(2000, int(float(e.get("FF_PRINTER_WATTS", "0") or 0)))),
            data_dir=e.get("FF_DATA_DIR", "").strip(),
            cooled_below=max(25, min(80, int(e.get("FF_COOLED_BELOW", "40")))),
            stall_minutes=max(5, min(240, int(e.get("FF_STALL_MINUTES", "20")))),
            spool_low_g=max(0, min(500, int(e.get("FF_SPOOL_LOW_G", "50")))),
            progress_minutes=_progress_minutes(e.get("FF_PROGRESS_MINUTES", "0")),
            theme=_theme(e.get("FF_THEME", "dark")),
        )
        s.validate(insecure_ok=_flag(e.get("FF_INSECURE_ALLOW_NO_AUTH")))
        return s

    def validate(self, insecure_ok: bool = False) -> None:
        if not self.mock:
            # Host and serial may be left empty: the printer is then found on the network.
            if not self.check_code:
                raise ConfigError("Missing required setting: FF_CHECK_CODE")
            from .discovery import parse_network

            try:
                parse_network(self.scan_network)
            except ValueError as err:
                raise ConfigError(str(err)) from err
        if self.slicer_dir and (not self.slicer_dir.startswith("/") or "\x00" in self.slicer_dir):
            raise ConfigError("The slicer folder must be an absolute path such as /share/orcaslicer")
        if self.slicer_url:
            from urllib.parse import urlparse

            u = urlparse(self.slicer_url)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or " " in self.slicer_url or len(self.slicer_url) > 300:
                raise ConfigError("The slicer address must be an http:// or https:// link without a user name or password")
        if self.ro_port:
            if not 1024 <= self.ro_port <= 65535 or self.ro_port == self.port:
                raise ConfigError("The read-only view port must be between 1024 and 65535 and different from the main port")
            if not 8 <= len(self.ro_password) <= 128 or any(ord(c) < 32 for c in self.ro_password):
                raise ConfigError("The read-only view needs a password of 8-128 characters (it is reachable from your network)")
        if len(self.currency) > 4 or any(ord(c) < 32 or c in "<>&\"'" for c in self.currency):
            raise ConfigError("The currency symbol must be 0-4 plain characters such as $, £ or EUR")
        if self.camera_url:
            from urllib.parse import urlparse

            c = urlparse(self.camera_url)
            if c.scheme not in ("http", "https") or not c.hostname or c.username or c.password or any(ch.isspace() or ord(ch) < 32 for ch in self.camera_url) or len(self.camera_url) > 300:
                raise ConfigError("The camera address must be an http:// or https:// link without a user name or password, such as http://192.168.1.50:8080/?action=stream")
        if self.ha_token:
            from urllib.parse import urlparse

            u = urlparse(self.ha_api)
            if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or " " in self.ha_api:
                raise ConfigError("The Home Assistant API address must be an http(s) URL without a user name or password")
        from .events import validate_webhook_url

        try:
            validate_webhook_url(self.webhook_url)
        except ValueError as err:
            raise ConfigError(str(err)) from err
        if not is_loopback(self.bind) and not self.auth_required and not self.ingress and not insecure_ok:
            raise ConfigError(
                f"Refusing to listen on {self.bind} without a password. Set FF_DASH_PASSWORD "
                "(recommended), bind to 127.0.0.1, or set FF_INSECURE_ALLOW_NO_AUTH=1."
            )
        if self.auth_required and len(self.password or "") < 8:
            raise ConfigError("FF_DASH_PASSWORD must be at least 8 characters.")
