"""Printer backends: the real FlashForge client and a hardware-free mock.

Both expose the same async interface, and both return a *sanitized* status
dict: the printer's serial number, check code, IP, MAC address and cloud
registration codes never leave this module.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import struct
import time
import zlib
from collections import deque
from typing import Any, Protocol
from urllib.parse import urlparse

from .config import Settings
from .events import Notifier
from .hass import HomeAssistant
from .camerahub import CameraUnavailable
from .queue import QueueStore
from .snapshot import capture_jpeg
from .jobs import JobTracker
from .maintenance import MaintenanceStore
from .spools import SpoolStore
from .store import DataStore, StorageHealth

log = logging.getLogger("ffdash.backend")

_HEX6 = re.compile(r"^#[0-9A-Fa-f]{6}$")
HISTORY_LEN = 720  # ~1 hour at the default 5 s poll
IDLE_STATES = {"ready", "completed", "cancelled"}


class CommandError(Exception):
    """A command was rejected (bad state, unsupported model, ...)."""


class Backend(Protocol):
    camera_url: str
    spools: SpoolStore
    health: StorageHealth

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def status(self) -> dict[str, Any]: ...
    def history(self) -> list[dict[str, Any]]: ...
    async def files(self) -> list[dict[str, Any]]: ...
    def known_files(self) -> list[dict[str, Any]]: ...
    async def delete_file(self, name: str) -> dict[str, Any]: ...
    async def thumbnail(self, name: str) -> bytes | None: ...
    async def pause(self) -> bool: ...
    async def resume(self) -> bool: ...
    async def cancel(self) -> bool: ...
    async def clear_platform(self) -> bool: ...
    async def set_led(self, on: bool) -> bool: ...
    async def set_speed(self, percent: int) -> bool: ...
    async def set_temp(self, target: str, value: int) -> bool: ...
    async def start_print(self, name: str, leveling: bool, mapping: dict[int, int]) -> bool: ...
    async def configure_slot(self, slot: int, material: str, color: str) -> bool: ...
    async def set_fan(self, fan: str, percent: int) -> bool: ...
    def prints(self, limit: int = 50) -> dict[str, Any]: ...
    def all_prints(self) -> list[dict[str, Any]]: ...
    def load_snapshot(self, ts: int) -> bytes | None: ...
    def last_printer_message(self, max_age: float = 15.0) -> str: ...
    async def start_camera(self) -> bool: ...
    def prints_summary(self) -> dict[str, Any]: ...
    def clear_prints(self) -> None: ...
    def save_preview(self, name: str, blob: bytes) -> None: ...
    def load_preview(self, name: str) -> bytes | None: ...
    def has_preview(self, name: str) -> bool: ...
    async def upload(self, path: str, start: bool, leveling: bool, tools: list[dict[str, Any]], mapping: dict[int, int]) -> bool: ...


class _LibraryWarnings(logging.Handler):
    """Remembers the last warning the printer library logged, so that a refusal can say why (the library logs the printer's reason)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.last: tuple[str, float] = ("", 0.0)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.last = (record.getMessage(), time.monotonic())
        except Exception:  # a logging problem must never disturb a command
            pass


_BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


def valid_file_name(name: str) -> bool:
    """A name that can be put into a printer command: no control characters (which would start another command) or path parts."""
    return isinstance(name, str) and 0 < len(name) <= 255 and not _BAD_NAME.search(name) and name.strip() == name and name not in (".", "..")


def sniff_image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return "application/octet-stream"


# --------------------------------------------------------------------------- real


class RealBackend:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.host = settings.printer_host          # may be filled in (and refreshed) by discovery
        self.serial = settings.serial
        self._auto_host = not settings.printer_host  # follow the printer if its IP changes
        self.camera_url = ""
        self._client: Any = None
        self._task: asyncio.Task | None = None
        self._status: dict[str, Any] = {"connected": False, "error": "Connecting...", "state": "unknown"}
        self._raw: Any = None
        self.health = StorageHealth(bool(settings.data_dir))
        self._store = self.store = DataStore(settings.data_dir or None, health=self.health)
        self.spools = SpoolStore(settings.data_dir or None, settings.spool_low_g, health=self.health)
        self._history: deque[dict[str, Any]] = deque(self._store.load_history(), maxlen=HISTORY_LEN)
        self._last_save = 0.0
        self._files_cache: list[dict[str, Any]] = []
        self._deleted: set[str] = set()     # files we deleted, hidden until the printer's own full list stops showing them
        self._wake = asyncio.Event()
        self.maintenance = MaintenanceStore(self._store)
        self.queue = QueueStore(self._store)
        self._ha = HomeAssistant(settings.ha_token, settings.ha_api, spools=self.spools, low_g=settings.spool_low_g, maintenance=self.maintenance)
        self._jobs = JobTracker(Notifier(settings.webhook_url), self._store, settings.cooled_below, settings.stall_minutes, spools=self.spools, ha=self._ha, maintenance=self.maintenance,
                               kwh_price=settings.kwh_price, printer_watts=settings.printer_watts, snapshot=self._take_snapshot,
                               picture=self._progress_picture, picture_minutes=settings.progress_minutes)
        self._lib_warnings = _LibraryWarnings()
        self._camera_asked = -1e9
        self._detected_camera: tuple[str, float] = ("", -1e9)
        self._link_up = False   # currently talking to the printer
        self._was_up = False    # has ever talked to the printer
        self._fails = 0
        self._last_err = ""

    # -- lifecycle
    async def start(self) -> None:
        logging.getLogger("flashforge").addHandler(self._lib_warnings)
        self._task = asyncio.create_task(self._run(), name="ff-poll")

    async def start_camera(self) -> bool:
        """Ask the printer to start its camera stream. The camera can be switched off until asked (it may only run while recording).

        The printer library only offers this for Pro models, but the command is the same documented one, so it is sent directly:
        a printer that does not know it ignores it. Not more often than every few seconds.
        """
        c = self._client
        now = time.monotonic()
        if c is None or now - self._camera_asked < 5.0:
            return False
        self._camera_asked = now
        from flashforge.api.constants.commands import Commands

        try:
            ok = await c.control.send_control_command(Commands.CAMERA_CONTROL_CMD, {"action": "open"})
        except Exception as err:
            log.info("Could not ask the printer to start its camera: %s", err.__class__.__name__)
            return False
        log.info("Asked the printer to start its camera stream (%s)", "accepted" if ok else "not accepted")
        return bool(ok)

    def last_printer_message(self, max_age: float = 15.0) -> str:
        """The library's most recent warning if it was logged a moment ago (secrets removed), else ''."""
        text, at = self._lib_warnings.last
        if not text or time.monotonic() - at > max_age:
            return ""
        return " ".join(self._scrub(text).split())[:200]

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._store.save_history(list(self._history))
        await self._ha.shutdown()
        logging.getLogger("flashforge").removeHandler(self._lib_warnings)
        await self._close_client()

    async def _close_client(self) -> None:
        c, self._client = self._client, None
        session = getattr(c, "_http_session", None)
        if session is not None and not session.closed:
            await session.close()

    def _scrub(self, text: str) -> str:
        for secret in (self.s.serial, self.serial, self.s.check_code):
            if secret:
                text = text.replace(secret, "<redacted>")
        return text

    # -- polling
    async def _run(self) -> None:
        from flashforge import FlashForgeClient  # imported lazily so mock mode needs no printer lib

        delay = 2.0
        while True:
            try:
                if self._client is None:
                    if not (self.host and self.serial):
                        await self._resolve()
                    client = FlashForgeClient(self.host, self.serial, self.s.check_code)
                    self._client = client
                    if not await client.initialize():
                        raise RuntimeError("Printer did not accept the connection (check LAN mode, serial and check code)")
                info = await self._client.info.get()
                if info is None:
                    raise RuntimeError("Printer returned no status")
                self._client.cache_details(info)
                self._raw = info
                if not getattr(info, "camera_stream_url", ""):
                    info.camera_stream_url = await self._detect_camera(info)
                self._status = self._sanitize(info)
                self._with_camera_option(self._status)
                self.camera_url = self._camera_url(info)
                self._record(self._status)
                self._on_success(self._status)
                self._emit(self._status)
                delay = 2.0
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.s.poll_seconds)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                msg = self._scrub(str(err)) or err.__class__.__name__
                self._on_failure(msg)
                self._status = {**self._status, "connected": False, "error": msg}
                self._ha.schedule(self._status)
                await self._close_client()
                if self._auto_host:
                    self.host = ""  # look for it again; the serial number keeps us on the right printer
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    def _emit(self, st: dict[str, Any]) -> None:
        self._jobs.process(st)
        self._ha.schedule(st)

    def _on_success(self, st: dict[str, Any]) -> None:
        """Log connection transitions once, instead of every poll."""
        if not self._link_up:
            what = "Reconnected to" if self._was_up else "Connected to"
            log.info("%s the printer: %s '%s' (firmware %s)", what, st.get("model") or "FlashForge", st.get("name", ""), st.get("firmware", "?"))
        self._link_up = self._was_up = True
        self._fails, self._last_err = 0, ""

    def _on_failure(self, msg: str) -> None:
        """Say what went wrong when it first happens, then only occasional reminders."""
        self._fails += 1
        self._jobs.link_failed()
        if self._link_up:
            log.warning("Lost connection to the printer: %s", msg)
        elif msg != self._last_err:
            log.warning("Cannot connect to the printer: %s", msg)
        elif self._fails % 10 == 0:
            log.info("Still unable to connect to the printer (%d attempts): %s", self._fails, msg)
        else:
            log.debug("Still unable to connect: %s", msg)
        self._link_up = False
        self._last_err = msg

    async def _resolve(self) -> None:
        """Find the printer's address (and serial number) when they were not configured."""
        from .discovery import choose, find_printers

        log.info("Looking for the printer on the network...")
        found = await find_printers(self.s, self.host)
        pick, why = choose(found, self.serial, self.host)
        if pick is None:
            if self.host and not found:
                raise RuntimeError(
                    f"Could not read the serial number from the printer at {self.host} (tried its control port "
                    "8899 and UDP discovery). Enter the serial number in the settings; it is on the printer's "
                    "LAN Mode screen."
                )
            raise RuntimeError(why)
        if not (pick.serial or self.serial):
            raise RuntimeError("The printer did not report a serial number; set it in the settings")
        self.host, self.serial = pick.ip, self.serial or pick.serial
        log.info("Found %s '%s' at %s", pick.model, pick.name, pick.ip)

    CAMERA_PROBE_EVERY = 600.0

    async def _detect_camera(self, info: Any) -> str:
        """Look for a camera on a printer that does not report one: at most every ten minutes, never when it says it has one.

        The library's probe asks the camera for its stream, and many cameras serve only one viewer at a time, so probing on
        every poll (every few seconds) kept taking the camera away from the person trying to watch it.
        """
        if getattr(info, "has_camera", False):
            return ""                                           # it has one: the usual address is used (see _camera_url)
        url, at = self._detected_camera
        if time.monotonic() - at < self.CAMERA_PROBE_EVERY:
            return url
        try:
            url = await self._client.detect_camera_stream()
        except Exception:  # camera is optional
            url = ""
        self._detected_camera = (url, time.monotonic())
        return url

    def _with_camera_option(self, st: dict[str, Any]) -> dict[str, Any]:
        """A camera set in the options is offered even if the printer itself reports none."""
        if self.s.camera_url and isinstance(st.get("caps"), dict):
            st["caps"]["camera"] = True
        return st

    def _camera_url(self, info: Any) -> str:
        """Only ever proxy a stream on the printer itself (no SSRF via a crafted URL)."""
        if self.s.camera_url:                                  # set by the administrator in the options, so it may be another device
            return self.s.camera_url
        default = f"http://{self.host}:8080/?action=stream"
        url = getattr(info, "camera_stream_url", "") or ""
        try:
            u = urlparse(url)
            if u.scheme == "http" and u.hostname == self.host:
                return url
        except ValueError:
            pass
        return default if (url or getattr(info, "has_camera", False)) else ""      # a printer that has a camera but gives no address: the usual one

    def _record(self, st: dict[str, Any]) -> None:
        t = st["temps"]
        self._history.append(
            {
                "t": int(time.time()),
                "nozzle": t["nozzle"]["current"],
                "nozzle_target": t["nozzle"]["target"],
                "bed": t["bed"]["current"],
                "bed_target": t["bed"]["target"],
                "chamber": (t["chamber"] or {}).get("current"),
                "progress": st["progress"],
            }
        )
        if time.time() - self._last_save > 60:  # persist about once a minute, so a restart keeps the chart
            self._last_save = time.time()
            self._store.save_history(list(self._history))

    @staticmethod
    def _sanitize(i: Any) -> dict[str, Any]:
        """Whitelist of fields sent to the browser. Never add ip/mac/serial/codes here."""

        def temp(x: Any) -> dict[str, float]:
            return {"current": round(float(x.current), 1), "target": round(float(x.set), 1)}

        station = None
        if getattr(i, "has_matl_station", False) and i.matl_station_info:
            m = i.matl_station_info
            station = {
                "current_slot": m.current_slot,
                "loading_slot": m.current_load_slot,
                "slots": [
                    {
                        "id": s.slot_id,
                        "name": s.material_name,
                        "color": s.material_color,
                        "has_filament": s.has_filament,
                    }
                    for s in m.slot_infos
                ],
            }
        state = getattr(i.machine_state, "value", str(i.machine_state))
        return {
            "connected": True,
            "error": "",
            "updated_at": int(time.time()),
            "name": i.name,
            "model": i.model or ("AD5X" if i.is_ad5x else ""),
            "firmware": i.firmware_version,
            "state": state,
            "status": i.status,
            "error_code": i.error_code,
            "progress": round(float(i.print_progress) * 100, 1),
            "file": i.print_file_name,
            "layer": i.current_print_layer,
            "total_layers": i.total_print_layers,
            "elapsed_s": i.print_duration,
            "remaining_s": int(i.estimated_time) if state == "printing" else None,
            "eta": i.print_eta,
            "speed_adjust": i.print_speed_adjust,
            "z_offset": round(float(i.z_axis_compensation), 3),
            "temps": {
                "nozzle": temp(i.extruder),
                "bed": temp(i.print_bed),
                # The AD5X has no heated chamber but reports 0 rather than "none", so never show one for it.
                "chamber": temp(i.chamber) if i.has_chamber_sensor and i.chamber and not i.is_ad5x else None,
            },
            "fans": {
                "cooling": i.cooling_fan_speed,
                "chamber": i.chamber_fan_speed,
                "external_on": i.external_fan_on,
                "internal_on": i.internal_fan_on,
            },
            "led": i.lights_on,
            "door_open": i.door_open if i.has_door_sensor else None,
            "tvoc": i.tvoc if i.is_pro else None,
            # Estimates scaled by print progress, i.e. used so far. The length is omitted: it did not match the weight.
            "filament": {"type": i.filament_type, "weight_g": round(i.est_weight, 1)},
            "station": station,
            "lifetime": {"print_time": i.formatted_total_run_time, "filament_m": round(i.cumulative_filament, 1)},
            "disk_free": i.free_disk_space,
            "caps": {
                "ad5x": i.is_ad5x,
                "creator5": i.is_creator5 or i.is_creator5_pro,
                "camera": bool(i.has_camera or i.camera_stream_url),
                "pro": i.is_pro,
            },
        }

    # -- reads
    def status(self) -> dict[str, Any]:
        return self._status

    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    def prints(self, limit: int = 50) -> dict[str, Any]:
        return self._store.prints(limit)

    def all_prints(self) -> list[dict[str, Any]]:
        return self._store.all_prints()

    def load_snapshot(self, ts: int) -> bytes | None:
        return self._store.load_snapshot(ts)

    async def _take_snapshot(self, rec: dict[str, Any]) -> None:
        """A print ended: keep one camera picture of it (if there is a camera)."""
        url = self.camera_url
        if url and rec.get("ended"):
            hub = getattr(self, "camera_hub", None)
            data = (hub.latest_frame() if hub is not None else None) or await capture_jpeg(url)     # never a second connection to a one-viewer camera
            if data:
                self._store.save_snapshot(rec["ended"], data)

    async def _progress_picture(self) -> bytes | None:
        """One camera picture for the print's progress strip; shares the camera connection with anyone watching (never opens a second one)."""
        url = self.camera_url
        if not url:
            return None
        hub = getattr(self, "camera_hub", None)
        try:
            return await hub.frame(url, wait=4.0) if hub is not None else await capture_jpeg(url)
        except CameraUnavailable:
            return None

    def prints_summary(self) -> dict[str, Any]:
        return self._store.summary()

    def save_preview(self, name: str, blob: bytes) -> None:
        self._store.save_preview(name, blob)

    def load_preview(self, name: str) -> bytes | None:
        return self._store.load_preview(name)

    def has_preview(self, name: str) -> bool:
        return self._store.has_preview(name)

    def clear_prints(self) -> None:
        self._store.clear_prints()

    async def files(self) -> list[dict[str, Any]]:
        c = self._client
        if c is None:
            return self._files_cache
        out: dict[str, dict[str, Any]] = {}
        try:
            for e in await c.files.get_recent_file_list():
                if not e.gcode_file_name:
                    continue
                out[e.gcode_file_name] = {
                    "name": e.gcode_file_name,
                    "print_time_s": e.printing_time or None,
                    "weight_g": e.total_filament_weight,
                    "multicolor": bool(e.use_matl_station),
                    "tools": [
                        {"tool_id": t.tool_id, "color": t.material_color, "material": t.material_name, "slot_id": t.slot_id,
                         "weight_g": t.filament_weight}
                        for t in (e.gcode_tool_datas or [])
                    ],
                }
        except Exception as err:
            log.warning("recent file list failed: %s", self._scrub(str(err)))
        listed = False
        try:
            full = await c.files.get_file_list()
            listed = True
            for name in full:
                out.setdefault(name, {"name": name, "print_time_s": None, "weight_g": None, "multicolor": False, "tools": []})
            for gone in list(self._deleted):
                if gone in full:
                    self._deleted.discard(gone)               # it is back on the printer (uploaded again): show it
                else:
                    out.pop(gone, None)                       # the printer's "recent files" list can lag behind a deletion
        except Exception as err:
            log.info("file list failed: %s", self._scrub(str(err)))
        if out or listed:
            self._files_cache = sorted(out.values(), key=lambda f: f["name"].lower())
        return self._files_cache

    # Forms of the printer's file path to try, in this order. Experimental: no delete command is documented for this printer, so
    # every attempt is checked against the printer's own list afterwards and only a file that is really gone counts as deleted.
    DELETE_ATTEMPTS = ("~M30 /data/{name}", "~M30 0:/user/{name}")

    async def delete_file(self, name: str) -> dict[str, Any]:
        """Ask the printer to delete a stored file and check that it really went. Never reports success without proof."""
        c = self._need_client()
        if not valid_file_name(name):
            raise CommandError("That file name cannot be sent to the printer")
        if name not in {f["name"] for f in await self.files()}:
            raise CommandError("The printer does not list that file")
        tried: list[str] = []
        for template in self.DELETE_ATTEMPTS:
            cmd = template.format(name=name)
            tried.append(template.replace("{name}", "<file>"))
            try:
                reply = await c.tcp_client.send_command_async(cmd)
            except Exception as err:
                log.info("Delete attempt %r failed: %s", tried[-1], err.__class__.__name__)
                continue
            try:
                still_there = name in await c.files.get_file_list()
            except Exception as err:
                raise CommandError("Could not read the printer's file list to check the result") from err
            log.info("Delete attempt %r: printer said %r; file %s", tried[-1], str(reply or "")[:60].strip(), "still there" if still_there else "gone")
            if not still_there:
                self._deleted.add(name)
                await self.files()
                return {"deleted": True, "tried": tried}
        return {"deleted": False, "tried": tried}

    def known_files(self) -> list[dict[str, Any]]:
        """The file list as last read from the printer (no request is made)."""
        return self._files_cache

    async def thumbnail(self, name: str) -> bytes | None:
        if self._client is None:
            return None
        return await self._client.files.get_gcode_thumbnail(name)

    # -- commands
    def _need_client(self) -> Any:
        if self._client is None:
            raise CommandError("Printer is not connected")
        return self._client

    async def _done(self, ok: bool) -> bool:
        self._wake.set()
        return bool(ok)

    async def pause(self) -> bool:
        return await self._done(await self._need_client().job_control.pause_print_job())

    async def resume(self) -> bool:
        return await self._done(await self._need_client().job_control.resume_print_job())

    async def cancel(self) -> bool:
        return await self._done(await self._need_client().job_control.cancel_print_job())

    async def clear_platform(self) -> bool:
        return await self._done(await self._need_client().job_control.clear_platform())

    async def set_led(self, on: bool) -> bool:
        c = self._need_client()
        return await self._done(await (c.control.set_led_on() if on else c.control.set_led_off()))

    async def _printer_ctl(self, **override: Any) -> bool:
        """Change one live-tuning value without disturbing the others.

        The printer's live-tuning command (z offset, print speed, chamber fan, cooling fan) always carries all
        four values and the library fills any it is not given with defaults (z offset 0, fans 100%). Calling
        e.g. set_speed_override on its own would therefore reset the Z offset and both fans mid-print. So we
        send the current value of everything we are not changing.
        """
        c = self._need_client()
        st = self._status
        fans = st.get("fans") or {}
        vals: dict[str, Any] = {
            "z_offset": float(st.get("z_offset") or 0.0),
            "print_speed": int(st.get("speed_adjust") or 100),
            "chamber_fan_speed": int(fans.get("chamber") or 0),
            "cooling_fan_speed": int(fans.get("cooling") or 0),
        }
        vals.update(override)
        ok = await c.control._send_printer_control_cmd(**vals)
        if ok:  # the next command, before the next poll, must start from these values
            st["z_offset"], st["speed_adjust"] = vals["z_offset"], vals["print_speed"]
            st["fans"] = {**fans, "chamber": vals["chamber_fan_speed"], "cooling": vals["cooling_fan_speed"]}
        return await self._done(ok)

    async def set_speed(self, percent: int) -> bool:
        return await self._printer_ctl(print_speed=percent)

    async def set_fan(self, fan: str, percent: int) -> bool:
        return await self._printer_ctl(**{"cooling_fan_speed" if fan == "cooling" else "chamber_fan_speed": percent})

    async def set_temp(self, target: str, value: int) -> bool:
        tc = self._need_client().temp_control
        if target == "nozzle":
            ok = await (tc.set_extruder_temp(value) if value else tc.cancel_extruder_temp())
        else:
            ok = await (tc.set_bed_temp(value) if value else tc.cancel_bed_temp())
        return await self._done(ok)

    async def upload(self, path: str, start: bool, leveling: bool, tools: list[dict[str, Any]], mapping: dict[int, int]) -> bool:
        """Send a staged file to the printer (and optionally start it)."""
        from flashforge.models import AD5XMaterialMapping, AD5XUploadParams

        c = self._need_client()
        caps = self._status.get("caps", {})
        if caps.get("creator5"):
            raise CommandError("Uploading is not supported on Creator 5 series printers")
        if not caps.get("ad5x"):
            return await self._done(await c.job_control.upload_file(path, start, leveling))
        slots = {s["id"]: s for s in (self._status.get("station") or {}).get("slots", [])}
        maps = []
        for tool in tools or [{"tool_id": 0, "color": "", "material": ""}]:
            slot = slots.get(mapping.get(tool["tool_id"]))
            if slot is None or not slot["has_filament"]:
                raise CommandError(f"Tool {tool['tool_id'] + 1} needs a loaded slot")
            slot_color = slot["color"] if _HEX6.match(slot["color"] or "") else "#FFFFFF"
            tool_color = tool["color"] if _HEX6.match(tool.get("color") or "") else slot_color
            maps.append(AD5XMaterialMapping(
                tool_id=tool["tool_id"], slot_id=slot["id"], material_name=slot["name"] or tool.get("material") or "PLA",
                tool_material_color=tool_color, slot_material_color=slot_color))
        params = AD5XUploadParams(
            file_path=path, start_print=start, leveling_before_print=leveling, flow_calibration=False,
            first_layer_inspection=False, time_lapse_video=False, material_mappings=maps)
        return await self._done(await c.job_control.upload_file_ad5x(params))

    async def configure_slot(self, slot: int, material: str, color: str) -> bool:
        """Set a material-station slot's material and color label. Moves no filament."""
        if not self._status.get("station"):
            raise CommandError("This printer has no material station")
        return await self._done(await self._need_client().control.configure_slot(slot, material, color))

    async def start_print(self, name: str, leveling: bool, mapping: dict[int, int]) -> bool:
        from flashforge.models import AD5XLocalJobParams, AD5XMaterialMapping, AD5XSingleColorJobParams

        c = self._need_client()
        st = self._status
        if st.get("caps", {}).get("creator5"):
            raise CommandError("Starting local prints on Creator 5 series is not supported over the local API")
        if not st.get("caps", {}).get("ad5x"):
            return await self._done(await c.job_control.print_local_file(name, leveling))

        entry = next((f for f in self._files_cache if f["name"] == name), None)
        if not entry or not entry["multicolor"]:
            return await self._done(
                await c.job_control.start_ad5x_single_color_job(AD5XSingleColorJobParams(file_name=name, leveling_before_print=leveling))
            )

        slots = {s["id"]: s for s in (st.get("station") or {}).get("slots", [])}
        maps = []
        for tool in entry["tools"]:
            slot_id = mapping.get(tool["tool_id"])
            slot = slots.get(slot_id)
            if slot is None or not slot["has_filament"]:
                raise CommandError(f"Tool {tool['tool_id'] + 1} needs a loaded slot")
            maps.append(
                AD5XMaterialMapping(
                    tool_id=tool["tool_id"],
                    slot_id=slot_id,
                    material_name=slot["name"] or tool["material"] or "PLA",
                    tool_material_color=tool["color"],
                    slot_material_color=slot["color"],
                )
            )
        if not maps:
            raise CommandError("No material mapping available for this file")
        return await self._done(
            await c.job_control.start_ad5x_multi_color_job(
                AD5XLocalJobParams(file_name=name, leveling_before_print=leveling, material_mappings=maps)
            )
        )


