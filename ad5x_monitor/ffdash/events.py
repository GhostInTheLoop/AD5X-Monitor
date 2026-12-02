"""Print alerts: detect job transitions from the status stream and deliver them to a webhook.

Home Assistant's webhook trigger is the intended receiver: the add-on only posts one small JSON message to a
URL you configure, so it needs no access to Home Assistant's API.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("ffdash.events")

ACTIVE = {"heating", "calibrating", "printing", "paused", "pausing"}
ENDED = ("finished", "cancelled", "failed")
ESTIMATE_MAX_PROGRESS = 5.0  # the printer's time estimate is noted only while the print has barely begun (so it is the start-of-print estimate)
COOL_EXPIRY = 4 * 3600       # stop waiting for the bed to cool after this long
RUNOUT_POLLS = 2             # the current slot must be empty on this many consecutive updates
HEATER_DROP_C = 25.0         # a heater this far under its target while printing is a fault, not a fan or a layer change
HEATER_SECONDS = 90.0        # ...if it stays that far under for this long (a normal temperature change recovers sooner)
HEATER_MIN_TARGET = 50.0     # below this the heater is effectively off


def validate_webhook_url(url: str) -> str:
    """Accept only a plain http(s) URL without embedded credentials."""
    url = (url or "").strip()
    if not url:
        return ""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ValueError("The alert webhook must be an http(s) URL without a user name or password")
    return url


class JobEvents:
    """Turns successive printer states into events.

    Job events: started, paused, resumed, finished, cancelled, failed.
    Watchers: cooled (bed below a temperature after a print ended), runout (the slot feeding the print is empty),
    stalled (no progress for a while although "printing"), heater_lost (the nozzle or bed stays well under its target while
    printing). All are conservative: each fires once per occurrence.
    """

    def __init__(self, cooled_below: float = 40.0, stall_minutes: float = 20.0) -> None:
        self.cooled_below, self.stall_minutes = cooled_below, stall_minutes
        self.prev: str | None = None
        self.active = False
        self.file = ""
        self.name = ""
        self.snap: dict[str, Any] = {}  # last numbers seen while a job was active
        self.last_slot = 0              # material-station slot that most recently fed the print
        self._reset_watchers()
        self.cool_pending, self.cool_since = False, 0.0

    def _reset_watchers(self) -> None:
        self.empty: dict[int, int] = {}
        self.runout_sent: set[int] = set()
        self.stall_key: tuple[Any, Any] | None = None
        self.stall_since, self.stall_sent = 0.0, False
        self.estimate_s = 0          # how long the printer said the print would take, noted near its start
        self.cold_since: dict[str, float] = {}
        self.heater_sent: set[str] = set()

    def feed(self, st: dict[str, Any]) -> list[dict[str, Any]]:
        state = st.get("state", "unknown")
        if state in ("unknown", "busy"):  # transient/unknown: neither a start nor an end
            return []
        now = float(st.get("updated_at") or time.time())
        self.name = st.get("name", "") or self.name
        if st.get("file"):
            self.file = st["file"]
        if state in ACTIVE:
            slot = (st.get("station") or {}).get("current_slot") or 0
            if slot:
                self.last_slot = slot
            self.snap = {k: st.get(k, 0) for k in ("progress", "layer", "total_layers", "elapsed_s")}
            self.snap["filament_g"] = (st.get("filament") or {}).get("weight_g", 0)
        names: list[str] = []
        if self.prev is None:  # first sight: remember it, but do not announce a job that was already running
            self.prev, self.active = state, state in ACTIVE
        else:
            prev, self.prev = self.prev, state
            if state in ACTIVE and not self.active:
                self.active = True
                self._reset_watchers()
                self.cool_pending = False
                self.last_slot = (st.get("station") or {}).get("current_slot") or 0
                names.append("started")
            elif self.active:
                if state == "paused" and prev != "paused":
                    names.append("paused")
                elif state == "printing" and prev == "paused":
                    names.append("resumed")
                elif state in ("completed", "cancelled", "error"):
                    names.append({"completed": "finished", "cancelled": "cancelled", "error": "failed"}[state])
                    self.active = False
                elif state == "ready":  # job ended without a recognised final state
                    self.active = False
        if state == "printing" and self.active:
            self._note_estimate(st)
        events = [self.make(n, st) for n in names]
        return events + self._watch(st, now, ended=any(n in ENDED for n in names))

    def _note_estimate(self, st: dict[str, Any]) -> None:
        """Remember how long the printer says this print will take, from the first update that has it while the print has barely begun."""
        if self.estimate_s:
            return
        rem, el, prog = st.get("remaining_s"), st.get("elapsed_s"), st.get("progress")
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (rem, el, prog)) and rem > 0 and el >= 0 and prog <= ESTIMATE_MAX_PROGRESS:
            self.estimate_s = int(el + rem)

    # ---- watchers
    def _watch(self, st: dict[str, Any], now: float, ended: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        state = st.get("state")
        bed = ((st.get("temps") or {}).get("bed")) or {}

        # bed cooled: after a print ends, once, when the bed heater is off and the bed has dropped below the limit
        if ended:
            self.cool_pending, self.cool_since = True, now
        elif self.cool_pending:
            cur, target = bed.get("current"), bed.get("target") or 0
            if state in ACTIVE or target > 0 or now - self.cool_since > COOL_EXPIRY:
                self.cool_pending = False                       # a new job or heating started, or we waited long enough
            elif cur is not None and cur <= self.cooled_below:
                self.cool_pending = False
                out.append(self.make("cooled", st, bed_c=round(float(cur), 1), below_c=self.cooled_below,
                                     minutes=int((now - self.cool_since) // 60)))

        # filament runout: the slot that is feeding the print has no filament, on consecutive updates
        station = st.get("station")
        if self.active and station:
            cur = station.get("current_slot") or 0
            slot = next((x for x in station.get("slots", []) if x.get("id") == cur), None)
            if cur and slot is not None and not slot.get("has_filament"):
                self.empty = {cur: self.empty.get(cur, 0) + 1}
                if self.empty[cur] >= RUNOUT_POLLS and cur not in self.runout_sent:
                    self.runout_sent.add(cur)
                    out.append(self.make("runout", st, slot=cur, material=slot.get("name", ""), color=slot.get("color", "")))
            else:
                self.empty = {}

        # stalled: "printing" but neither progress nor layer has moved for a while (pauses and heating do not count)
        if state == "printing":
            key = (st.get("progress"), st.get("layer"))
            if key != self.stall_key:
                self.stall_key, self.stall_since, self.stall_sent = key, now, False
            elif not self.stall_sent and now - self.stall_since >= self.stall_minutes * 60:
                self.stall_sent = True
                out.append(self.make("stalled", st, minutes=int((now - self.stall_since) // 60)))
        else:
            self.stall_key = None

        # heater lost: while printing, the nozzle or the bed has stayed well under its target (a failed heater, thermistor or wire)
        temps = st.get("temps") or {}
        for heater in ("nozzle", "bed"):
            t = temps.get(heater) or {}
            cur, target = t.get("current"), t.get("target") or 0
            cold = state == "printing" and cur is not None and target >= HEATER_MIN_TARGET and cur < target - HEATER_DROP_C
            if not cold:
                self.cold_since.pop(heater, None)
                self.heater_sent.discard(heater)                 # recovered (or not printing): ready to report the next time
                continue
            since = self.cold_since.setdefault(heater, now)
            if heater not in self.heater_sent and now - since >= HEATER_SECONDS:
                self.heater_sent.add(heater)
                out.append(self.make("heater_lost", st, heater=heater, current_c=round(float(cur), 1), target_c=round(float(target), 1),
                                     seconds=int(now - since)))
        return out

    # ---- payloads
    def make(self, name: str, st: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        """Build an event. With no status (e.g. the printer is unreachable) the last known values are used."""
        st = st or {"state": self.prev, "name": self.name, **self.snap}
        ended = name in ENDED
        snap = self.snap if ended else {}
        out: dict[str, Any] = {
            "event": name, "state": st.get("state"), "printer": st.get("name", "") or self.name, "file": self.file,
            "progress": st.get("progress") or snap.get("progress", 0), "layer": st.get("layer") or snap.get("layer", 0),
            "total_layers": st.get("total_layers") or snap.get("total_layers", 0),
            "elapsed_s": st.get("elapsed_s") or snap.get("elapsed_s", 0), "time": int(time.time()),
        }
        if ended:
            out["filament_g"] = snap.get("filament_g") or (st.get("filament") or {}).get("weight_g", 0)
            if self.estimate_s:
                out["estimated_s"] = self.estimate_s
        if name == "failed":
            out["error_code"] = st.get("error_code", "")
        out.update(extra)
        return out


class Notifier:
    """POSTs events to the webhook. Failures are logged (without the URL) and never raised."""

    def __init__(self, url: str) -> None:
        self.url = url

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    async def send(self, event: dict[str, Any]) -> bool:
        if not self.url:
            return False
        for attempt in (1, 2):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                    async with s.post(self.url, json=event) as r:
                        if r.status < 300:
                            log.info("Sent alert: %s", event["event"])
                            return True
                        log.warning("Alert webhook answered HTTP %s (attempt %d)", r.status, attempt)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                log.warning("Could not deliver alert %r: %s (attempt %d)", event["event"], err.__class__.__name__, attempt)
            if attempt == 1:
                await asyncio.sleep(2)
        return False
