"""Maintenance reminders, counted in print hours.

The app adds up the time of every print that ends (finished, cancelled or failed) and keeps a list of jobs such as
"check the nozzle" with how many print hours may pass between them. A job becomes *due* when that many hours have passed
since you last marked it done. You mark jobs done yourself; the app never touches the printer.

The total can be corrected (for example to start from the hours your printer already has). Everything is saved in the
add-on's data folder (maintenance.json), or kept in memory when no data folder is configured.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from typing import Any

from .store import DataStore

log = logging.getLogger("ffdash.maintenance")

MAX_TASKS = 30
MAX_HOURS = 100000.0
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_ID = re.compile(r"^[0-9a-f]{8}$")
SOON_FRACTION = 0.1          # "due soon" once this share of the interval (or 5 h) is left

DEFAULT_TASKS = (
    ("Clean the extruder and feed path", 150.0),
    ("Check the nozzle for wear or blockage", 200.0),
    ("Lubricate the linear rails or rods", 250.0),
    ("Check the belt tension", 300.0),
)


class MaintenanceError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _hours(value: Any, field: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not low <= value <= high:
        raise MaintenanceError(f"{field} must be a number from {low:g} to {high:g}")
    return round(float(value), 1)


def _name(value: Any) -> str:
    if not isinstance(value, str):
        raise MaintenanceError("name must be text")
    value = value.strip()
    if not value or len(value) > 60 or _CTRL.search(value):
        raise MaintenanceError("name must be 1-60 characters without control characters")
    return value


class MaintenanceStore:
    def __init__(self, store: DataStore) -> None:
        self._ds = store
        self._lock = threading.Lock()
        self.total_s = 0.0
        self.tasks: list[dict[str, Any]] = []
        self._load()

    # ---- persistence
    @property
    def _path(self):
        return self._ds.dir / "maintenance.json" if self._ds.dir else None

    def _defaults(self) -> None:
        self.tasks = [{"id": secrets.token_hex(4), "name": n, "every_h": h, "done_h": 0.0, "due_sent": False} for n, h in DEFAULT_TASKS]

    def _load(self) -> None:
        p = self._path
        if p is None or not p.exists():
            self._defaults()
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            self.total_s, self.tasks = self.parse(data)
        except (OSError, ValueError, TypeError, AttributeError):
            log.warning("Ignoring an unreadable maintenance file; starting the list again")
            self.total_s, self.tasks = 0.0, []
            self._defaults()

    @staticmethod
    def parse(data: Any) -> tuple[float, list[dict[str, Any]]]:
        """The hours and jobs in saved data, with every field checked. Raises TypeError/ValueError if it is not shaped right."""
        total = max(0.0, min(float(data.get("total_s", 0)), MAX_HOURS * 3600))
        raw_tasks = data.get("tasks", [])
        if not isinstance(raw_tasks, list):
            raise TypeError("tasks must be a list")
        tasks: list[dict[str, Any]] = []
        for raw in raw_tasks[:MAX_TASKS]:
            try:                                                   # one bad record must not lose the others
                if not isinstance(raw.get("id"), str) or not _ID.match(raw["id"]):
                    continue
                tasks.append({"id": raw["id"], "name": _name(raw.get("name")), "every_h": _hours(raw.get("every_h"), "every_h", 1, MAX_HOURS),
                              "done_h": _hours(raw.get("done_h", 0), "done_h", 0, MAX_HOURS), "due_sent": bool(raw.get("due_sent"))})
            except (AttributeError, MaintenanceError):
                continue
        return total, tasks

    def export_all(self) -> dict[str, Any]:
        with self._lock:
            return {"total_s": self.total_s, "tasks": [dict(t) for t in self.tasks]}

    def restore_all(self, data: Any) -> int:
        """Replace the hours and jobs with saved ones (the caller has already checked them with `parse`)."""
        total, tasks = self.parse(data)
        with self._lock:
            self.total_s, self.tasks = total, tasks
            self._save()
            return len(tasks)

    def _save(self) -> None:
        p = self._path
        if p is not None:
            self._ds._atomic_write(p, json.dumps({"total_s": self.total_s, "tasks": self.tasks}))

    # ---- views
    @property
    def total_h(self) -> float:
        return self.total_s / 3600.0

    def _row(self, t: dict[str, Any]) -> dict[str, Any]:
        left = t["every_h"] - (self.total_h - t["done_h"])
        state = "overdue" if left <= 0 else "soon" if left <= max(5.0, SOON_FRACTION * t["every_h"]) else "ok"
        return {"id": t["id"], "name": t["name"], "every_h": t["every_h"], "done_h": t["done_h"], "left_h": round(left, 1), "state": state}

    def view(self) -> dict[str, Any]:
        with self._lock:
            rows = [self._row(t) for t in self.tasks]
            return {"total_h": round(self.total_h, 1), "tasks": rows, "due": sum(1 for r in rows if r["state"] == "overdue")}

    def due_count(self) -> int:
        with self._lock:
            return sum(1 for t in self.tasks if self._row(t)["state"] == "overdue")

    # ---- counting
    def add_seconds(self, seconds: float) -> list[dict[str, Any]]:
        """A print ended: add its time. Returns the jobs that just became due (each is reported once until marked done)."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds != seconds or seconds <= 0:
            return []
        with self._lock:
            self.total_s = min(self.total_s + float(seconds), MAX_HOURS * 3600)
            newly = []
            for t in self.tasks:
                row = self._row(t)
                if row["state"] == "overdue" and not t["due_sent"]:
                    t["due_sent"] = True
                    newly.append({**row, "print_hours": round(self.total_h, 1)})
            self._save()
            return newly

    # ---- edits
    def set_hours(self, hours: Any) -> None:
        h = _hours(hours, "hours", 0, MAX_HOURS)
        with self._lock:
            self.total_s = h * 3600.0
            for t in self.tasks:                                   # a corrected total can make a job due again, or not due any more
                t["due_sent"] = self._row(t)["state"] == "overdue"
            self._save()

    def _find(self, tid: str) -> dict[str, Any]:
        t = next((x for x in self.tasks if x["id"] == tid), None)
        if t is None:
            raise MaintenanceError("No such job", 404)
        return t

    def create(self, name: Any, every_h: Any) -> dict[str, Any]:
        name, every = _name(name), _hours(every_h, "every_h", 1, MAX_HOURS)
        with self._lock:
            if len(self.tasks) >= MAX_TASKS:
                raise MaintenanceError("Too many jobs", 409)
            t = {"id": secrets.token_hex(4), "name": name, "every_h": every, "done_h": round(self.total_h, 1), "due_sent": False}
            self.tasks.append(t)
            self._save()
            return self._row(t)

    def update(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        unknown = set(data) - {"name", "every_h"}
        if unknown:
            raise MaintenanceError("Unknown field: " + ", ".join(sorted(map(str, unknown))))
        with self._lock:
            t = self._find(tid)
            if "name" in data:
                t["name"] = _name(data["name"])
            if "every_h" in data:
                t["every_h"] = _hours(data["every_h"], "every_h", 1, MAX_HOURS)
            t["due_sent"] = self._row(t)["state"] == "overdue"
            self._save()
            return self._row(t)

    def done(self, tid: str) -> dict[str, Any]:
        with self._lock:
            t = self._find(tid)
            t["done_h"], t["due_sent"] = round(self.total_h, 1), False
            self._save()
            return self._row(t)

    def delete(self, tid: str) -> None:
        with self._lock:
            t = self._find(tid)
            self.tasks.remove(t)
            self._save()
