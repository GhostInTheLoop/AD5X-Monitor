"""Files exported from a slicer (for example OrcaSlicer in its own add-on) into a shared folder.

The folder is only ever *read*, never written or deleted. A file is offered only if it is a plain file directly in the
folder (no links, no sub-folders, no hidden files), has an allowed extension and is a sensible size. Choosing one hands
it to the normal upload staging, so it gets the same checks, preview, slot mapping and spool check as a file uploaded
from the browser.
"""
from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import AsyncIterator

from .uploads import ALLOWED_EXT, UploadError

MAX_LISTED = 200
CHUNK = 64 * 1024


class SlicerFolder:
    def __init__(self, path: str, max_bytes: int) -> None:
        self.path = Path(path) if path else None
        self.max_bytes = max_bytes

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def available(self) -> bool:
        return self.path is not None and self.path.is_dir()

    def list(self) -> list[dict[str, object]]:
        """Newest first. Anything that is not a plain, readable, allowed file is simply not listed."""
        if not self.available():
            return []
        if self.path is None:
            return []
        out: list[dict[str, object]] = []
        try:
            entries = list(os.scandir(self.path))
        except OSError:
            return []
        for e in entries:
            name = e.name
            if name.startswith(".") or "\x00" in name or len(name) > 255 or Path(name).suffix.lower() not in ALLOWED_EXT:
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= self.max_bytes or not os.access(e.path, os.R_OK):
                continue
            out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
        out.sort(key=lambda f: (-int(f["mtime"]), str(f["name"])))
        return out[:MAX_LISTED]

    def size_of(self, name: str) -> int:
        """Size of a listed file; UploadError if the name is not one the folder currently offers."""
        for f in self.list():
            if f["name"] == name:
                return int(f["size"])
        raise UploadError("That file is not in the slicer folder (any more)", 404)

    async def chunks(self, name: str) -> AsyncIterator[bytes]:
        """Stream a listed file. It is opened without following links and re-checked on the open handle."""
        self.size_of(name)                                           # must be exactly a name the folder offers
        if self.path is None:
            raise UploadError("The slicer folder is not set up", 404)
        try:
            fd = os.open(self.path / name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
        except OSError as err:
            raise UploadError("That file cannot be read", 404) from err
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= self.max_bytes:
                raise UploadError("That file cannot be used", 422)
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                while chunk := await asyncio.to_thread(fh.read, CHUNK):
                    yield chunk
        finally:
            if fd != -1:
                os.close(fd)
