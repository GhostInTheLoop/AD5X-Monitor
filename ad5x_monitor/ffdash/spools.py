"""A small built-in filament inventory, so no separate spool-tracking service is needed.

You record your spools (material, color, weight), say which spool is loaded in which material-station slot, and the
app subtracts what each print used from the spool in that slot when the print ends.

How the usage is worked out (all of it is an estimate, never a measurement):
* A print that was started from this panel has a *plan*: grams per color (from the sliced 3MF, or from the
  printer's own file list) and the slot each color was assigned to. When it ends, a finished print uses the planned
  grams; a cancelled or failed one uses the planned grams scaled by how far it got.
* Any other print (started from the printer or a slicer) has no known slot assignment, so the printer's own
  "filament used so far" estimate is charged to the slot that was feeding the print last.
Everything can be corrected by editing a spool's remaining weight.

Data lives in one JSON file in the add-on's /data (or memory only when no data directory is set).
"""
from __future__ import annotations

import calendar
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .store import StorageHealth

log = logging.getLogger("ffdash.spools")

MAX_SPOOLS = 300
MAX_USAGE = 1000
MAX_FILE_BYTES = 2 * 1024 * 1024
BACKUP_DIR = "backups"
BACKUP_EVERY = 10 * 60         # an ordinary change makes a backup at most this often
BACKUPS_KEPT = 10              # the newest this many backups are kept
_BACKUP_ID = re.compile(r"^\d{8}-\d{6}(?:-\d+)?$")
_BACKUP_FILE = re.compile(r"^spools-(\d{8}-\d{6}(?:-\d+)?)\.json$")
PLAN_WINDOW = 15 * 60          # a job started from the panel binds to its plan if it begins within this long
_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
_MATERIAL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 +._-]{0,15}$")
_ID = re.compile(r"^[0-9a-f]{8}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")
FIELDS = ("name", "brand", "material", "color", "initial_g", "remaining_g", "notes", "archived", "purchase_url", "price")
MAX_PRICE = 100000.0


class SpoolError(Exception):
    """A rejected request; ``status`` is the HTTP status to report."""

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str):
        raise SpoolError(f"{field} must be text")
    value = value.strip()
    if len(value) > limit or _CTRL.search(value):
        raise SpoolError(f"{field} must be at most {limit} characters, without control characters")
    return value


def _url(value: Any) -> str:
    """Where the spool was bought. Only a plain http(s) link is accepted (never javascript:, data:, file:, ...)."""
    if not isinstance(value, str):
        raise SpoolError("purchase_url must be text")
    value = value.strip()
    if value == "":
        return ""
    if len(value) > 300 or _CTRL.search(value) or " " in value:
        raise SpoolError("purchase_url must be a link of at most 300 characters")
    try:
        u = urlparse(value)
        host = u.hostname
    except ValueError as err:
        raise SpoolError("purchase_url is not a valid link") from err
    if u.scheme not in ("http", "https") or not host or u.username or u.password:
        raise SpoolError("purchase_url must be an http:// or https:// link without a user name or password")
    return value


