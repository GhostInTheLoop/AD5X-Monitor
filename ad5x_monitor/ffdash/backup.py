"""One file with everything you would be sorry to lose: spools (and their usage log), maintenance jobs and hours, and the print history.

Camera pictures and the temperature graph are not included (the pictures are large and the graph is short-lived). Settings
live in the add-on's options, which Home Assistant already backs up with the add-on.

Restoring checks the whole file first and only then changes anything, and the spool list is backed up before it is replaced.
"""
from __future__ import annotations

import time
from typing import Any

from .maintenance import MaintenanceStore
from .spools import SpoolError, SpoolStore
from .store import DataStore

KIND = "ad5x-monitor-backup"
VERSION = 1
MAX_RECORDS = 5000


class BackupError(Exception):
    """The file is not a usable backup; the message says why in plain words."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def make(spools: SpoolStore, maintenance: MaintenanceStore, store: DataStore, now: float | None = None) -> dict[str, Any]:
    return {"kind": KIND, "v": VERSION, "created": int(now if now is not None else time.time()),
            "spools": spools.export_all(), "maintenance": maintenance.export_all(), "prints": store.all_prints()}


def check(data: Any) -> dict[str, int]:
    """What restoring this file would keep: {"spools", "jobs", "prints"}. Raises BackupError if it cannot be used."""
    if not isinstance(data, dict) or data.get("kind") != KIND:
        raise BackupError("This is not a backup file made by this app")
    if data.get("v") != VERSION:
        raise BackupError("This backup was made by a newer version of the app and cannot be read by this one")
    try:
        spools = SpoolStore.check_all(data.get("spools"))
    except SpoolError as err:
        raise BackupError(str(err)) from err
    try:
        _, tasks = MaintenanceStore.parse(data.get("maintenance"))
    except (TypeError, ValueError, AttributeError):
        raise BackupError("The backup's maintenance section is not valid") from None
    prints = data.get("prints")
    if not isinstance(prints, list) or len(prints) > MAX_RECORDS:
        raise BackupError("The backup's print history is not valid (at most %d prints)" % MAX_RECORDS)
    kept = sum(1 for r in prints if DataStore.clean_print(r) is not None)
    return {"spools": spools, "jobs": len(tasks), "prints": kept}


def restore(data: Any, spools: SpoolStore, maintenance: MaintenanceStore, store: DataStore) -> dict[str, int]:
    """Check everything, then replace the spools, maintenance and print history with the backup's."""
    counts = check(data)
    spools.restore_all(data["spools"])
    maintenance.restore_all(data["maintenance"])
    store.replace_prints(data["prints"])
    return counts