# --------------------------------------------------------------------------- mock


def _png(w: int, h: int, c1: tuple[int, int, int], c2: tuple[int, int, int]) -> bytes:
    rows = b""
    for y in range(h):
        f = y / max(h - 1, 1)
        px = bytes(int(a + (b - a) * f) for a, b in zip(c1, c2)) * w
        rows += b"\x00" + px

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


class MockBackend:
    """Simulates an AD5X so the UI and API can be run and tested without hardware."""

    camera_url = ""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._t0 = time.time()
        self._task: asyncio.Task | None = None
        self._history: deque[dict[str, Any]] = deque(self._store_history(settings), maxlen=HISTORY_LEN)
        self.state = "printing"
        self.progress = 0.42
        self.file = "benchy_4color.gcode"
        self.nozzle = 215.0
        self.nozzle_t = 215.0
        self.bed = 60.0
        self.bed_t = 60.0
        self.led = True
        self.speed = 100
        self.total_layers = 240
        self.calls: list[tuple] = []
        self.health = StorageHealth(bool(settings.data_dir))
        self._store = self.store = DataStore(settings.data_dir or None, health=self.health)
        self.spools = SpoolStore(settings.data_dir or None, settings.spool_low_g, health=self.health)
        self.maintenance = MaintenanceStore(self._store)
        self.queue = QueueStore(self._store)
        self._ha = HomeAssistant(settings.ha_token, settings.ha_api, spools=self.spools, low_g=settings.spool_low_g, maintenance=self.maintenance)
        self._jobs = JobTracker(Notifier(settings.webhook_url), self._store, settings.cooled_below, settings.stall_minutes, spools=self.spools, ha=self._ha, maintenance=self.maintenance,
                               kwh_price=settings.kwh_price, printer_watts=settings.printer_watts, snapshot=self._take_snapshot,
                               picture=self._progress_picture, picture_minutes=settings.progress_minutes)
        self.fans = {"cooling": 100, "chamber": 0}
        self._layer_cache: dict[str, int] = {}
        self.slots = [
            {"id": 1, "name": "PLA", "color": "#e5483d", "has_filament": True},
            {"id": 2, "name": "PLA", "color": "#2f7de1", "has_filament": True},
            {"id": 3, "name": "PETG", "color": "#f2c230", "has_filament": True},
            {"id": 4, "name": "", "color": "", "has_filament": False},
        ]
        self._files = [
            {"name": "benchy_4color.gcode", "print_time_s": 5400, "weight_g": 21.5, "multicolor": True,
             "tools": [{"tool_id": 0, "color": "#ff0000", "material": "PLA", "slot_id": 1, "weight_g": 12.5}, {"tool_id": 1, "color": "#0000ff", "material": "PLA", "slot_id": 2, "weight_g": 9.0}]},
            {"name": "calibration_cube.gcode", "print_time_s": 1500, "weight_g": 6.0, "multicolor": False, "tools": []},
            {"name": "phone_stand <b>test</b>.gcode", "print_time_s": 9000, "weight_g": 38.0, "multicolor": False, "tools": []},
        ]

    @staticmethod
    def _store_history(settings: Settings) -> list[dict[str, Any]]:
        return DataStore(settings.data_dir or None).load_history()

    async def start(self) -> None:
        self._task = asyncio.create_task(self._tick(), name="mock-tick")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._store.save_history(list(self._history))
        await self._ha.shutdown()

    def prints(self, limit: int = 50) -> dict[str, Any]:
        return self._store.prints(limit)

    def all_prints(self) -> list[dict[str, Any]]:
        return self._store.all_prints()

    def load_snapshot(self, ts: int) -> bytes | None:
        return self._store.load_snapshot(ts)

    async def _take_snapshot(self, rec: dict[str, Any]) -> None:
        """A print ended: keep one camera picture of it (if there is a camera)."""
        url = self.camera_url
        if url and rec.get("ended"):
            hub = getattr(self, "camera_hub", None)
            data = (hub.latest_frame() if hub is not None else None) or await capture_jpeg(url)     # never a second connection to a one-viewer camera
            if data:
                self._store.save_snapshot(rec["ended"], data)

    async def _progress_picture(self) -> bytes | None:
        """One camera picture for the print's progress strip; shares the camera connection with anyone watching (never opens a second one)."""
        url = self.camera_url
        if not url:
            return None
        hub = getattr(self, "camera_hub", None)
        try:
            return await hub.frame(url, wait=4.0) if hub is not None else await capture_jpeg(url)
        except CameraUnavailable:
            return None

    def prints_summary(self) -> dict[str, Any]:
        return self._store.summary()

    def save_preview(self, name: str, blob: bytes) -> None:
        self._store.save_preview(name, blob)

    def load_preview(self, name: str) -> bytes | None:
        return self._store.load_preview(name)

    def has_preview(self, name: str) -> bool:
        return self._store.has_preview(name)

    def clear_prints(self) -> None:
        self._store.clear_prints()

    async def set_fan(self, fan: str, percent: int) -> bool:
        self.calls.append(("fan", fan, percent))
        self.fans[fan] = percent
        return True

    async def _tick(self) -> None:
        while True:
            self._step(self.s.poll_seconds)
            st = self.status()
            self._jobs.process(st)
            self._ha.schedule(st)
            t = st["temps"]
            self._history.append(
                {"t": int(time.time()), "nozzle": t["nozzle"]["current"], "nozzle_target": t["nozzle"]["target"],
                 "bed": t["bed"]["current"], "bed_target": t["bed"]["target"], "chamber": None, "progress": st["progress"]}
            )
            await asyncio.sleep(self.s.poll_seconds)

    def _step(self, dt: float) -> None:
        if self.state == "printing":
            self.progress = min(1.0, self.progress + dt / 1800)
            if self.progress >= 1.0:
                self.state = "completed"
                self.nozzle_t = self.bed_t = 0
        for attr, tgt in (("nozzle", "nozzle_t"), ("bed", "bed_t")):
            cur, goal = getattr(self, attr), getattr(self, tgt) or 25.0
            setattr(self, attr, cur + (goal - cur) * 0.3 + random.uniform(-0.3, 0.3))

    def _layers_for(self, name: str) -> int:
        """Layer count of the file being printed: from its saved drawing if it has one, else a default."""
        if name in self._layer_cache:
            return self._layer_cache[name]
        blob = self._store.load_preview(name) if name else None
        if not blob:
            return self.total_layers          # not cached: the drawing may be saved a moment later
        import gzip
        import json

        self._layer_cache[name] = n = int(json.loads(gzip.decompress(blob))["layer_count"])
        return n

    def status(self) -> dict[str, Any]:
        printing = self.state in {"printing", "paused"}
        total = self._layers_for(self.file)
        layer = int(self.progress * total) if printing else 0
        return {
            "connected": True, "error": "", "updated_at": int(time.time()),
            "name": "AD5X (mock)", "model": "AD5X", "firmware": "3.1.8",
            "state": self.state, "status": self.state.upper(), "error_code": "",
            "progress": round(self.progress * 100, 1) if printing else 0.0,
            "file": self.file if printing else "", "layer": layer, "total_layers": total if printing else 0,
            "elapsed_s": int(self.progress * 5400), "remaining_s": int((1 - self.progress) * 5400) if self.state == "printing" else None,
            "eta": "00:52", "speed_adjust": self.speed, "z_offset": 0.0,
            "temps": {"nozzle": {"current": round(self.nozzle, 1), "target": self.nozzle_t},
                      "bed": {"current": round(self.bed, 1), "target": self.bed_t}, "chamber": None},
            "fans": {**self.fans, "external_on": False, "internal_on": False},
            "led": self.led, "door_open": None, "tvoc": None,
            "filament": {"type": "PLA", "weight_g": 9.1},
            "station": {"current_slot": 1, "loading_slot": 0, "slots": self.slots},
            "lifetime": {"print_time": "412h:30m", "filament_m": 9120.5}, "disk_free": "5.31",
            "caps": {"ad5x": True, "creator5": False, "camera": bool(self.camera_url), "pro": False},
        }

    def history(self) -> list[dict[str, Any]]:
        return list(self._history)

    async def files(self) -> list[dict[str, Any]]:
        return self._files

    def known_files(self) -> list[dict[str, Any]]:
        return self._files

    printer_message = ""
    camera_started = False

    async def start_camera(self) -> bool:
        self.calls.append(("camera_start",))
        self.camera_started = True
        return True

    def last_printer_message(self, max_age: float = 15.0) -> str:
        return self.printer_message

    async def delete_file(self, name: str) -> dict[str, Any]:
        if not valid_file_name(name) or name not in {f["name"] for f in self._files}:
            raise CommandError("The printer does not list that file")
        self.calls.append(("delete_file", name))
        if getattr(self, "delete_works", True):
            self._files = [f for f in self._files if f["name"] != name]
            return {"deleted": True, "tried": ["~M30 /data/<file>"]}
        return {"deleted": False, "tried": ["~M30 /data/<file>", "~M30 0:/user/<file>"]}

    async def thumbnail(self, name: str) -> bytes | None:
        seed = sum(map(ord, name))
        return _png(96, 96, (40 + seed % 90, 60, 120), (220, 180 - seed % 60, 70))

    async def pause(self) -> bool:
        self.calls.append(("pause",))
        if self.state != "printing":
            return False
        self.state = "paused"
        return True

    async def resume(self) -> bool:
        self.calls.append(("resume",))
        if self.state != "paused":
            return False
        self.state = "printing"
        return True

    async def cancel(self) -> bool:
        self.calls.append(("cancel",))
        self.state, self.progress, self.nozzle_t, self.bed_t = "cancelled", 0.0, 0, 0
        return True

    async def clear_platform(self) -> bool:
        self.calls.append(("clear",))
        self.state = "ready"
        return True

    async def set_led(self, on: bool) -> bool:
        self.calls.append(("led", on))
        self.led = on
        return True

    async def set_speed(self, percent: int) -> bool:
        self.calls.append(("speed", percent))
        self.speed = percent
        return True

    async def set_temp(self, target: str, value: int) -> bool:
        self.calls.append(("temp", target, value))
        setattr(self, "nozzle_t" if target == "nozzle" else "bed_t", float(value))
        return True

    async def upload(self, path: str, start: bool, leveling: bool, tools: list[dict[str, Any]], mapping: dict[int, int]) -> bool:
        from pathlib import Path

        slots = {s["id"]: s for s in self.slots}
        for t in tools or [{"tool_id": 0}]:
            s = slots.get(mapping.get(t["tool_id"]))
            if not s or not s["has_filament"]:
                raise CommandError(f"Tool {t['tool_id'] + 1} needs a loaded slot")
        name = Path(path).name
        self.calls.append(("upload", name, start, leveling, dict(mapping), Path(path).read_bytes()[:16]))
        if not any(f["name"] == name for f in self._files):
            self._files.append({"name": name, "print_time_s": None, "weight_g": None, "multicolor": bool(tools), "tools": []})
        if start:
            self.file, self.state, self.progress = name, "printing", 0.0
            self.nozzle_t, self.bed_t = 215.0, 60.0
        return True

    async def configure_slot(self, slot: int, material: str, color: str) -> bool:
        self.calls.append(("slot", slot, material, color))
        s = next(x for x in self.slots if x["id"] == slot)
        s["name"], s["color"] = material, color
        return True

    async def start_print(self, name: str, leveling: bool, mapping: dict[int, int]) -> bool:
        self.calls.append(("print", name, leveling, dict(mapping)))
        entry = next((f for f in self._files if f["name"] == name), None)
        if entry and entry["multicolor"]:
            slots = {s["id"]: s for s in self.slots}
            for t in entry["tools"]:
                s = slots.get(mapping.get(t["tool_id"]))
                if not s or not s["has_filament"]:
                    raise CommandError(f"Tool {t['tool_id'] + 1} needs a loaded slot")
        self.file, self.state, self.progress = name, "printing", 0.0
        self.nozzle_t, self.bed_t = 215.0, 60.0
        return True


def make_backend(settings: Settings) -> Backend:
    return MockBackend(settings) if settings.mock else RealBackend(settings)
