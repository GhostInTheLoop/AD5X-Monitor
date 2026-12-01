"""Home Assistant entities and events.

When the add-on runs inside Home Assistant it can talk to Home Assistant's own API (the add-on needs
``homeassistant_api: true``). This module uses that to

* publish the printer as sensors (``sensor.ad5x_status``, ``sensor.ad5x_progress`` ...), so dashboards and automations
  can use it without any extra setup, and
* fire an event for every job alert (``ad5x_monitor_finished`` ...), usable as an automation trigger.

Nothing flows the other way: Home Assistant cannot control the printer through this. The Supervisor token is only
ever sent to the configured Home Assistant API address, and never logged.

Entities created through this API have no unique ID (they cannot be renamed in the UI) and Home Assistant forgets
them when it restarts, so every entity is pushed again every ``refresh_s`` seconds.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp

log = logging.getLogger("ffdash.hass")

DEFAULT_API = "http://supervisor/core/api"
ACTIVE = {"heating", "calibrating", "printing", "paused", "pausing"}
_EVENT_NAME = re.compile(r"^[a-z][a-z_]{1,40}$")
_ENTITY_ID = re.compile(r"^(sensor|binary_sensor)\.ad5x_[a-z0-9_]{1,40}$")
BACKOFF_S = 60.0


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).replace(microsecond=0).isoformat()


def entities(st: dict[str, Any], spools: Any = None, low_g: float = 0.0, maintenance: Any = None) -> dict[str, tuple[str, dict[str, Any]]]:
    """Describe the printer as Home Assistant entities: ``{entity_id: (state, attributes)}``."""
    online = bool(st.get("connected"))
    state = str(st.get("state") or "unknown") if online else "offline"
    active = online and state in ACTIVE
    temps = st.get("temps") or {}
    out: dict[str, tuple[str, dict[str, Any]]] = {}

    def num(value: Any, digits: int = 1) -> str:
        if not online or value is None:
            return "unavailable" if not online else "unknown"
        try:
            return str(round(float(value), digits)).removesuffix(".0")
        except (TypeError, ValueError):
            return "unknown"

    def put(eid: str, value: str, name: str, **attrs: Any) -> None:
        if not _ENTITY_ID.match(eid):
            raise ValueError(f"not a valid entity id: {eid}")
        out[eid] = (value, {"friendly_name": f"AD5X {name}", **{k: v for k, v in attrs.items() if v is not None}})

    put("sensor.ad5x_status", state, "Status", icon="mdi:printer-3d", file=st.get("file") or "", model=st.get("model") or "",
        firmware=st.get("firmware") or "", error_code=st.get("error_code") or "")
    put("sensor.ad5x_progress", num(st.get("progress") if active or state == "completed" else 0), "Progress",
        unit_of_measurement="%", state_class="measurement", icon="mdi:progress-clock")
    put("sensor.ad5x_current_file", (st.get("file") or "none") if online else "unavailable", "Current file", icon="mdi:file-cog")
    put("sensor.ad5x_layer", num(st.get("layer") if active else 0, 0), "Layer", state_class="measurement", icon="mdi:layers",
        total_layers=st.get("total_layers") or 0)
    for key, name in (("nozzle", "Nozzle temperature"), ("bed", "Bed temperature")):
        t = temps.get(key) or {}
        put(f"sensor.ad5x_{key}_temperature", num(t.get("current")), name, device_class="temperature", unit_of_measurement="°C",
            state_class="measurement", target=t.get("target"))
    elapsed, remaining = st.get("elapsed_s"), st.get("remaining_s")
    put("sensor.ad5x_elapsed_time", num(elapsed / 60 if active and elapsed is not None else 0, 0), "Elapsed time",
        device_class="duration", unit_of_measurement="min", state_class="measurement")
    put("sensor.ad5x_time_remaining", num(remaining / 60 if remaining is not None else None, 0), "Time remaining",
        device_class="duration", unit_of_measurement="min", state_class="measurement")
    ends = "unavailable" if not online else "unknown"
    if online and remaining is not None and state == "printing":
        ends = _iso(float(st.get("updated_at") or time.time()) + float(remaining))
    put("sensor.ad5x_end_time", ends, "Estimated end", device_class="timestamp", icon="mdi:clock-end")

    put("binary_sensor.ad5x_online", "on" if online else "off", "Online", device_class="connectivity")
    put("binary_sensor.ad5x_printing", "on" if online and state == "printing" else "off", "Printing", icon="mdi:printer-3d-nozzle")
    put("binary_sensor.ad5x_problem", "on" if online and (state == "error" or bool(st.get("error_code"))) else "off", "Problem",
        device_class="problem", error_code=st.get("error_code") or "")

    if maintenance is not None:                                     # print hours and whether any maintenance job is due
        view = maintenance.view()
        put("sensor.ad5x_print_hours", num(view["total_h"]), "Print hours", device_class="duration", unit_of_measurement="h",
            state_class="total_increasing", icon="mdi:timer-cog-outline")
        due = [t["name"] for t in view["tasks"] if t["state"] == "overdue"]
        put("binary_sensor.ad5x_maintenance_due", "on" if due else "off", "Maintenance due", device_class="problem", icon="mdi:wrench-clock",
            jobs=due)
    slots = (st.get("station") or {}).get("slots") or []
    any_low = False
    for s in slots:
        sid = int(s.get("id") or 0)
        if not 1 <= sid <= 4:
            continue
        spool = spools.in_slot(sid) if spools is not None else None
        remaining_g = spool.get("remaining_g") if spool else None
        low = bool(spool) and low_g > 0 and remaining_g is not None and remaining_g <= low_g
        any_low = any_low or low
        value = "unavailable" if not online else ((s.get("name") or "filament") if s.get("has_filament") else "empty")
        put(f"sensor.ad5x_slot_{sid}", value, f"Slot {sid}", icon="mdi:printer-3d-nozzle-outline", color=s.get("color") or "",
            has_filament=bool(s.get("has_filament")), spool=(spool.get("name") or "") if spool else "",
            grams_left=remaining_g, low=low)
    if slots:
        put("binary_sensor.ad5x_spool_low", "on" if any_low else "off", "Spool low", device_class="problem", icon="mdi:spool")
    return out


class HomeAssistant:
    """Pushes entities and events to Home Assistant. Every failure is logged (without the token) and swallowed."""

    def __init__(self, token: str = "", api: str = DEFAULT_API, spools: Any = None, low_g: float = 0.0,
                 refresh_s: float = 60.0, clock: Any = time.monotonic, maintenance: Any = None) -> None:
        self.token = token or ""
        self.api = (api or DEFAULT_API).rstrip("/")
        self.spools, self.low_g, self.refresh_s, self._clock = spools, low_g, refresh_s, clock
        self.maintenance = maintenance
        self._sent: dict[str, str] = {}
        self._full_at = -1e9
        self._retry_at = 0.0
        self._busy = False
        self._ok: bool | None = None          # last outcome, so that only changes are logged
        self._tasks: set[asyncio.Future] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    # ---- scheduling (called from synchronous code inside the event loop)
    def schedule(self, st: dict[str, Any]) -> None:
        if not self.enabled or self._busy:
            return
        try:
            task = asyncio.get_running_loop().create_task(self.publish(st))
        except RuntimeError:                     # no event loop (should not happen): nothing to do
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self, timeout: float = 3.0) -> None:
        """Show the entities as unavailable while the add-on is stopped (best effort)."""
        if not self.enabled:
            return
        for t in list(self._tasks):
            t.cancel()
        try:
            await asyncio.wait_for(self.publish({"connected": False}, force=True), timeout)
        except (asyncio.TimeoutError, Exception):
            pass

    # ---- entities
    async def publish(self, st: dict[str, Any], force: bool = False) -> int:
        """Push the entities that changed (all of them when a refresh is due). Returns how many were sent."""
        if not self.enabled or (self._clock() < self._retry_at and not force):
            return 0
        self._busy = True
        sent = 0
        try:
            now = self._clock()
            full = force or now - self._full_at >= self.refresh_s
            todo = {}
            for eid, (value, attrs) in entities(st, self.spools, self.low_g, self.maintenance).items():
                key = json.dumps([value, attrs], sort_keys=True, default=str)
                if full or self._sent.get(eid) != key:
                    todo[eid] = (key, {"state": value, "attributes": attrs})
            if not todo:
                return 0
            async with self._session() as session:
                for eid, (key, body) in todo.items():
                    if await self._post(session, f"/states/{eid}", body):
                        self._sent[eid] = key
                        sent += 1
                    else:
                        self._retry_at = self._clock() + BACKOFF_S
                        break
            if sent == len(todo) and full:
                self._full_at = now
            return sent
        finally:
            self._busy = False

    # ---- events
    async def fire(self, event: dict[str, Any]) -> bool:
        """Fire ``ad5x_monitor_<event>`` on Home Assistant's event bus with the alert as its data."""
        name = str(event.get("event") or "")
        if not self.enabled or not _EVENT_NAME.match(name):
            return False
        async with self._session() as session:
            return await self._post(session, f"/events/ad5x_monitor_{name}", event)

    # ---- http
    def _session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.token}"}, timeout=aiohttp.ClientTimeout(total=6))

    async def _post(self, session: aiohttp.ClientSession, path: str, body: dict[str, Any]) -> bool:
        try:
            async with session.post(self.api + path, json=body) as r:
                if r.status < 300:
                    self._note(True)
                    return True
                hint = " (does the add-on have Home Assistant API access?)" if r.status in (401, 403) else ""
                self._note(False, f"Home Assistant answered HTTP {r.status}{hint}")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            self._note(False, f"Could not reach Home Assistant: {err.__class__.__name__}")
        return False

    def _note(self, ok: bool, why: str = "") -> None:
        if ok and self._ok is False:
            log.info("Home Assistant entities are updating again")
        elif not ok and self._ok is not False:
            log.warning("%s; will keep trying", why)
        self._ok = ok
