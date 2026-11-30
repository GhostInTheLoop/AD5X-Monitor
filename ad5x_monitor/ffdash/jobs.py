"""Feeds each status update to the job tracker, then records finished prints and sends alerts."""
from __future__ import annotations

import asyncio
from typing import Any

from .events import JobEvents, Notifier
from .store import DataStore

END_RESULT = {"finished": "finished", "cancelled": "cancelled", "failed": "failed"}


class JobTracker:
    def __init__(self, notifier: Notifier, store: DataStore) -> None:
        self.events, self.notifier, self.store = JobEvents(), notifier, store

    def process(self, st: dict[str, Any]) -> None:
        for ev in self.events.feed(st):
            if ev["event"] in END_RESULT:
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
