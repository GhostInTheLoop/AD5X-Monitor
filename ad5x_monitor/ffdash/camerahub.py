"""One connection to the camera, shared by everyone who is watching.

Many printer cameras (mjpg-streamer and similar) serve only one viewer at a time and answer a second connection by hanging up
or not answering. The app used to open a connection for every viewer (and a second one for every snapshot or test), so they got in
each other's way. Now a single upstream connection is read once and handed to every viewer; it is opened when the
first viewer arrives and closed when the last one leaves, which also frees the camera for anything else.

Viewers are not sent the camera's raw bytes. Each complete picture is cut out and re-sent as its own part (our own boundary, an
exact Content-Length, nothing but whole pictures), and a new viewer starts with the newest picture. Proxies (Home Assistant's
ingress) and browsers handle that far more reliably than a stream joined part-way through a picture.

The newest complete picture is kept while the camera is in use, so a snapshot can reuse it instead of opening a second connection.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections.abc import AsyncIterator

import aiohttp

from .snapshot import MAX_FRAME, camera_error_text, camera_problem, split_frame

log = logging.getLogger("ffdash.camera")

BOUNDARY = "ffdashframe"
CONTENT_TYPE = f"multipart/x-mixed-replace;boundary={BOUNDARY}"


def frame_part(frame: bytes) -> bytes:
    """One picture as a complete multipart part."""
    return b"--%s\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % (BOUNDARY.encode(), len(frame)) + frame + b"\r\n"


class CameraUnavailable(Exception):
    """The camera cannot be watched right now; `reason` is in plain words and `status` the HTTP status to report."""

    def __init__(self, reason: str, status: int = 502) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status


class CameraHub:
    def __init__(self, max_viewers: int = 3, queue_size: int = 4, start_timeout: float = 8.0, lease_seconds: float = 10.0) -> None:
        self.max_viewers, self.queue_size, self.start_timeout, self.lease_seconds = max_viewers, queue_size, start_timeout, lease_seconds
        self.last_viewer: dict | None = None                         # what happened to the most recent live-video viewer (for the card)
        self._lease_until = 0.0
        self._reaper: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._viewers: set[asyncio.Queue] = set()
        self._task: asyncio.Task | None = None
        self._url = ""
        self._ctype: str | None = None
        self._frame: bytes | None = None

    # ---- state
    @property
    def active(self) -> bool:
        """Is the camera being read right now (somebody is watching)?"""
        return self._task is not None and not self._task.done() and self._ctype is not None

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    def latest_frame(self) -> bytes | None:
        """The newest complete picture, while the camera is being watched; otherwise None."""
        return self._frame if self.active else None

    # ---- viewers
    async def attach(self, url: str) -> tuple[str, AsyncIterator[bytes]]:
        """Join the stream (opening the camera if nobody else has). Returns the content type and an iterator of whole pictures (as parts)."""
        async with self._lock:
            if len(self._viewers) >= self.max_viewers:
                raise CameraUnavailable("Too many camera viewers", 429)
            if not self.active or self._url != url:
                await self._start(url)
            queue: asyncio.Queue = asyncio.Queue(self.queue_size)
            if self._frame is not None:
                queue.put_nowait(frame_part(self._frame))            # start on the newest picture instead of waiting for the next one
            self._viewers.add(queue)
            stream = self._iterate(queue)
            weakref.finalize(stream, self._release, queue)           # a viewer that vanished before its first chunk must not keep the camera open
            return CONTENT_TYPE, stream

    async def _iterate(self, queue: asyncio.Queue) -> AsyncIterator[bytes]:
        began, sent, ended_by = time.monotonic(), 0, "viewer"
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    ended_by = "camera"
                    return
                sent += len(chunk)
                yield chunk
        finally:
            self.last_viewer = {"seconds": round(time.monotonic() - began, 1), "kilobytes": sent // 1024, "ended_by": ended_by}
            log.info("A camera viewer left after %.1f s and %d KB (ended by the %s)", time.monotonic() - began, sent // 1024, ended_by)
            self._release(queue)

    def _release(self, queue: asyncio.Queue) -> None:
        self._viewers.discard(queue)
        if not self._viewers and time.monotonic() >= self._lease_until:
            self._stop()                                             # the last viewer left (and nobody is polling pictures): let go of the camera

    # ---- single pictures, for a browser that cannot play the live stream (a picture that is refreshed about three times a second)
    async def frame(self, url: str, wait: float = 3.0) -> bytes:
        """The newest picture. Keeps the one camera connection open while pictures keep being asked for (the lease), then lets go."""
        async with self._lock:
            if not self.active or self._url != url:
                await self._start(url)
            self._lease_until = time.monotonic() + self.lease_seconds
            if self._reaper is None or self._reaper.done():
                self._reaper = asyncio.create_task(self._reap(), name="camera-hub-lease")
        deadline = time.monotonic() + wait
        while self._frame is None and self.active and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if self._frame is None:
            raise CameraUnavailable("The camera did not send a picture in time")
        return self._frame

    def release(self) -> bool:
        """Let go of the camera if nobody is watching live (so that something else, such as the camera tests, can have it)."""
        if self._viewers:
            return False
        self._lease_until = 0.0
        self._stop()
        return True

    async def _reap(self) -> None:
        while time.monotonic() < self._lease_until:
            await asyncio.sleep(max(0.05, self._lease_until - time.monotonic()))
        if not self._viewers:
            self._stop()

    # ---- the one upstream connection
    def _stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
        self._ctype, self._frame = None, None

    async def _start(self, url: str) -> None:
        self._stop()
        for queue in list(self._viewers):                            # viewers of a different address (it changed) are let go
            self._finish(queue)
        self._viewers.clear()
        self._url = url
        ready: asyncio.Future = asyncio.get_running_loop().create_future()
        ready.add_done_callback(lambda f: f.cancelled() or f.exception())       # never "exception was never retrieved"
        self._task = asyncio.create_task(self._pump(url, ready), name="camera-hub")
        try:
            await asyncio.wait_for(asyncio.shield(ready), self.start_timeout)
        except asyncio.TimeoutError:
            self._stop()
            raise CameraUnavailable("The camera did not answer in time") from None
        except CameraUnavailable:
            self._stop()
            raise

    async def _pump(self, url: str, ready: asyncio.Future) -> None:
        pending = b""
        me = asyncio.current_task()
        try:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=4, sock_read=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    problem = camera_problem(resp.status, ctype)
                    if problem:
                        if not ready.done():
                            ready.set_exception(CameraUnavailable(problem))
                        return
                    self._ctype = ctype
                    if not ready.done():
                        ready.set_result(ctype)
                    async for chunk in resp.content.iter_chunked(16384):
                        pending = self._remember(pending + chunk)
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            if not ready.done():
                ready.set_exception(CameraUnavailable(camera_error_text(err, url)))
            else:
                log.info("The camera stream ended: %s", err.__class__.__name__)
        finally:
            if not ready.done():
                ready.cancel()
            if self._task is me:                                      # not when a newer connection has already taken over
                self._ctype = None
                for queue in list(self._viewers):                     # the camera stopped: every viewer's stream ends
                    self._finish(queue)

    def _remember(self, pending: bytes) -> bytes:
        """Keep the newest complete picture; return what is left over (bounded)."""
        while True:
            frame, pending = split_frame(pending)
            if frame is None:
                return pending[-2 * MAX_FRAME:]
            self._frame = frame
            self._broadcast(frame_part(frame))

    def _broadcast(self, chunk: bytes) -> None:
        for queue in list(self._viewers):
            if queue.full():                                          # a slow viewer misses whole pictures; it never holds up the others
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(chunk)

    def _finish(self, queue: asyncio.Queue) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(None)