def _grams(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise SpoolError(f"{field} must be a number")
    if not 0 <= value <= 10000:
        raise SpoolError(f"{field} must be between 0 and 10000 g")
    return round(float(value), 1)


def _money(value: Any) -> float:
    """What a spool cost (in your own currency). Empty means unknown (0)."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value <= MAX_PRICE:
        raise SpoolError("price must be a number from 0 to 100000")
    return round(float(value), 2)


def clean_fields(data: dict[str, Any], partial: bool) -> dict[str, Any]:
    """Validate and normalise the editable fields. Unknown keys are rejected, not ignored."""
    unknown = set(data) - set(FIELDS)
    if unknown:
        raise SpoolError("Unknown field: " + ", ".join(sorted(map(str, unknown))))
    out: dict[str, Any] = {}
    if "name" in data:
        out["name"] = _text(data["name"], "name", 40)
    if "brand" in data:
        out["brand"] = _text(data["brand"], "brand", 40)
    if "notes" in data:
        out["notes"] = _text(data["notes"], "notes", 200)
    if "purchase_url" in data:
        out["purchase_url"] = _url(data["purchase_url"])
    if "material" in data:
        m = _text(data["material"], "material", 16)
        if not _MATERIAL.match(m):
            raise SpoolError("material must be a short name such as PLA or PETG-CF")
        out["material"] = m
    if "color" in data:
        if not isinstance(data["color"], str) or not _COLOR.match(data["color"]):
            raise SpoolError("color must look like #RRGGBB")
        out["color"] = data["color"].upper()
    for k in ("initial_g", "remaining_g"):
        if k in data:
            out[k] = _grams(data[k], k)
    if "price" in data:
        out["price"] = _money(data["price"])
    if "archived" in data:
        if not isinstance(data["archived"], bool):
            raise SpoolError("archived must be true or false")
        out["archived"] = data["archived"]
    if not partial:
        if "material" not in out:
            raise SpoolError("material is required")
        if "initial_g" not in out:
            raise SpoolError("initial_g is required")
    return out


class SpoolStore:
    def __init__(self, directory: Path | str | None, low_g: float = 50.0, health: StorageHealth | None = None) -> None:
        self.path = Path(directory) / "spools.json" if directory else None
        self.health = health or StorageHealth(bool(directory))
        self.low_g = low_g
        self._lock = threading.RLock()
        self.spools: dict[str, dict[str, Any]] = {}
        self.usage: list[dict[str, Any]] = []
        self._clock = time.time
        self.notice: str | None = None                 # e.g. "restored from a backup", shown once in the page
        self.plan: dict[str, Any] | None = None        # set when a print is started from the panel
        self.active: dict[str, Any] | None = None      # the plan of the print that is running
        if self.path:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as err:           # keep running from memory, but say so
                self.health.failed("the data folder cannot be created", err)
                self.path = None
            else:
                self._load()

    # ------------------------------------------------------------ persistence
    def _read_valid(self, path: Path) -> dict[str, Any] | None:
        """The parsed file, or None if it is missing, too large, not JSON or not shaped like a spool file."""
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                return None
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("spools"), list) else None

    def _load(self) -> None:
        if not self.path:
            return
        data = self._read_valid(self.path)
        if data is None:
            existed = self.path.exists()
            found = self._newest_valid_backup()
            if existed:                                          # keep the damaged file for inspection instead of overwriting it
                try:
                    os.replace(self.path, self.path.with_name(self.path.name + ".corrupt"))
                except OSError:
                    pass
            if found is None:
                if existed:
                    log.warning("The spool file was unreadable and there is no backup; starting with an empty list")
                return
            data, name = found
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self._name_time(name)))
            self.notice = f"The spool list could not be read, so it was restored from the backup made {when}. Recent changes may be missing."
            log.warning("The spool file was %s; restored from the backup made %s", "unreadable" if existed else "missing", when)
            self._ingest(data)
            self._save()
            return
        self._ingest(data)

    def _ingest(self, data: dict[str, Any]) -> None:
        self.spools.clear()
        for raw in (data.get("spools") or [])[:MAX_SPOOLS]:
            try:
                sid = raw["id"]
                if not isinstance(sid, str) or not _ID.match(sid):
                    continue
                spool = {**clean_fields({k: raw[k] for k in FIELDS if k in raw}, partial=False)}
                spool.setdefault("name", ""); spool.setdefault("brand", ""); spool.setdefault("notes", ""); spool.setdefault("purchase_url", "")
                spool.setdefault("color", "#808080"); spool.setdefault("archived", False); spool.setdefault("price", 0.0)
                spool["remaining_g"] = spool.get("remaining_g", spool["initial_g"])
                slot = raw.get("slot")
                spool.update(id=sid, slot=slot if isinstance(slot, int) and 1 <= slot <= 4 else None,
                             low_sent=bool(raw.get("low_sent")), created=int(raw.get("created") or 0))
                self.spools[sid] = spool
            except (KeyError, SpoolError, TypeError, ValueError):
                continue                                            # one bad record must not lose the rest
        self.usage = [u for u in (data.get("usage") or []) if isinstance(u, dict)][-MAX_USAGE:]
        for slot in range(1, 5):                                     # a slot holds at most one spool
            loaded = [s for s in self.spools.values() if s["slot"] == slot]
            for extra in loaded[1:]:
                extra["slot"] = None
        active = data.get("active")
        self.active = active if isinstance(active, dict) and isinstance(active.get("tools"), list) else None

    # ------------------------------------------------------------ backups
    @property
    def _backup_folder(self) -> Path | None:
        return self.path.parent / BACKUP_DIR if self.path else None

    @staticmethod
    def _name_time(backup_id: str) -> float:
        return float(calendar.timegm(time.strptime(backup_id[:15], "%Y%m%d-%H%M%S")))

    def _backup_files(self) -> list[tuple[str, Path]]:
        """(id, path) of every backup, newest first."""
        folder = self._backup_folder
        if folder is None or not folder.is_dir():
            return []
        found = [(m.group(1), p) for p in folder.iterdir() if (m := _BACKUP_FILE.match(p.name))]
        return sorted(found, key=lambda x: x[0], reverse=True)

    def _newest_valid_backup(self) -> tuple[dict[str, Any], str] | None:
        for bid, path in self._backup_files():
            data = self._read_valid(path)
            if data is not None:
                return data, bid
        return None

    def _backup(self, force: bool = False) -> None:
        """Copy the current file aside before it is overwritten. Never copies a damaged file."""
        folder = self._backup_folder
        if folder is None or self.path is None or not self.path.exists():
            return
        now = self._clock()
        existing = self._backup_files()
        if not force and existing and now - self._name_time(existing[0][0]) < BACKUP_EVERY:
            return
        if self._read_valid(self.path) is None:
            return
        folder.mkdir(mode=0o700, exist_ok=True)
        base = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        bid, n = base, 0
        while (folder / f"spools-{bid}.json").exists():
            n += 1
            bid = f"{base}-{n}"
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".backup-")
        os.close(fd)
        try:
            shutil.copyfile(self.path, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, folder / f"spools-{bid}.json")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        for _, old in self._backup_files()[BACKUPS_KEPT:]:
            old.unlink(missing_ok=True)

    def backups(self) -> list[dict[str, Any]]:
        out = []
        for bid, path in self._backup_files():
            data = self._read_valid(path)
            if data is not None:
                out.append({"id": bid, "t": int(self._name_time(bid)), "spools": len(data["spools"])})
        return out

    def restore(self, backup_id: str) -> int:
        """Replace the spool list with a backup. The current list is backed up first, so this can be undone."""
        if not isinstance(backup_id, str) or not _BACKUP_ID.match(backup_id) or self._backup_folder is None:
            raise SpoolError("No such backup", 404)
        data = self._read_valid(self._backup_folder / f"spools-{backup_id}.json")
        if data is None:
            raise SpoolError("No such backup", 404)
        with self._lock:
            self._backup(force=True)
            self.plan = None
            self._ingest(data)
            self.active = None
            self.notice = None
            self._save()
            return len(self.spools)

    def _save(self, force_backup: bool = False) -> None:
        if not self.path:
            return
        try:
            self._backup(force_backup)
        except Exception as err:                                     # a backup problem must never stop the real save
            log.warning("Could not make a backup of the spools: %s", err.__class__.__name__)
        payload = json.dumps({"v": 1, "spools": list(self.spools.values()), "usage": self.usage[-MAX_USAGE:], "active": self.active})
        try:
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix="spools.json.")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            self.health.ok()
        except OSError as err:
            self.health.failed("the spools could not be saved", err)

    # ------------------------------------------------------------ CRUD
    def view(self) -> dict[str, Any]:
        with self._lock:
            spools = sorted(self.spools.values(), key=lambda s: (s["archived"], s["created"], s["id"]))
            return {"spools": [dict(s) for s in spools], "usage": list(reversed(self.usage[-50:])), "low_g": self.low_g,
                    "notice": self.notice}

    def get(self, sid: str) -> dict[str, Any]:
        spool = self.spools.get(sid) if isinstance(sid, str) and _ID.match(sid) else None
        if spool is None:
            raise SpoolError("No such spool", 404)
        return spool

    def create(self, data: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        fields = clean_fields(data, partial=False)
        with self._lock:
            if len(self.spools) >= MAX_SPOOLS:
                raise SpoolError("Too many spools", 409)
            sid = secrets.token_hex(4)
            while sid in self.spools:
                sid = secrets.token_hex(4)
            spool = {"name": "", "brand": "", "notes": "", "purchase_url": "", "color": "#808080", "archived": False, "price": 0.0, **fields}
            spool["remaining_g"] = min(fields.get("remaining_g", fields["initial_g"]), 10000)
            spool.update(id=sid, slot=None, low_sent=False, created=int(now or time.time()))
            spool["low_sent"] = self._is_low(spool)
            self.spools[sid] = spool
            self._save()
            return dict(spool)

    def update(self, sid: str, data: dict[str, Any]) -> dict[str, Any]:
        fields = clean_fields(data, partial=True)
        with self._lock:
            spool = self.get(sid)
            spool.update(fields)
            if fields.get("archived"):
                spool["slot"] = None                                 # an archived spool is not loaded anywhere
            if "remaining_g" in fields and spool["remaining_g"] > self.low_g:
                spool["low_sent"] = False                            # refilled/corrected: allow a new low alert
            self._save()
            return dict(spool)

    def delete(self, sid: str) -> None:
        with self._lock:
            self.get(sid)
            del self.spools[sid]
            self._save(force_backup=True)

    def load_into(self, sid: str, slot: int | None) -> dict[str, Any]:
        """Say which spool is in a slot (or take it out). A slot holds one spool; an archived spool cannot be loaded."""
        with self._lock:
            spool = self.get(sid)
            if slot is not None:
                if isinstance(slot, bool) or not isinstance(slot, int) or not 1 <= slot <= 4:
                    raise SpoolError("slot must be 1-4 or null")
                if spool["archived"]:
                    raise SpoolError("An archived spool cannot be loaded", 409)
                for other in self.spools.values():
                    if other["slot"] == slot and other["id"] != sid:
                        other["slot"] = None
            spool["slot"] = slot
            self._save()
            return dict(spool)

    def in_slot(self, slot: int | None) -> dict[str, Any] | None:
        return next((s for s in self.spools.values() if slot and s["slot"] == slot), None)

    # ------------------------------------------------------------ whole-store backup (spools and their usage log)
    def export_all(self) -> dict[str, Any]:
        with self._lock:
            return {"spools": [dict(s) for s in self.spools.values()], "usage": list(self.usage[-MAX_USAGE:])}

    @staticmethod
    def check_all(data: Any) -> int:
        """How many spools `restore_all` would keep from this data. Raises SpoolError if it is not a spool list at all."""
        if not isinstance(data, dict) or not isinstance(data.get("spools"), list) or len(data["spools"]) > MAX_SPOOLS:
            raise SpoolError("The backup's spool list is not valid (at most %d spools)" % MAX_SPOOLS)
        probe = SpoolStore(None)
        probe._ingest(data)
        return len(probe.spools)

    def restore_all(self, data: dict[str, Any]) -> int:
        """Replace every spool and the usage log. The current list is backed up first, so this can be undone."""
        self.check_all(data)
        with self._lock:
            try:
                self._backup(force=True)
            except Exception as err:
                log.warning("Could not make a backup of the spools: %s", err.__class__.__name__)
            self.plan = None
            self._ingest(data)
            self.active = None
            self.notice = None
            self._save()
            return len(self.spools)

    # ------------------------------------------------------------ export / import
    def export(self) -> dict[str, Any]:
        with self._lock:
            return {"v": 1, "spools": [{k: v for k, v in s.items() if k != "low_sent"} for s in self.spools.values()]}

    def import_(self, data: dict[str, Any], replace: bool = False, now: float | None = None) -> int:
        spools = data.get("spools") if isinstance(data, dict) else None
        if not isinstance(spools, list) or len(spools) > MAX_SPOOLS:
            raise SpoolError("Expected {\"spools\": [...]} with at most %d spools" % MAX_SPOOLS)
        cleaned = []
        for raw in spools:
            if not isinstance(raw, dict):
                raise SpoolError("Every spool must be an object")
            cleaned.append(clean_fields({k: raw[k] for k in FIELDS if k in raw}, partial=False))
        with self._lock:
            if replace:
                try:
                    self._backup(force=True)
                except Exception as err:
                    log.warning("Could not make a backup of the spools: %s", err.__class__.__name__)
                self.spools.clear()
            if len(self.spools) + len(cleaned) > MAX_SPOOLS:
                raise SpoolError("Too many spools", 409)
            for fields in cleaned:
                self.create(fields, now)
            self._save()
        return len(cleaned)

    # ------------------------------------------------------------ job accounting
    def _is_low(self, spool: dict[str, Any]) -> bool:
        return self.low_g > 0 and spool["remaining_g"] <= self.low_g

    def set_plan(self, file: str, tools: list[dict[str, Any]], now: float | None = None) -> None:
        """Remember how a print started from the panel maps colors to slots (and how many grams each color uses)."""
        clean = []
        for t in tools:
            slot, grams, tool = t.get("slot"), t.get("grams"), t.get("tool")
            if isinstance(slot, int) and 1 <= slot <= 4:
                entry = {"slot": slot, "grams": float(grams) if isinstance(grams, (int, float)) and grams >= 0 else None}
                if isinstance(tool, int) and not isinstance(tool, bool) and 0 <= tool <= 3:
                    entry["tool"] = tool                       # which colour of the file this slot was chosen for (to print it again the same way)
                clean.append(entry)
        with self._lock:
            self.plan = {"file": file, "tools": clean, "t": float(now or time.time())} if clean else None

    def bind(self, file: str, now: float | None = None) -> None:
        """A job just started: it uses the pending plan if it is the file the panel started a moment ago."""
        now = float(now or time.time())
        with self._lock:
            plan, self.plan = self.plan, None
            self.active = plan if plan and plan["file"] == file and now - plan["t"] <= PLAN_WINDOW else None
            self._save()

    def apply_end(self, result: str, progress: float, filament_g: float, last_slot: int | None, file: str,
                  now: float | None = None) -> dict[str, Any]:
        """A job ended: subtract its usage. Returns {"used": [...], "low": [spools that just ran low]}."""
        now = int(now or time.time())
        used: list[dict[str, Any]] = []
        mapping: dict[str, int] = {}
        with self._lock:
            plan, self.active = self.active, None
            if plan:
                mapping = {str(t["tool"]): t["slot"] for t in plan["tools"] if isinstance(t.get("tool"), int)}
            if plan:
                factor = 1.0 if result == "finished" else max(0.0, min(1.0, float(progress or 0) / 100.0))
                tools = plan["tools"]
                for t in tools:
                    grams = t["grams"] if t["grams"] is not None else (filament_g if len(tools) == 1 else None)
                    if grams is not None:
                        used.append(self._charge(t["slot"], grams * (factor if t["grams"] is not None else 1.0), file, result, "plan", now))
            elif filament_g and filament_g > 0 and last_slot:
                used.append(self._charge(last_slot, float(filament_g), file, result, "estimate", now))
            used = [u for u in used if u]
            low = []
            for u in used:
                spool = self.spools.get(u["spool_id"])
                if spool and self._is_low(spool) and not spool["low_sent"]:
                    spool["low_sent"] = True
                    low.append(dict(spool))
            self._save()
        return {"used": used, "low": low, "mapping": mapping}

    def _charge(self, slot: int, grams: float, file: str, result: str, source: str, now: int) -> dict[str, Any] | None:
        spool = self.in_slot(slot)
        grams = round(max(0.0, grams), 1)
        if spool is None or grams <= 0:
            return None
        spool["remaining_g"] = round(max(0.0, spool["remaining_g"] - grams), 1)
        # What this usage cost, fixed now so that editing the price later does not rewrite the past.
        cost = round(grams * spool.get("price", 0.0) / spool["initial_g"], 2) if spool.get("price", 0) > 0 and spool["initial_g"] > 0 else 0.0
        rec = {"t": now, "spool_id": spool["id"], "slot": slot, "grams": grams, "file": file, "result": result, "source": source, "cost": cost,
               "label": (spool["name"] or f"{spool['brand']} {spool['material']}").strip()}
        self.usage.append(rec)
        del self.usage[:-MAX_USAGE]
        return rec
