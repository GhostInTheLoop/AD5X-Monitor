"""Staging area for files uploaded through the panel before they are sent to the printer.

A file is first streamed into a private temporary directory (size-capped, extension allow-listed, name
sanitized), inspected, and only then sent to the printer after the user confirms. Nothing is kept: files are
removed after sending, on discard, when they expire, and when the app stops.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from .toolpath import PreviewError, build_preview

log = logging.getLogger("ffdash.uploads")

ALLOWED_EXT = {".gcode", ".3mf", ".gx"}
_BAD = re.compile(r"[^A-Za-z0-9 ._()+-]")
MAX_NAME = 120


class UploadError(Exception):
    """A rejected upload; ``status`` is the HTTP status to report."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def safe_name(raw: str) -> str:
    """Reduce a client-supplied name to a harmless file name with an allowed extension."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _BAD.sub("_", name).strip(" .")
    name = re.sub(r"\.{2,}", ".", name)
    suffix = Path(name).suffix.lower()
    if not name or suffix not in ALLOWED_EXT:
        raise UploadError("Only .gcode, .3mf and .gx files can be uploaded", 415)
    if len(name) > MAX_NAME:
        stem = name[: -len(suffix)][: MAX_NAME - len(suffix)]
        name = stem + suffix
    return name


@dataclass
class Upload:
    id: str
    name: str
    path: Path
    size: int
    created: float = field(default_factory=time.time)
    info: dict[str, Any] = field(default_factory=dict)
    thumb: bytes | None = None                      # the 3MF's own preview picture (PNG)
    preview_task: "asyncio.Future[dict[str, Any] | None] | None" = None


def inspect(path: Path, name: str) -> tuple[dict[str, Any], bytes | None]:
    """Describe an uploaded file. For a sliced 3MF this lists the tools (colors/materials) it uses."""
    from flashforge.threemf import ThreeMFError, ThreeMFMultiplePlatesError, ThreeMFNotSlicedError, parse_3mf

    info: dict[str, Any] = {"name": name, "kind": path.suffix.lower().lstrip("."), "tools": [], "warnings": []}
    if path.suffix.lower() != ".3mf":
        return info, None
    try:
        meta = parse_3mf(path, file_name=name)
    except ThreeMFNotSlicedError as err:
        raise UploadError("This 3MF has not been sliced. Slice the plate and export the sliced file.", 422) from err
    except ThreeMFMultiplePlatesError as err:
        raise UploadError(f"This 3MF holds {err.plate_count} plates. Export a single sliced plate.", 422) from err
    except (ThreeMFError, OSError) as err:
        raise UploadError("Could not read this 3MF file", 422) from err
    info["tools"] = [
        {"tool_id": f.tool_id, "color": f.color, "material": f.material_name, "used_g": f.used_g} for f in meta.filaments
    ]
    info.update(
        estimated_time_s=meta.estimated_time_s, weight_g=meta.total_weight_g, layers=meta.layer_count,
        warnings=[w.message for w in meta.warnings][:5],
        has_preview=bool(meta.thumbnail_png),
    )
    return info, meta.thumbnail_png


class UploadStore:
    def __init__(self, max_bytes: int, max_pending: int = 3, ttl: float = 3600.0, root: Path | None = None) -> None:
        self.max_bytes, self.max_pending, self.ttl = max_bytes, max_pending, ttl
        self._root = root
        self.items: dict[str, Upload] = {}

    def _preview(self, path: Path, info: dict[str, Any]) -> dict[str, Any] | None:
        """Best effort: a drawing of the sliced toolpath. Any failure just means no drawing."""
        colors = {t["tool_id"]: t["color"] for t in info.get("tools", []) if t.get("color")}
        try:
            return build_preview(path, colors)
        except PreviewError:
            return None
        except Exception:  # never let a parsing surprise affect the upload itself
            return None

    @staticmethod
    def _log_preview(name: str, info: dict[str, Any], fut: "asyncio.Future[dict[str, Any] | None]", seconds: float = 0.0) -> None:
        """So the log shows, at upload time, whether a drawing of the toolpath could be built (and how many layers)."""
        if fut.cancelled():
            return
        data = None if fut.exception() else fut.result()
        if data:
            log.info("Built the 3D drawing for %r in %.0f s: %s layers (file says %s)", name, seconds, data.get("layer_count"), info.get("layers") or "unknown")
        else:
            log.info("Could not build a 3D drawing for %r (after %.0f s)", name, seconds)

    @property
    def root(self) -> Path:
        """Created on first use, so an idle app leaves nothing on disk."""
        if self._root is None:
            self._root = Path(tempfile.mkdtemp(prefix="ffdash-upload-"))
        self._root.mkdir(parents=True, exist_ok=True)
        return self._root

    def purge(self) -> None:
        now = time.time()
        for uid in [u for u, it in self.items.items() if now - it.created > self.ttl]:
            self.discard(uid)

    def get(self, uid: str) -> Upload | None:
        self.purge()
        return self.items.get(uid)

    def discard(self, uid: str) -> None:
        item = self.items.pop(uid, None)
        if item and item.preview_task and not item.preview_task.done():
            item.preview_task.cancel()
        if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", uid or ""):  # ids we mint look like this; never build paths from anything else
            shutil.rmtree(self.root / uid, ignore_errors=True)

    def release(self, uid: str) -> "Upload | None":
        """After a send: forget the upload, but keep its files until the drawing has finished being read from them."""
        item = self.items.pop(uid, None)
        if item is None or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", uid or ""):
            return item
        folder = self.root / uid
        if item.preview_task is None or item.preview_task.done():
            shutil.rmtree(folder, ignore_errors=True)
        else:
            item.preview_task.add_done_callback(lambda _f, f=folder: shutil.rmtree(f, ignore_errors=True))
        return item

    def close(self) -> None:
        if self._root is not None:
            shutil.rmtree(self._root, ignore_errors=True)
        self.items.clear()

    async def receive(self, raw_name: str, chunks: AsyncIterator[bytes], declared: int | None = None) -> Upload:
        name = safe_name(raw_name)
        if declared is not None and declared > self.max_bytes:
            raise UploadError(f"File is larger than the {self.max_bytes // (1024 * 1024)} MB limit", 413)
        self.purge()
        if len(self.items) >= self.max_pending:
            raise UploadError("Too many uploads waiting; send or discard one first", 429)
        uid = secrets.token_urlsafe(16)
        folder = self.root / uid
        folder.mkdir()
        path = folder / name
        size = 0
        try:
            with open(path, "wb") as fh:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise UploadError(f"File is larger than the {self.max_bytes // (1024 * 1024)} MB limit", 413)
                    fh.write(chunk)
            if size == 0:
                raise UploadError("The file is empty", 400)
            info, thumb = await asyncio.to_thread(inspect, path, name)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        item = Upload(uid, name, path, size, info=info, thumb=thumb)
        item.preview_task = asyncio.ensure_future(asyncio.to_thread(self._preview, path, info))
        started = time.monotonic()
        item.preview_task.add_done_callback(lambda fut, n=name: self._log_preview(n, info, fut, time.monotonic() - started))
        self.items[uid] = item
        return item
