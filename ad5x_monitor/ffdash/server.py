"""FastAPI app: read-only status plus guarded printer management."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import json
import logging
import re
import time
from urllib.parse import urlparse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiohttp
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .events import ACTIVE
from .export import prints_csv
from .limits import BodyLimit
from .camerahub import CameraHub, CameraUnavailable
from .snapshot import diagnose_camera
from .maintenance import MaintenanceError
from . import backup as backup_file
from .queue import QueueError
from .backend import IDLE_STATES, Backend, CommandError, make_backend, sniff_image_type
from .config import THEMES, Settings, is_loopback
from .slicer import SlicerFolder
from .spools import SpoolError
from .toolpath import pack
from .uploads import UploadError, UploadStore

log = logging.getLogger("ffdash")
THUMB_TTL_S = 600.0     # a file list picture is remembered this long, so the printer is not asked again and again
THUMB_KEPT = 64
THUMB_PARALLEL = 2      # the printer's small web server copes badly with many requests at once
DRAWING_WAIT_S = 5.0    # how long a send waits for the drawing before finishing it in the background
audit = logging.getLogger("ffdash.audit")
STATIC = Path(__file__).parent / "static"
COOKIE = "ffdash_session"
MAX_BODY = 4 * 1024 * 1024    # the largest request body accepted for anything but a file upload
# Common starting temperatures (nozzle, bed). Always clamped to the configured maximums.
PRESETS = {"PLA": (210, 60), "PETG": (240, 80), "ABS": (250, 100), "TPU": (225, 50)}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


# ------------------------------------------------------------------ session cookies


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_token(settings: Settings, now: float | None = None) -> str:
    """expiry.nonce.signature: the nonce makes every session distinct, so that one can be revoked by logging out."""
    body = f"{int((now or time.time()) + settings.session_ttl)}.{secrets.token_hex(8)}"
    return f"{body}.{_sign(settings.session_secret, body)}"


def token_parts(settings: Settings, token: str | None, now: float | None = None) -> tuple[int, str] | None:
    """(expiry, nonce) of a genuine, unexpired token; None for anything else."""
    parts = (token or "").split(".")
    if len(parts) != 3 or len(token or "") > 200:
        return None
    exp, nonce, sig = parts
    if not exp.isdigit() or not re.fullmatch(r"[0-9a-f]{16}", nonce) or not hmac.compare_digest(sig, _sign(settings.session_secret, f"{exp}.{nonce}")):
        return None
    return (int(exp), nonce) if int(exp) > (now or time.time()) else None


def valid_token(settings: Settings, token: str | None, now: float | None = None, revoked: Any = ()) -> bool:
    parts = token_parts(settings, token, now)
    return parts is not None and parts[1] not in revoked


class LoginLimiter:
    """5 failed attempts per minute per client address."""

    def __init__(self, limit: int = 5, window: float = 60.0) -> None:
        self.limit, self.window = limit, window
        self.fails: dict[str, list[float]] = {}

    def blocked(self, key: str) -> bool:
        now = time.time()
        recent = [t for t in self.fails.get(key, []) if now - t < self.window]
        self.fails[key] = recent
        return len(recent) >= self.limit

    MAX_KEYS = 1024

    def record_failure(self, key: str) -> None:
        now = time.time()
        self.fails.setdefault(key, []).append(now)
        if len(self.fails) > self.MAX_KEYS:                       # many addresses failing: forget the old ones, never grow without bound
            self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < self.window}
            while len(self.fails) > self.MAX_KEYS:
                self.fails.pop(next(iter(self.fails)))


# ------------------------------------------------------------------ request models


class LoginBody(BaseModel):
    password: str = Field(max_length=256)


class CancelBody(BaseModel):
    confirm: bool = False


class LedBody(BaseModel):
    on: bool


class SpeedBody(BaseModel):
    percent: int


class TempBody(BaseModel):
    target: str = Field(pattern="^(nozzle|bed)$")
    value: int


class FanBody(BaseModel):
    fan: str = Field(pattern="^(cooling|chamber)$")
    percent: int


class PresetBody(BaseModel):
    preset: str = Field(max_length=16)


class SlotBody(BaseModel):
    material: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 +._-]{0,15}$")
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class StageSlicerBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class SendBody(BaseModel):
    start: bool = False
    leveling: bool = True
    confirm: bool = False
    mapping: dict[int, int] = Field(default_factory=dict)  # tool index -> material station slot (1-4)


class MaintenanceBody(BaseModel):
    name: str | None = None
    every_h: float | None = None


class HoursBody(BaseModel):
    hours: float


class DeleteFileBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    confirm: bool = False


class DrawingBody(BaseModel):
    mapping: dict[int, int] = Field(default_factory=dict)  # tool index -> material station slot (1-4), used to colour the drawing


class PrintBody(BaseModel):
    file: str = Field(min_length=1, max_length=255)
    leveling: bool = True
    confirm: bool = False
    # tool index -> material station slot (1-4)
    mapping: dict[int, int] = Field(default_factory=dict)


# ------------------------------------------------------------------ app factory


def create_app(settings: Settings, backend: Backend | None = None, manage_backend: bool = True) -> FastAPI:
    backend = backend or make_backend(settings)
    limiter = LoginLimiter()
    revoked: dict[str, int] = {}                     # session nonces that were logged out, until they would have expired

    def session_ok(request: Request) -> bool:
        return valid_token(settings, request.cookies.get(COOKIE), revoked=revoked)
    # One hub per backend, not per app: the read-only view is a second app on the same printer, and a one-viewer camera must still
    # see only one connection. It also lets a snapshot reuse the live picture instead of opening another connection.
    camera_hub = getattr(backend, "camera_hub", None) or CameraHub(max_viewers=3)
    backend.camera_hub = camera_hub
    store = UploadStore(settings.max_upload_mb * 1024 * 1024)
    slicer = SlicerFolder(settings.slicer_dir, settings.max_upload_mb * 1024 * 1024)
    presets = {n: (min(t, settings.max_nozzle), min(b, settings.max_bed)) for n, (t, b) in PRESETS.items()}

    drawing_tasks: set[asyncio.Future] = set()      # drawings still being finished after a send

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if manage_backend:                              # a second app sharing this backend (the read-only view) must not start or stop it
            await backend.start()
        try:
            yield
        finally:
            for t in list(drawing_tasks):
                t.cancel()
            if manage_backend:
                await backend.stop()
            store.close()

    app = FastAPI(title="FlashForge Dashboard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # Only a file upload may carry a large body. Behind Home Assistant's ingress a body arrives without a declared length, so this
    # reads it up to the limit instead of demanding one (see limits.py).
    app.add_middleware(BodyLimit, limit=MAX_BODY)

    # Home Assistant shows an ingress add-on inside an iframe of its own origin, so that (and only that) is
    # allowed to frame us; standalone, nothing may.
    csp = CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'") if settings.ingress else CSP

    host_checked = (is_loopback(settings.bind) or bool(settings.allowed_hosts)) and not settings.ingress
    allowed_hosts = {"localhost", "127.0.0.1", "::1", settings.bind.lower(), *settings.allowed_hosts}

    def client_key(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def hostname(header: str) -> str:
        h = header.strip().lower()
        if h.startswith("["):
            return h[1:].split("]", 1)[0]
        return h.rsplit(":", 1)[0] if h.count(":") == 1 else h

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        # Ingress mode: Home Assistant already authenticated the user. Accept only HA's proxy, so
        # nothing else on the Docker network (other add-ons, containers) can reach the controls.
        if settings.ingress and client_key(request) != settings.ingress_peer:
            return JSONResponse({"detail": "Forbidden"}, status_code=403)
        # DNS-rebinding defence: only answer for hostnames we expect.
        if host_checked and hostname(request.headers.get("host", "")) not in allowed_hosts:
            return JSONResponse({"detail": "Unexpected Host header"}, status_code=400)
        if path.startswith("/api/"):
            if request.method not in ("GET", "HEAD"):
                # Custom header forces a CORS preflight, which we never grant; Origin must also match.
                origin = request.headers.get("origin")
                # Behind HA ingress the browser's Origin is HA's address, passed on as X-Forwarded-Host.
                seen_host = (request.headers.get("x-forwarded-host") if settings.ingress else None) or request.headers.get("host", "")
                if request.headers.get("x-ff-request") != "1" or (
                    origin and hostname(origin.split("://", 1)[-1].split("/", 1)[0]) != hostname(seen_host)
                ):
                    return JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
            if (
                settings.auth_required
                and path not in ("/api/login", "/api/config")
                and not session_ok(request)
            ):
                return JSONResponse({"detail": "Login required"}, status_code=401)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def need_control(request: Request, action: str) -> None:
        if settings.read_only:
            raise HTTPException(403, "Dashboard is in read-only mode")
        audit.info("%s from %s", action, client_key(request))

    async def run(ok_coro) -> dict[str, Any]:
        try:
            ok = await ok_coro
        except CommandError as err:
            raise HTTPException(409, str(err)) from err
        except Exception as err:  # printer/network failure; details stay in the server log
            log.warning("command failed: %s", err.__class__.__name__)
            raise HTTPException(502, "Printer command failed") from err
        if not ok:
            why = backend.last_printer_message()                       # the printer's own reason, as the printer library logged it
            raise HTTPException(409, f"Printer rejected the command ({why})" if why else "Printer rejected the command")
        return {"ok": True}

    # ---- session
    @app.get("/api/config")
    async def config(request: Request):
        if settings.auth_required and not session_ok(request):         # before logging in, only what the login screen needs
            return {"auth_required": True, "authenticated": False}
        return {
            "auth_required": settings.auth_required,
            "authenticated": True,
            "read_only": settings.read_only,
            "storage": backend.health.snapshot(),
            "slicer_url": settings.slicer_url,
            "currency": settings.currency,
            "energy": {"kwh_price": settings.kwh_price, "watts": settings.printer_watts},
            "delete_files": settings.experimental_delete and not settings.read_only,
            "limits": {"nozzle": settings.max_nozzle, "bed": settings.max_bed, "speed": [settings.min_speed, settings.max_speed], "upload_mb": settings.max_upload_mb},
            "presets": {n: {"nozzle": t, "bed": b} for n, (t, b) in presets.items()},
        }

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response):
        key = client_key(request)
        if not settings.auth_required:
            return {"ok": True}
        if limiter.blocked(key):
            raise HTTPException(429, "Too many attempts; wait a minute")
        if not hmac.compare_digest(body.password.encode(), (settings.password or "").encode()):
            limiter.record_failure(key)
            await asyncio.sleep(0.5)
            raise HTTPException(401, "Wrong password")
        response.set_cookie(
            COOKIE, make_token(settings), max_age=settings.session_ttl, httponly=True,
            samesite="strict", secure=request.url.scheme == "https", path="/",
        )
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        parts = token_parts(settings, request.cookies.get(COOKIE))
        if parts is not None:                                           # the cookie is deleted here, and the session itself ends too
            now = time.time()
            for nonce in [n for n, e in revoked.items() if e <= now]:
                del revoked[nonce]
            revoked[parts[1]] = parts[0]
            while len(revoked) > 4096:
                revoked.pop(next(iter(revoked)))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    # ---- monitoring
    @app.get("/api/status")
    async def status():
        st = dict(backend.status())
        plan = getattr(backend.spools, "active", None)                    # the slots chosen when this print was started from the panel
        if plan and plan.get("file") == st.get("file"):
            st["plan_slots"] = {str(t["tool"]): t["slot"] for t in plan.get("tools", []) if isinstance(t.get("tool"), int)}
        st["has_model"] = bool(st.get("file")) and backend.has_preview(st["file"])   # so the page only asks when a drawing exists
        st["storage"] = backend.health.snapshot()                                     # lets the page warn if saving stops working
        return st

    @app.get("/api/history")
    async def history():
        return backend.history()

    @app.get("/api/files")
    async def files():
        return await backend.files()

    thumb_cache: dict[str, tuple[float, bytes]] = {}
    thumb_pending: dict[str, asyncio.Future] = {}
    thumb_gate = asyncio.Semaphore(THUMB_PARALLEL)

    async def fetch_picture(name: str) -> bytes:
        async with thumb_gate:                                       # a few at a time: ten pictures must not hit the printer at once
            try:
                data = await backend.thumbnail(name)
            except Exception as err:
                log.info("Could not fetch the picture for a file: %s", err.__class__.__name__)
                raise HTTPException(503, "The printer did not provide the picture") from err
        if not data or sniff_image_type(data) == "application/octet-stream":
            raise HTTPException(404, "No thumbnail")
        thumb_cache[name] = (time.monotonic(), data)
        while len(thumb_cache) > THUMB_KEPT:
            thumb_cache.pop(next(iter(thumb_cache)))
        return data

    # ---- maintenance reminders (counted in print hours)
    def maint_call(fn, *args):
        try:
            return fn(*args)
        except MaintenanceError as err:
            raise HTTPException(err.status, str(err)) from err

    @app.get("/api/maintenance")
    async def maintenance_view():
        return backend.maintenance.view()

    @app.post("/api/maintenance/tasks")
    async def maintenance_create(body: MaintenanceBody, request: Request):
        need_control(request, "maintenance-add")
        return maint_call(backend.maintenance.create, body.name, body.every_h)

    @app.put("/api/maintenance/tasks/{tid}")
    async def maintenance_update(tid: str, body: MaintenanceBody, request: Request):
        need_control(request, "maintenance-edit")
        return maint_call(backend.maintenance.update, tid, body.model_dump(exclude_none=True))

    @app.post("/api/maintenance/tasks/{tid}/done")
    async def maintenance_done(tid: str, request: Request):
        need_control(request, "maintenance-done")
        return maint_call(backend.maintenance.done, tid)

    @app.delete("/api/maintenance/tasks/{tid}")
    async def maintenance_delete(tid: str, request: Request):
        need_control(request, "maintenance-delete")
        maint_call(backend.maintenance.delete, tid)
        return {"ok": True}

    @app.put("/api/maintenance/hours")
    async def maintenance_hours(body: HoursBody, request: Request):
        need_control(request, "maintenance-hours")
        maint_call(backend.maintenance.set_hours, body.hours)
        return backend.maintenance.view()

    @app.post("/api/files/delete")
    async def delete_file(body: DeleteFileBody, request: Request):
        """Experimental: ask the printer to delete a stored file, and report whether it really went."""
        need_control(request, f"delete-file {body.name[:80]!r}")
        if not settings.experimental_delete:
            raise HTTPException(403, "Deleting files is turned off in the add-on options")
        if not body.confirm:
            raise HTTPException(400, "Deleting requires confirm=true")
        if backend.status().get("state") not in IDLE_STATES:
            raise HTTPException(409, "Printer is busy")
        try:
            result = await backend.delete_file(body.name)
        except CommandError as err:
            raise HTTPException(409, str(err)) from err
        return result

    @app.get("/api/files/thumb")
    async def thumb(name: str):
        # Only names the printer itself listed are ever forwarded to it. The list the page already has is used; the printer
        # is asked for a fresh list only when the name is not in it (a file that was just added).
        if name not in {f["name"] for f in backend.known_files()} and name not in {f["name"] for f in await backend.files()}:
            raise HTTPException(404, "Unknown file")
        hit = thumb_cache.get(name)
        if hit is not None and time.monotonic() - hit[0] < THUMB_TTL_S:
            data = hit[1]
        else:
            fut = thumb_pending.get(name)
            if fut is None:                                          # requests for the same picture share one fetch
                fut = thumb_pending[name] = asyncio.ensure_future(fetch_picture(name))
                fut.add_done_callback(lambda f, n=name: (thumb_pending.pop(n, None), f.cancelled() or f.exception()))
            data = await asyncio.shield(fut)
        return Response(data, media_type=sniff_image_type(data), headers={"Cache-Control": "private, max-age=300"})

    camera_logged: list[str] = []                         # the last reason we logged, so that a problem is reported once, not every few seconds

    def note_camera(reason: str) -> None:
        if reason and (not camera_logged or camera_logged[-1] != reason):
            log.warning("Camera: %s", reason)
        camera_logged[:] = [reason]

    @app.post("/api/camera/start")
    async def camera_start(request: Request):
        """Ask the printer to start its camera stream (it can be off until asked)."""
        need_control(request, "camera-start")
        return {"ok": await backend.start_camera()}

    diagnose_lock = asyncio.Lock()
    diagnosed_at = [0.0]

    @app.get("/api/camera/diagnose")
    async def camera_diagnose():
        """Try the usual ways to reach the camera and say what happens (only the printer or the configured camera is contacted)."""
        host = (urlparse(backend.camera_url).hostname if backend.camera_url else "") or getattr(backend, "host", "") or ""
        port = (urlparse(backend.camera_url).port if backend.camera_url else None) or 8080
        if diagnose_lock.locked() or time.monotonic() - diagnosed_at[0] < 3.0:
            raise HTTPException(429, "A camera test is already running; wait a moment")
        async with diagnose_lock:
            camera_hub.release()                               # these tests need the camera to themselves (unless somebody is watching live)
            results = await diagnose_camera(host, port)
            diagnosed_at[0] = time.monotonic()
        if camera_hub.active:                                  # these tests open extra connections, which a one-viewer camera may refuse
            results.insert(0, {"test": "Live view", "ok": True, "result": "is using the camera right now, so the other tests below may be refused"})
        log.info("Camera test: " + "; ".join(f"{r['test']}: {r['result']}" for r in results))
        return {"host": host, "results": results}

    @app.get("/api/camera/frame")
    async def camera_frame():
        """The newest camera picture (the page asks for it about three times a second when live video will not play)."""
        url = backend.camera_url
        if not url:
            raise HTTPException(404, "No camera")
        try:
            data = await camera_hub.frame(url)
        except CameraUnavailable as err:
            note_camera(err.reason)
            raise HTTPException(err.status, "Camera unavailable") from err
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/camera/check")
    async def camera_check():
        """Can the live view open the camera? Says why not, in plain words (the picture itself just breaks)."""
        url = backend.camera_url
        if not url:
            return {"ok": False, "reason": "The printer did not report a camera address", "last_viewer": camera_hub.last_viewer}
        try:                                                   # through the shared connection: a separate one would collide with it on a one-viewer camera
            await camera_hub.frame(url, wait=4.0)
        except CameraUnavailable as err:
            note_camera(err.reason)
            return {"ok": False, "reason": err.reason, "last_viewer": camera_hub.last_viewer}
        note_camera("")
        return {"ok": True, "reason": "", "last_viewer": camera_hub.last_viewer}

    @app.get("/api/camera")
    async def camera():
        url = backend.camera_url
        if not url:
            raise HTTPException(404, "No camera")
        try:                                                     # every viewer shares one connection to the camera (see camerahub.py)
            ctype, stream = await camera_hub.attach(url)
        except CameraUnavailable as err:
            if err.status != 429:
                note_camera(err.reason)
            raise HTTPException(err.status, err.reason if err.status == 429 else "Camera unavailable") from err
        note_camera("")
        return StreamingResponse(stream, media_type=ctype)

    # ---- management
    @app.post("/api/job/pause")
    async def pause(request: Request):
        need_control(request, "pause")
        return await run(backend.pause())

    @app.post("/api/job/resume")
    async def resume(request: Request):
        need_control(request, "resume")
        return await run(backend.resume())

    @app.post("/api/job/cancel")
    async def cancel(body: CancelBody, request: Request):
        need_control(request, "cancel")
        if not body.confirm:
            raise HTTPException(400, "Cancel requires confirm=true")
        return await run(backend.cancel())

    @app.post("/api/job/clear")
    async def clear(request: Request):
        need_control(request, "clear-platform")
        return await run(backend.clear_platform())

    @app.post("/api/led")
    async def led(body: LedBody, request: Request):
        need_control(request, f"led={body.on}")
        return await run(backend.set_led(body.on))

    @app.post("/api/speed")
    async def speed(body: SpeedBody, request: Request):
        need_control(request, f"speed={body.percent}")
        if not settings.min_speed <= body.percent <= settings.max_speed:
            raise HTTPException(422, f"Speed must be {settings.min_speed}-{settings.max_speed}%")
        if backend.status().get("state") != "printing":
            raise HTTPException(409, "Speed can only be changed while printing")
        return await run(backend.set_speed(body.percent))

    @app.post("/api/fan")
    async def fan(body: FanBody, request: Request):
        need_control(request, f"fan {body.fan}={body.percent}")
        if not 0 <= body.percent <= 100:
            raise HTTPException(422, "Fan speed must be 0-100%")
        if backend.status().get("state") != "printing":
            raise HTTPException(409, "Fan speed can only be changed while printing")
        return await run(backend.set_fan(body.fan, body.percent))

    @app.post("/api/preheat")
    async def preheat(body: PresetBody, request: Request):
        need_control(request, f"preheat {body.preset[:16]}")
        if body.preset not in presets:
            raise HTTPException(422, "Unknown preset")
        if backend.status().get("state") not in IDLE_STATES:
            raise HTTPException(409, "Preheating is only available when the printer is idle")
        nozzle, bed = presets[body.preset]
        await run(backend.set_temp("nozzle", nozzle))
        return await run(backend.set_temp("bed", bed))

    @app.post("/api/cooldown")
    async def cooldown(request: Request):
        need_control(request, "cooldown")
        if backend.status().get("state") not in IDLE_STATES:
            raise HTTPException(409, "Use Cancel to stop a print; cooling down is only for an idle printer")
        await run(backend.set_temp("nozzle", 0))
        return await run(backend.set_temp("bed", 0))

    @app.get("/api/prints")
    async def prints(limit: int = Query(50, ge=1, le=500)):
        return backend.prints(limit)

    @app.get("/api/prints/snapshot/{ts}")
    async def print_snapshot(ts: int):
        data = backend.load_snapshot(ts)
        if not data or sniff_image_type(data) != "image/jpeg":
            raise HTTPException(404, "No picture")
        return Response(data, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/prints/pictures/{ts}")
    async def print_pictures(ts: int):
        times = backend.store.progress_times(ts)
        if not times:
            raise HTTPException(404, "No progress pictures")
        return {"times": times}

    @app.get("/api/prints/pictures/{ts}/{number}")
    async def print_picture(ts: int, number: int):
        data = backend.store.load_progress_picture(ts, number)
        if not data or sniff_image_type(data) != "image/jpeg":
            raise HTTPException(404, "No picture")
        return Response(data, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})

    @app.get("/api/prints/trace/{ts}")
    async def print_trace(ts: int):
        samples = backend.store.load_trace(ts)
        if not samples:
            raise HTTPException(404, "No temperature graph")
        return {"samples": samples}

    @app.get("/api/prints/summary")
    async def prints_summary():
        return backend.prints_summary()

    @app.get("/api/prints/export.csv")
    async def prints_export():
        return Response(prints_csv(backend.all_prints()), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="ad5x-prints.csv"', "Cache-Control": "no-store"})

    # ---- one backup file for everything worth keeping (spools, maintenance, print history)
    @app.get("/api/backup")
    async def download_backup():
        data = backup_file.make(backend.spools, backend.maintenance, backend.store)
        return Response(json.dumps(data), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="ad5x-monitor-backup.json"', "Cache-Control": "no-store"})

    @app.post("/api/backup/check")
    async def check_backup(request: Request):
        need_control(request, "check-backup")
        try:
            return backup_file.check(await capped_json(request, MAX_BODY))
        except backup_file.BackupError as err:
            raise HTTPException(err.status, str(err)) from err

    @app.post("/api/backup/restore")
    async def restore_backup(request: Request):
        need_control(request, "restore-backup")
        data = await capped_json(request, MAX_BODY)
        if data.get("confirm") is not True:
            raise HTTPException(400, "Restoring requires confirm=true")
        try:
            return backup_file.restore(data.get("backup"), backend.spools, backend.maintenance, backend.store)
        except backup_file.BackupError as err:
            raise HTTPException(err.status, str(err)) from err

    @app.delete("/api/prints")
    async def clear_prints(request: Request):
        need_control(request, "clear-print-log")
        backend.clear_prints()
        return {"ok": True}

    @app.post("/api/temp")
    async def temp(body: TempBody, request: Request):
        need_control(request, f"temp {body.target}={body.value}")
        limit = settings.max_nozzle if body.target == "nozzle" else settings.max_bed
        if not 0 <= body.value <= limit:
            raise HTTPException(422, f"{body.target} target must be 0-{limit} C")
        return await run(backend.set_temp(body.target, body.value))

    @app.post("/api/slots/{slot}")
    async def edit_slot(slot: int, body: SlotBody, request: Request):
        need_control(request, f"edit-slot {slot} {body.material} {body.color}")
        if not 1 <= slot <= 4:
            raise HTTPException(422, "Slot must be 1-4")
        st = backend.status()
        if not st.get("station"):
            raise HTTPException(409, "This printer has no material station")
        if st.get("state") in ACTIVE:
            raise HTTPException(409, "Slots cannot be edited during a print")
        return await run(backend.configure_slot(slot, body.material, body.color.upper()))

    async def capped_json(request: Request, limit: int = 1024 * 1024) -> dict[str, Any]:
        """Read a JSON object body, refusing anything larger than `limit` bytes."""
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > limit:
                raise HTTPException(413, "Request body too large")
        try:
            data = json.loads(raw or b"{}")
        except ValueError as err:
            raise HTTPException(400, "Body must be JSON") from err
        if not isinstance(data, dict):
            raise HTTPException(400, "Body must be a JSON object")
        return data

    def spool_call(fn, *args):
        try:
            return fn(*args)
        except SpoolError as err:
            raise HTTPException(err.status, str(err)) from err

    @app.get("/api/spools")
    async def list_spools():
        return backend.spools.view()

    @app.get("/api/spools/export")
    async def export_spools():
        return Response(json.dumps(backend.spools.export(), indent=1), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="spools.json"'})

    @app.get("/api/spools/backups")
    async def spool_backups():
        return {"backups": backend.spools.backups()}

    @app.post("/api/spools/restore")
    async def restore_spools(request: Request):
        need_control(request, "restore-spools")
        data = await capped_json(request, 1024)
        if data.get("confirm") is not True:
            raise HTTPException(400, "Restoring requires confirm=true")
        return {"restored": spool_call(backend.spools.restore, data.get("id"))}

    @app.post("/api/spools/import")
    async def import_spools(request: Request):
        need_control(request, "import-spools")
        data = await capped_json(request)
        replace = bool(data.get("replace"))
        if replace and data.get("confirm") is not True:
            raise HTTPException(400, "Replacing all spools requires confirm=true")
        return {"imported": spool_call(backend.spools.import_, data, replace)}

    @app.post("/api/spools")
    async def create_spool(request: Request):
        need_control(request, "add-spool")
        return spool_call(backend.spools.create, await capped_json(request, 16 * 1024))

    @app.put("/api/spools/{sid}")
    async def edit_spool(sid: str, request: Request):
        need_control(request, f"edit-spool {sid[:8]}")
        return spool_call(backend.spools.update, sid, await capped_json(request, 16 * 1024))

    @app.delete("/api/spools/{sid}")
    async def delete_spool(sid: str, request: Request):
        need_control(request, f"delete-spool {sid[:8]}")
        spool_call(backend.spools.delete, sid)
        return {"ok": True}

    @app.post("/api/spools/{sid}/load")
    async def load_spool(sid: str, request: Request):
        need_control(request, f"load-spool {sid[:8]}")
        body = await capped_json(request, 1024)
        if "slot" not in body:
            raise HTTPException(422, "slot is required (1-4, or null to unload)")
        return spool_call(backend.spools.load_into, sid, body["slot"])

    @app.put("/api/uploads")
    async def stage_upload(request: Request, name: str = Query(max_length=300)):
        need_control(request, f"upload {name[:80]!r}")
        st = backend.status()
        if st.get("caps", {}).get("creator5"):
            raise HTTPException(409, "Uploading is not supported on Creator 5 series printers")
        try:
            declared = int(request.headers["content-length"]) if request.headers.get("content-length", "").isdigit() else None
            item = await store.receive(name, request.stream(), declared)
        except UploadError as err:
            raise HTTPException(err.status, str(err)) from err
        return {"id": item.id, "size": item.size, **item.info}

    @app.get("/api/slicer-files")
    async def slicer_files():
        return {"enabled": slicer.enabled, "available": slicer.available(), "files": slicer.list()}

    @app.post("/api/slicer-files/stage")
    async def stage_slicer_file(body: StageSlicerBody, request: Request):
        """Hand a file from the slicer folder to the normal upload staging (same checks as a browser upload)."""
        need_control(request, f"stage-slicer-file {body.name[:80]!r}")
        st = backend.status()
        if st.get("caps", {}).get("creator5"):
            raise HTTPException(409, "Uploading is not supported on Creator 5 series printers")
        try:
            item = await store.receive(body.name, slicer.chunks(body.name), slicer.size_of(body.name))
        except UploadError as err:
            raise HTTPException(err.status, str(err)) from err
        return {"id": item.id, "size": item.size, **item.info}

    @app.get("/api/uploads/{uid}/preview")
    async def upload_preview(uid: str):
        item = store.get(uid)
        if item is None or not item.thumb or sniff_image_type(item.thumb) != "image/png":
            raise HTTPException(404, "No preview")
        return Response(item.thumb, media_type="image/png")

    @app.get("/api/uploads/{uid}/drawing")
    async def upload_drawing(uid: str):
        """Has the 3D drawing of this upload been built yet? ("building", "ready" or "failed")"""
        item = store.get(uid)
        if item is None:
            raise HTTPException(404, "Upload expired or unknown")
        task = item.preview_task
        if task is not None and not task.done():
            return {"state": "building"}
        ok = task is not None and not task.cancelled() and task.exception() is None and bool(task.result())
        return {"state": "ready" if ok else "failed"}

    async def keep_model_preview(item, mapping: dict[int, int]) -> None:
        """Save the drawing of the toolpath so the job card can show what has been printed so far."""
        if item.preview_task is None:
            return
        try:
            data = await asyncio.shield(item.preview_task)       # a big file can take a while: wait as long as it needs
        except asyncio.CancelledError:
            return
        except Exception as err:  # failed: simply no drawing
            log.info("No 3D drawing saved for %r: %s", item.name, err.__class__.__name__)
            return
        if not data:
            log.info("No 3D drawing saved for %r: the file's toolpath could not be drawn", item.name)
            return
        slots = {s["id"]: s for s in (backend.status().get("station") or {}).get("slots", [])}
        for tool, slot in mapping.items():                          # draw in the colour of the filament actually loaded
            color = (slots.get(slot) or {}).get("color") or ""
            if str(tool) in data["tools"] and re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
                data["tools"][str(tool)] = color.upper()
        backend.save_preview(item.name, pack(data))
        log.info("Saved the 3D drawing for %r (%s layers)", item.name, data.get("layer_count"))

    @app.get("/api/model")
    async def model(file: str = Query(max_length=300)):
        blob = backend.load_preview(file)
        if not blob:
            raise HTTPException(404, "No drawing for this file")
        return Response(blob, media_type="application/json", headers={"Content-Encoding": "gzip"})

    @app.post("/api/uploads/{uid}/send")
    async def send_upload(uid: str, body: SendBody, request: Request):
        need_control(request, f"send-upload start={body.start}")
        if not body.confirm:
            raise HTTPException(400, "Sending requires confirm=true")
        item = store.get(uid)
        if item is None:
            raise HTTPException(404, "Upload expired or unknown")
        if backend.status().get("state") not in IDLE_STATES:
            raise HTTPException(409, "Printer is busy")
        if any(not 0 <= t <= 3 or not 1 <= sl <= 4 for t, sl in body.mapping.items()):
            raise HTTPException(422, "Invalid tool/slot mapping")
        if body.start:
            tools = item.info.get("tools") or [{"tool_id": 0, "used_g": None}]
            backend.spools.set_plan(item.name, [{"slot": body.mapping.get(t["tool_id"]), "grams": t.get("used_g"), "tool": t["tool_id"]} for t in tools])
        try:
            result = await run(backend.upload(str(item.path), body.start, body.leveling, item.info.get("tools", []), body.mapping))
        except HTTPException:
            backend.spools.plan = None
            raise
        await finish_drawing(item, body.mapping)
        store.release(uid)
        return result

    async def finish_drawing(item, mapping: dict[int, int]) -> None:
        task = asyncio.ensure_future(keep_model_preview(item, mapping))
        drawing_tasks.add(task)
        task.add_done_callback(drawing_tasks.discard)
        await asyncio.wait({task}, timeout=DRAWING_WAIT_S)    # normally instant; a huge file finishes in the background

    @app.post("/api/uploads/{uid}/attach-drawing")
    async def attach_drawing(uid: str, body: DrawingBody, request: Request):
        """Save the 3D drawing of an uploaded file for the print that is already running (nothing is sent to the printer)."""
        need_control(request, "attach-drawing")
        item = store.get(uid)
        if item is None:
            raise HTTPException(404, "Upload expired or unknown")
        st = backend.status()
        if st.get("state") in IDLE_STATES or not st.get("file") or st.get("file") != item.name:
            raise HTTPException(409, "This is not the file being printed")
        if any(not 0 <= t <= 3 or not 1 <= sl <= 4 for t, sl in body.mapping.items()):
            raise HTTPException(422, "Invalid tool/slot mapping")
        await finish_drawing(item, body.mapping)
        store.release(uid)
        return {"ok": True, "ready": backend.has_preview(item.name)}

    @app.delete("/api/uploads/{uid}")
    async def drop_upload(uid: str, request: Request):
        need_control(request, "discard-upload")
        store.discard(uid)
        return {"ok": True}

    async def begin_print(file: str, leveling: bool, mapping: dict[int, int]) -> dict[str, Any]:
        """Start a file on the printer: the checks and bookkeeping that every way of starting a print shares."""
        if backend.status().get("state") not in IDLE_STATES:
            raise HTTPException(409, "Printer is busy")
        if file not in {f["name"] for f in await backend.files()}:
            raise HTTPException(404, "Unknown file")
        if any(not 0 <= t <= 3 or not 1 <= s <= 4 for t, s in mapping.items()):
            raise HTTPException(422, "Invalid tool/slot mapping")
        entry = next((f for f in await backend.files() if f["name"] == file), None)
        # Record how colours map to slots (and their grams) *before* the print starts, so the spools can be charged at the end.
        backend.spools.set_plan(file, [{"slot": mapping.get(t["tool_id"]), "grams": t.get("weight_g"), "tool": t["tool_id"]}
                                       for t in (entry or {}).get("tools", [])])
        try:
            return await run(backend.start_print(file, leveling, mapping))
        except HTTPException:
            backend.spools.plan = None
            raise

    @app.post("/api/print")
    async def start_print(body: PrintBody, request: Request):
        need_control(request, f"start-print {body.file!r}")
        if not body.confirm:
            raise HTTPException(400, "Starting a print requires confirm=true")
        return await begin_print(body.file, body.leveling, body.mapping)

    # ---- the print queue: files waiting their turn. Nothing starts by itself; "start next" is a person pressing a button.
    def queue_call(fn, *args):
        try:
            return fn(*args)
        except QueueError as err:
            raise HTTPException(err.status, str(err)) from err

    @app.get("/api/queue")
    async def get_queue():
        return backend.queue.view()

    @app.post("/api/queue")
    async def add_to_queue(body: PrintBody, request: Request):
        need_control(request, f"queue-add {body.file!r}")
        if body.file not in {f["name"] for f in await backend.files()}:
            raise HTTPException(404, "Unknown file")
        return queue_call(backend.queue.add, body.file, body.leveling, {str(t): s for t, s in body.mapping.items()})

    @app.post("/api/queue/start")
    async def start_next(request: Request):
        need_control(request, "queue-start")
        data = await capped_json(request, 1024)
        if data.get("confirm") is not True:
            raise HTTPException(400, "Starting a print requires confirm=true")
        item = backend.queue.first()
        if item is None:
            raise HTTPException(404, "The queue is empty")
        result = await begin_print(item["file"], item["leveling"], {int(t): s for t, s in item["mapping"].items()})
        queue_call(backend.queue.remove, item["id"])                  # only once the printer has accepted it; a refusal leaves it queued
        return {**result, "started": item["file"]}

    @app.post("/api/queue/{qid}/move")
    async def move_in_queue(qid: str, request: Request):
        need_control(request, f"queue-move {qid[:8]}")
        data = await capped_json(request, 1024)
        queue_call(backend.queue.move, qid, data.get("direction"))
        return backend.queue.view()

    @app.delete("/api/queue/{qid}")
    async def remove_from_queue(qid: str, request: Request):
        need_control(request, f"queue-remove {qid[:8]}")
        queue_call(backend.queue.remove, qid)
        return backend.queue.view()

    # The page itself carries the theme from the start (data-theme on <html>), so it never flashes the wrong colours.
    theme = settings.theme if settings.theme in THEMES else "dark"            # only ever one of the three words, never free text
    index_html = (STATIC / "index.html").read_text(encoding="utf-8").replace('<html lang="en">', f'<html lang="en" data-theme="{theme}">', 1)

    @app.get("/", include_in_schema=False)
    @app.get("/index.html", include_in_schema=False)
    async def index_page():
        return Response(index_html, media_type="text/html; charset=utf-8")

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app
