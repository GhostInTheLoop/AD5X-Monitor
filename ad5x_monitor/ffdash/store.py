"""Small persistent store: the temperature history and the print log.

Everything lives in one directory (the add-on's persistent /data, or FF_DATA_DIR standalone). Without a
directory the print log is kept in memory for the session only and the history is not saved.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("ffdash.store")

HISTORY_MAX_AGE = 3600  # seconds of temperature history worth restoring
PREVIEWS_KEPT = 20
_KEY_BAD = re.compile(r"[^A-Za-z0-9._()+ -]")


def preview_key(name: str) -> str:
    """File-system-safe key for a printer file name (never contains a path separator)."""
    key = _KEY_BAD.sub("_", name or "").strip(" .")[:120]
    return key or "unnamed"


def _num(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf") else 0.0


def period_summary(recs: list[dict[str, Any]], since: float) -> dict[str, Any]:
    """Totals over the prints that ended at or after `since`. Odd or missing numbers count as zero, never as an error."""
    rows = [r for r in recs if _num(r.get("ended")) >= since > 0]
    count = lambda result: sum(1 for r in rows if r.get("result") == result)  # noqa: E731
    return {
        "count": len(rows), "finished": count("finished"), "cancelled": count("cancelled"), "failed": count("failed"),
        "hours": round(sum(_num(r.get("duration_s")) for r in rows) / 3600, 1),
        "filament_g": round(sum(_num(r.get("filament_g")) for r in rows), 1),
        "cost": round(sum(_num(r.get("filament_cost")) + _num(r.get("energy_cost")) for r in rows), 2),
    }


ACCURACY_PRINTS = 30      # the newest this many finished prints (with an estimate) decide how accurate the printer's estimate is


def accuracy(recs: list[dict[str, Any]]) -> dict[str, Any]:
    """How long finished prints really took compared with what the printer estimated at their start.

    ``ratio`` is the median of actual / estimated (1.10 = prints take 10% longer than estimated); ``count`` is how many prints it
    is based on. Cancelled and failed prints say nothing about the estimate, so only finished ones count.
    """
    ratios = []
    for r in recs:
        est, dur = _num(r.get("estimated_s")), _num(r.get("duration_s"))
        if r.get("result") == "finished" and est >= 60 and dur > 0 and dur / est <= 20:      # an absurd ratio is a bad record, not a slow print
            ratios.append(dur / est)
    ratios = ratios[-ACCURACY_PRINTS:]
    if not ratios:
        return {"count": 0, "ratio": None}
    ratios.sort()
    mid = len(ratios) // 2
    median = ratios[mid] if len(ratios) % 2 else (ratios[mid - 1] + ratios[mid]) / 2
    return {"count": len(ratios), "ratio": round(median, 3)}


SNAPSHOTS_KEPT = 60
TRACES_KEPT = 60          # temperature traces kept (one per print, the newest ones)
TRACE_MAX_SAMPLES = 1500


class StorageHealth:
    """Is saving actually working?  mode: "memory" (no data folder configured), "disk" (saving), "broken" (configured but failing).

    Failing to save must never be silent: the page shows a warning, and the first failure is logged as an error.
    """

    def __init__(self, configured: bool) -> None:
        self.configured = configured
        self.error: str | None = None

    @property
    def mode(self) -> str:
        return "memory" if not self.configured else ("broken" if self.error else "disk")

    def failed(self, what: str, err: BaseException) -> None:
        msg = f"{what}: {err.__class__.__name__}"
        if msg != self.error:
            log.error("Saving is not working (%s). Spools, history and drawings will be LOST when the add-on restarts.", msg)
        self.error = msg

    def ok(self) -> None:
        if self.error:
            log.info("Saving works again")
        self.error = None

    def snapshot(self) -> dict[str, Any]:
        return {"mode": self.mode, "error": self.error}

    @staticmethod
    def probe(directory: Path | str | None) -> OSError | None:
        """Try to write (and remove) a small file in the data folder. Returns the error, or None if it works."""
        if not directory:
            return None
        try:
            fd, name = tempfile.mkstemp(dir=directory, prefix=".write-test-")
            os.close(fd)
            os.unlink(name)
            return None
        except OSError as err:
            return err


class DataStore:
    def __init__(self, directory: Path | str | None, max_prints: int = 500, health: StorageHealth | None = None) -> None:
        self.dir = Path(directory) if directory else None
        self.max_prints = max_prints
        self.health = health or StorageHealth(bool(directory))
        self._mem: list[dict[str, Any]] = []
        self._previews: dict[str, bytes] = {}
        self._snaps: dict[int, bytes] = {}
        self._traces: dict[int, list[list[float]]] = {}
        if self.dir:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
            except OSError as err:           # cannot even create it: keep running from memory, but say so
                self.health.failed("the data folder cannot be created", err)
                self.dir = None
            else:
                err = StorageHealth.probe(self.dir)
                if err is not None:
                    self.health.failed("the data folder is not writable", err)

    # ---- temperature history
    @property
    def _history_path(self) -> Path | None:
        return self.dir / "history.json" if self.dir else None

    def load_history(self, now: float | None = None) -> list[dict[str, Any]]:
        p = self._history_path
        if not p or not p.exists():
            return []
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            log.warning("Ignoring unreadable history file")
            return []
        cutoff = (now or time.time()) - HISTORY_MAX_AGE
        return [s for s in data if isinstance(s, dict) and isinstance(s.get("t"), (int, float)) and s["t"] >= cutoff]

    def save_history(self, samples: list[dict[str, Any]]) -> None:
        p = self._history_path
        if p:
            self._atomic_write(p, json.dumps(samples))

    # ---- print log
    @property
    def _prints_path(self) -> Path | None:
        return self.dir / "prints.jsonl" if self.dir else None

    def add_print(self, rec: dict[str, Any]) -> None:
        p = self._prints_path
        if not p:
            self._mem.append(rec)
            del self._mem[: -200]
            return
        try:
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")
            os.chmod(p, 0o600)
            with open(p, encoding="utf-8") as counted:
                too_many = sum(1 for _ in counted) > self.max_prints + 100
            if too_many:                                                            # trim occasionally, not on every write
                self._atomic_write(p, "".join(json.dumps(r) + "\n" for r in self._read_prints()[-self.max_prints:]))
            self.health.ok()
        except OSError as err:
            self.health.failed("the print log could not be saved", err)

    PRINT_FIELDS = {"ended": int, "started": int, "file": str, "result": str, "duration_s": (int, float), "progress": (int, float),
                    "filament_g": (int, float), "error_code": str, "filament_cost": (int, float), "energy_cost": (int, float),
                    "estimated_s": (int, float)}

    @classmethod
    def clean_print(cls, rec: Any) -> dict[str, Any] | None:
        """A print record that is safe to keep (only known fields of the right type), or None if it is not usable."""
        if not isinstance(rec, dict):
            return None
        out: dict[str, Any] = {}
        for key, kind in cls.PRINT_FIELDS.items():
            v = rec.get(key)
            if v is None or isinstance(v, bool) or not isinstance(v, kind):
                continue
            if isinstance(v, float) and v != v:
                continue
            out[key] = v[:300] if isinstance(v, str) else v
        mapping = rec.get("mapping")
        if isinstance(mapping, dict):
            ok = {str(k)[:3]: v for k, v in mapping.items() if isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 4}
            if ok and len(ok) <= 16:
                out["mapping"] = ok
        if not isinstance(out.get("ended"), int) or not 0 < out["ended"] < 10 ** 11 or out.get("result") not in ("finished", "cancelled", "failed"):
            return None
        return out

    def replace_prints(self, recs: list[Any]) -> int:
        """Replace the whole print log with these records (unusable ones are skipped). Returns how many were kept."""
        clean = [r for r in (self.clean_print(x) for x in recs[-self.max_prints:]) if r is not None]
        p = self._prints_path
        if not p:
            self._mem = clean[-200:]
        else:
            self._atomic_write(p, "".join(json.dumps(r) + "\n" for r in clean))
        return len(clean)

    def _read_prints(self) -> list[dict[str, Any]]:
        p = self._prints_path
        if not p:
            return list(self._mem)
        out: list[dict[str, Any]] = []
        try:
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue  # a torn or corrupt line must not hide the rest
                    if isinstance(rec, dict):
                        out.append(rec)
        except OSError:
            pass
        return out

    def prints(self, limit: int = 50) -> dict[str, Any]:
        recs = self._read_prints()
        done = [r for r in recs if r.get("result") == "finished"]
        totals = {
            "count": len(recs), "finished": len(done),
            "hours": round(sum(float(r.get("duration_s") or 0) for r in recs) / 3600, 1),
            "filament_g": round(sum(float(r.get("filament_g") or 0) for r in recs), 1),
            "cost": round(sum(float(r.get("filament_cost") or 0) + float(r.get("energy_cost") or 0) for r in recs), 2),
        }
        items = [dict(r, snapshot=self.has_snapshot(r.get("ended")), trace=self.has_trace(r.get("ended"))) for r in list(reversed(recs))[: max(1, min(limit, 500))]]
        return {"items": items, "totals": totals}

    def all_prints(self) -> list[dict[str, Any]]:
        """Every recorded print, oldest first (for the CSV export)."""
        return self._read_prints()

    def summary(self, now: float | None = None) -> dict[str, Any]:
        """Totals for the last 7 and 30 days, from the prints that ended in them."""
        now = float(now if now is not None else time.time())
        recs = self._read_prints()
        return {"week": period_summary(recs, now - 7 * 86400), "month": period_summary(recs, now - 30 * 86400), "accuracy": accuracy(recs)}

    # ---- camera pictures taken when a print ended (JPEG, one per print, the newest SNAPSHOTS_KEPT are kept)
    @staticmethod
    def _snap_key(ts: Any) -> int | None:
        return ts if isinstance(ts, int) and not isinstance(ts, bool) and 0 < ts < 10 ** 11 else (
            int(ts) if isinstance(ts, float) and ts == ts and 0 < ts < 10 ** 11 else None)

    def has_snapshot(self, ts: Any) -> bool:
        key = self._snap_key(ts)
        if key is None:
            return False
        if not self.dir:
            return key in self._snaps
        return (self.dir / "snapshots" / f"{key}.jpg").is_file()

    def load_snapshot(self, ts: Any) -> bytes | None:
        key = self._snap_key(ts)
        if key is None:
            return None
        if not self.dir:
            return self._snaps.get(key)
        try:
            return (self.dir / "snapshots" / f"{key}.jpg").read_bytes()
        except OSError:
            return None

    def save_snapshot(self, ts: Any, data: bytes) -> None:
        key = self._snap_key(ts)
        if key is None or not data:
            return
        if not self.dir:
            self._snaps[key] = data
            while len(self._snaps) > 10:
                self._snaps.pop(next(iter(self._snaps)))
            return
        folder = self.dir / "snapshots"
        folder.mkdir(exist_ok=True)
        self._atomic_write(folder / f"{key}.jpg", data, binary=True)
        for old in sorted(folder.glob("*.jpg"), key=lambda p: p.stat().st_mtime, reverse=True)[SNAPSHOTS_KEPT:]:
            old.unlink(missing_ok=True)

    # ---- the temperatures during a print: [[time, nozzle, nozzle target, bed, bed target], ...], one file per print
    @staticmethod
    def clean_trace(samples: Any) -> list[list[float]]:
        """Only well-formed samples (five finite numbers, time increasing), at most TRACE_MAX_SAMPLES."""
        out: list[list[float]] = []
        for s in samples if isinstance(samples, list) else []:
            if not isinstance(s, (list, tuple)) or len(s) != 5:
                continue
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or abs(v) == float("inf") for v in s):
                continue
            if not 0 < s[0] < 10 ** 11 or (out and s[0] <= out[-1][0]) or any(not -50 <= v <= 1000 for v in s[1:]):
                continue
            out.append([int(s[0])] + [round(float(v), 1) for v in s[1:]])
        return out[-TRACE_MAX_SAMPLES:]

    def has_trace(self, ts: Any) -> bool:
        key = self._snap_key(ts)
        if key is None:
            return False
        if not self.dir:
            return key in self._traces
        return (self.dir / "traces" / f"{key}.json").is_file()

    def load_trace(self, ts: Any) -> list[list[float]] | None:
        key = self._snap_key(ts)
        if key is None:
            return None
        if not self.dir:
            return self._traces.get(key)
        try:
            return self.clean_trace(json.loads((self.dir / "traces" / f"{key}.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    def save_trace(self, ts: Any, samples: Any) -> bool:
        key = self._snap_key(ts)
        clean = self.clean_trace(samples)
        if key is None or len(clean) < 3:
            return False
        if not self.dir:
            self._traces[key] = clean
            while len(self._traces) > 10:
                self._traces.pop(next(iter(self._traces)))
            return True
        folder = self.dir / "traces"
        folder.mkdir(exist_ok=True)
        self._atomic_write(folder / f"{key}.json", json.dumps(clean, separators=(",", ":")))
        for old in sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[TRACES_KEPT:]:
            old.unlink(missing_ok=True)
        return True

    def clear_prints(self) -> None:
        self._mem.clear()
        self._snaps.clear()
        self._traces.clear()
        if self.dir and (self.dir / "traces").is_dir():
            for f in (self.dir / "traces").glob("*.json"):
                f.unlink(missing_ok=True)
        if self.dir and (self.dir / "snapshots").is_dir():
            for f in (self.dir / "snapshots").glob("*.jpg"):
                f.unlink(missing_ok=True)
        p = self._prints_path
        if p:
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    # ---- model previews (gzip'd toolpath JSON, one per file sent through the panel)
    def save_preview(self, name: str, blob: bytes) -> None:
        key = preview_key(name)
        if not self.dir:
            self._previews[key] = blob
            while len(self._previews) > 5:
                self._previews.pop(next(iter(self._previews)))
            return
        folder = self.dir / "previews"
        folder.mkdir(exist_ok=True)
        self._atomic_write(folder / f"{key}.json.gz", blob, binary=True)
        files = sorted(folder.glob("*.json.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[PREVIEWS_KEPT:]:
            old.unlink(missing_ok=True)

    def has_preview(self, name: str) -> bool:
        key = preview_key(name)
        if not self.dir:
            return key in self._previews
        return (self.dir / "previews" / f"{key}.json.gz").is_file()

    def load_preview(self, name: str) -> bytes | None:
        key = preview_key(name)
        if not self.dir:
            return self._previews.get(key)
        path = self.dir / "previews" / f"{key}.json.gz"
        try:
            return path.read_bytes() if path.parent == self.dir / "previews" else None
        except OSError:
            return None

    def _atomic_write(self, path: Path, text: "str | bytes", binary: bool = False) -> None:
        try:
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
            with os.fdopen(fd, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"})) as fh:
                fh.write(text)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            self.health.ok()
        except OSError as err:
            self.health.failed(f"{path.name} could not be saved", err)
