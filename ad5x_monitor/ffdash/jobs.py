"""Feeds each status update to the job tracker, then records finished prints and sends alerts."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from .events import ENDED, JobEvents, Notifier
from .store import DataStore

END_RESULT = {"finished": "finished", "cancelled": "cancelled", "failed": "failed"}


class JobTracker:
    def __init__(self, notifier: Notifier, store: DataStore, cooled_below: float = 40.0, stall_minutes: float = 20.0,
                 offline_after: float = 120.0) -> None:
        self.events = JobEvents(cooled_below, stall_minutes)
        self.notifier, self.store, self.offline_after = notifier, store, offline_after
        self.lost_since: float | None = None
        self.offline_sent = False

    def process(self, st: dict[str, Any]) -> None:
        """Called with every successful status update."""
        events = []
        if self.offline_sent:                                  # we told you it was unreachable: say it is back
            minutes = int(((float(st.get("updated_at") or time.time())) - (self.lost_since or 0)) // 60)
            events.append(self.events.make("reconnected", st, minutes=minutes))
        self.lost_since, self.offline_sent = None, False
        events += self.events.feed(st)
        for ev in events:
            self._dispatch(ev)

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
        if ev["event"] in ENDED:
            dur = int(ev.get("elapsed_s") or 0)
            rec = {
                "ended": ev["time"], "started": ev["time"] - dur, "file": ev.get("file", ""),
                "result": END_RESULT[ev["event"]], "duration_s": dur, "progress": ev.get("progress", 0),
                "filament_g": ev.get("filament_g", 0),
            }
            if ev["event"] == "failed":
                rec["error_code"] = ev.get("error_code", "")
            self.store.add_print(rec)
        if self.notifier.enabled:
            asyncio.create_task(self.notifier.send(ev))
