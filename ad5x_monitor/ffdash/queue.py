"""A short list of files waiting to be printed, one after another.

The queue only remembers what to print next and with which filament slots. It never starts anything by itself: you press
"Start next" (after clearing the build plate), and that goes through exactly the same checks as starting a print by hand.
Kept in the add-on's data folder (queue.json), or in memory when there is none.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import threading
from typing import Any

from .store import DataStore

log = logging.getLogger("ffdash.queue")

MAX_ITEMS = 20
_ID = re.compile(r"^[0-9a-f]{8}$")
_BAD_NAME = re.compile(r"[\x00-\x1f\x7f/\\]")


class QueueError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _name(value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 255 or _BAD_NAME.search(value) or value.strip() != value or value in (".", ".."):
        raise QueueError("That is not a usable file name")
    return value


def _mapping(value: Any) -> dict[str, int]:
    """Tool (0 to 3) -> slot (1 to 4). Keys are kept as text because that is what JSON does with them."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 4:
        raise QueueError("The filament slots must be a map of colour to slot")
    out: dict[str, int] = {}
    for k, v in value.items():
        try:
            tool = int(k)
        except (TypeError, ValueError):
            raise QueueError("The filament slots are not valid") from None
        if isinstance(k, bool) or isinstance(v, bool) or not isinstance(v, int) or not 0 <= tool <= 3 or not 1 <= v <= 4 or str(tool) != str(k):
            raise QueueError("The filament slots are not valid")
        out[str(tool)] = v
    return out


class QueueStore:
    def __init__(self, store: DataStore) -> None:
        self._ds = store
        self._lock = threading.Lock()
        self.items: list[dict[str, Any]] = []
        self._load()

    @property
    def _path(self):
        return self._ds.dir / "queue.json" if self._ds.dir else None

    def _load(self) -> None:
        p = self._path
        if p is None or not p.exists():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8")).get("items", [])
            if not isinstance(raw, list):
                raise TypeError("items must be a list")
        except (OSError, ValueError, TypeError, AttributeError):
            log.warning("Ignoring an unreadable queue file; starting with an empty queue")
            return
        for item in raw[:MAX_ITEMS]:
            try:                                                   # one bad record must not lose the others
                if not isinstance(item.get("id"), str) or not _ID.match(item["id"]):
                    continue
                self.items.append({"id": item["id"], "file": _name(item.get("file")), "leveling": bool(item.get("leveling", True)),
                                   "mapping": _mapping(item.get("mapping"))})
            except (AttributeError, QueueError):
                continue

    def _save(self) -> None:
        p = self._path
        if p is not None:
            self._ds._atomic_write(p, json.dumps({"v": 1, "items": self.items}))

    def view(self) -> dict[str, Any]:
        with self._lock:
            return {"items": [dict(i) for i in self.items], "max": MAX_ITEMS}

    def first(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self.items[0]) if self.items else None

    def add(self, file: Any, leveling: Any = True, mapping: Any = None) -> dict[str, Any]:
        item = {"id": secrets.token_hex(4), "file": _name(file), "leveling": bool(leveling) if isinstance(leveling, bool) else True, "mapping": _mapping(mapping)}
        with self._lock:
            if len(self.items) >= MAX_ITEMS:
                raise QueueError(f"The queue is full ({MAX_ITEMS} files)", 409)
            self.items.append(item)
            self._save()
        return dict(item)

    def _index(self, qid: Any) -> int:
        for i, item in enumerate(self.items):
            if isinstance(qid, str) and item["id"] == qid:
                return i
        raise QueueError("No such queue entry", 404)

    def remove(self, qid: Any) -> None:
        with self._lock:
            del self.items[self._index(qid)]
            self._save()

    def move(self, qid: Any, direction: Any) -> None:
        if direction not in ("up", "down"):
            raise QueueError("direction must be up or down")
        with self._lock:
            i = self._index(qid)
            j = i - 1 if direction == "up" else i + 1
            if 0 <= j < len(self.items):
                self.items[i], self.items[j] = self.items[j], self.items[i]
                self._save()

    def clear(self) -> None:
        with self._lock:
            self.items = []
            self._save()
