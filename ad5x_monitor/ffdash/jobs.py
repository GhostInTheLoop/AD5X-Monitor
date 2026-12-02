"""Feeds each status update to the job tracker, then records finished prints and sends alerts."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .events import ENDED, JobEvents, Notifier
from .spools import SpoolStore
from .store import DataStore

log = logging.getLogger("ffdash.jobs")

END_RESULT = {"finished": "finished", "cancelled": "cancelled", "failed": "failed"}
TRACE_EVERY = 30.0           # seconds between temperature samples kept for a print's graph
TRACE_MAX = 1200             # beyond this the older half is thinned out (a very long print keeps its whole shape, coarser)
TRACE_STATES = ("heating", "calibrating", "printing", "paused", "pausing")


class JobTracker:
    def __init__(self, notifier: Notifier, store: DataStore, cooled_below: float = 40.0, stall_minutes: float = 20.0,
                 offline_after: float = 120.0, spools: SpoolStore | None = None, ha: Any = None,
                 kwh_price: float = 0.0, printer_watts: float = 0.0, maintenance: Any = None, snapshot: Any = None,
                 picture: Any = None, picture_minutes: float = 0.0) -> None:
        self.spools, self.ha, self.maintenance, self.snapshot = spools, ha, maintenance, snapshot
        self.picture, self.picture_every = picture, max(0.0, float(picture_minutes)) * 60       # progress pictures: an async callable returning a JPEG, and how often
        self._last_picture = 0.0
        self._picture_task: asyncio.Task | None = None
        self.kwh_price, self.printer_watts = kwh_price, printer_watts
        self.events = JobEvents(cooled_below, stall_minutes)
        self.notifier, self.store, self.offline_after = notifier, store, offline_after
        self.lost_since: float | None = None
        self.offline_sent = False
        self.trace: list[list[float]] = []

    def process(self, st: dict[str, Any]) -> None:
        """Called with every successful status update."""
        events = []
        if self.offline_sent:                                  # we told you it was unreachable: say it is back
            minutes = int(((float(st.get("updated_at") or time.time())) - (self.lost_since or 0)) // 60)
            events.append(self.events.make("reconnected", st, minutes=minutes))
        self.lost_since, self.offline_sent = None, False
        fed = self.events.feed(st)
        events += fed
        if any(e["event"] == "started" for e in fed):
            self.trace = []                                   # a new print: its own graph
            self._last_picture = float(st.get("updated_at") or time.time())          # its first progress picture comes after one interval
            self.store.start_progress()
        self._sample_temps(st)
        self._progress_picture(st)
        for ev in events:
            self._dispatch(ev)

    def _progress_picture(self, st: dict[str, Any]) -> None:
        """While printing, take a camera picture every `picture_every` seconds (in the background; never two at once)."""
        t = st.get("updated_at")
        if (not self.picture or self.picture_every <= 0 or st.get("state") != "printing" or isinstance(t, bool) or not isinstance(t, (int, float))
                or t - self._last_picture < self.picture_every or (self._picture_task is not None and not self._picture_task.done())):
            return
        self._last_picture = float(t)
        self._picture_task = asyncio.create_task(self._take_picture(int(t)))

    async def _take_picture(self, t: int) -> None:
        try:
            data = await self.picture()
        except Exception as err:                                  # a camera that will not answer must never disturb the print tracking
            log.info("No progress picture: %s", err.__class__.__name__)
            return
        if data:
            self.store.add_progress_picture(t, data)

    def _sample_temps(self, st: dict[str, Any]) -> None:
        """While a print is running, keep a temperature sample every TRACE_EVERY seconds (for that print's graph)."""
        if st.get("state") not in TRACE_STATES:
            return
        t = st.get("updated_at")
        temps = st.get("temps") or {}
        n, b = temps.get("nozzle") or {}, temps.get("bed") or {}
        if isinstance(t, bool) or not isinstance(t, (int, float)) or (self.trace and t - self.trace[-1][0] < TRACE_EVERY):
            return
        vals = [n.get("current"), n.get("target") or 0, b.get("current"), b.get("target") or 0]
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in vals):
            return
        self.trace.append([int(t)] + [round(float(v), 1) for v in vals])
        if len(self.trace) > TRACE_MAX:
            self.trace = self.trace[::2]

    def link_failed(self, now: float | None = None) -> None:
        """Called on every failed poll. During a print, an outage of a couple of minutes raises one alert."""
        if not self.events.active:
            self.lost_since = None
            return
        now = now or time.time()
        if self.lost_since is None:
            self.lost_since = now
        elif not self.offline_sent and now - self.lost_since >= self.offline_after:
            self.offline_sent = True
            self._dispatch(self.events.make("offline", minutes=int((now - self.lost_since) // 60)))

    def _dispatch(self, ev: dict[str, Any]) -> None:
        follow_ups: list[dict[str, Any]] = []
        filament_cost = 0.0
        used_mapping: dict[str, int] = {}
        if ev["event"] == "started" and self.spools:
            self.spools.bind(ev.get("file", ""))
        if ev["event"] in ENDED and self.spools:
            result = self.spools.apply_end(END_RESULT[ev["event"]], ev.get("progress", 0), ev.get("filament_g", 0),
                                           self.events.last_slot, ev.get("file", ""))
            filament_cost = round(sum(float(u.get("cost") or 0) for u in result["used"]), 2)
            used_mapping = result.get("mapping") or {}
            for spool in result["low"]:                       # a spool just ran low: say so once, after the print's own alert
                label = (spool["name"] or f"{spool['brand']} {spool['material']}").strip()
                follow_ups.append(self.events.make("spool_low", None, spool=label, slot=spool["slot"], material=spool["material"],
                                                   color=spool["color"], remaining_g=spool["remaining_g"], threshold_g=self.spools.low_g,
                                                   purchase_url=spool.get("purchase_url", "")))
        if ev["event"] in ENDED:
            dur = int(ev.get("elapsed_s") or 0)
            rec = {
                "ended": ev["time"], "started": ev["time"] - dur, "file": ev.get("file", ""),
                "result": END_RESULT[ev["event"]], "duration_s": dur, "progress": ev.get("progress", 0),
                "filament_g": ev.get("filament_g", 0),
            }
            if ev.get("estimated_s"):
                rec["estimated_s"] = int(ev["estimated_s"])           # what the printer said it would take, to learn how accurate it is
            if ev["event"] == "failed":
                rec["error_code"] = ev.get("error_code", "")
            if used_mapping:
                rec["mapping"] = used_mapping                     # colour -> slot, so "Print again" can reuse it
            if filament_cost > 0:
                rec["filament_cost"] = filament_cost
            if self.kwh_price > 0 and self.printer_watts > 0 and dur > 0:     # electricity: average draw x time x price per kWh
                rec["energy_cost"] = round(dur / 3600 * self.printer_watts / 1000 * self.kwh_price, 2)
            self.store.add_print(rec)
            self.store.finish_progress(rec["ended"])                            # the pictures taken during it, found again by its end time
            if self.trace:
                self.store.save_trace(rec["ended"], self.trace)           # the print's temperature graph, found again by its end time
                self.trace = []
            if self.snapshot is not None:                                  # a camera picture of how it ended (best effort, in the background)
                asyncio.create_task(self.snapshot(rec))
            if self.maintenance is not None and dur > 0:                 # print hours for the maintenance reminders
                for t in self.maintenance.add_seconds(dur):
                    follow_ups.append(self.events.make("maintenance_due", None, task=t["name"], overdue_h=abs(t["left_h"]),
                                                       every_h=t["every_h"], print_hours=t["print_hours"]))
        self._send(ev)
        for extra in follow_ups:
            self._send(extra)

    def _send(self, ev: dict[str, Any]) -> None:
        if self.notifier.enabled:
            asyncio.create_task(self.notifier.send(ev))
        if self.ha is not None and self.ha.enabled:             # also fire it as a Home Assistant event (ad5x_monitor_<event>)
            asyncio.create_task(self.ha.fire(ev))
