"""Print alerts: detect job transitions from the status stream and deliver them to a webhook.

Home Assistant's webhook trigger is the intended receiver: the add-on only posts one small JSON message to a
URL you configure, so it needs no access to Home Assistant's API.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("ffdash.events")

ACTIVE = {"heating", "calibrating", "printing", "paused", "pausing"}


def validate_webhook_url(url: str) -> str:
    """Accept only a plain http(s) URL without embedded credentials."""
    url = (url or "").strip()
    if not url:
        return ""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ValueError("The alert webhook must be an http(s) URL without a user name or password")
    return url


class JobEvents:
    """Turns successive printer states into events: started, paused, resumed, finished, cancelled, failed."""

    def __init__(self) -> None:
        self.prev: str | None = None
        self.active = False
        self.file = ""
        self.snap: dict[str, Any] = {}  # last numbers seen while a job was active

    def feed(self, st: dict[str, Any]) -> list[dict[str, Any]]:
        state = st.get("state", "unknown")
        if state in ("unknown", "busy"):  # transient/unknown: neither a start nor an end
            return []
        if st.get("file"):
            self.file = st["file"]
        if state in ACTIVE:
            self.snap = {k: st.get(k, 0) for k in ("progress", "layer", "total_layers", "elapsed_s")}
            self.snap["filament_g"] = (st.get("filament") or {}).get("weight_g", 0)
        if self.prev is None:  # first sight: remember it, but do not announce a job that was already running
            self.prev, self.active = state, state in ACTIVE
            return []
        prev, self.prev = self.prev, state
        names: list[str] = []
        if state in ACTIVE and not self.active:
            self.active = True
            names.append("started")
        elif self.active:
            if state == "paused" and prev != "paused":
                names.append("paused")
            elif state == "printing" and prev == "paused":
                names.append("resumed")
            elif state in ("completed", "cancelled", "error"):
                names.append({"completed": "finished", "cancelled": "cancelled", "error": "failed"}[state])
                self.active = False
            elif state == "ready":  # job ended without a recognised final state
                self.active = False
        return [self._payload(n, st) for n in names]

    def _payload(self, name: str, st: dict[str, Any]) -> dict[str, Any]:
        ended = name in ("finished", "cancelled", "failed")
        snap = self.snap if ended else {}
        out = {
            "event": name, "state": st.get("state"), "printer": st.get("name", ""), "file": self.file,
            "progress": st.get("progress") or snap.get("progress", 0), "layer": st.get("layer") or snap.get("layer", 0),
            "total_layers": st.get("total_layers") or snap.get("total_layers", 0),
            "elapsed_s": st.get("elapsed_s") or snap.get("elapsed_s", 0), "time": int(time.time()),
        }
        if ended:
            out["filament_g"] = snap.get("filament_g") or (st.get("filament") or {}).get("weight_g", 0)
        if name == "failed":
            out["error_code"] = st.get("error_code", "")
        return out


class Notifier:
    """POSTs events to the webhook. Failures are logged (without the URL) and never raised."""

    def __init__(self, url: str) -> None:
        self.url = url

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    async def send(self, event: dict[str, Any]) -> bool:
        if not self.url:
            return False
        for attempt in (1, 2):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                    async with s.post(self.url, json=event) as r:
                        if r.status < 300:
                            log.info("Sent alert: %s", event["event"])
                            return True
                        log.warning("Alert webhook answered HTTP %s (attempt %d)", r.status, attempt)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
                log.warning("Could not deliver alert %r: %s (attempt %d)", event["event"], err.__class__.__name__, attempt)
            if attempt == 1:
                await asyncio.sleep(2)
        return False
