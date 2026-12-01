"""A cap on the size of request bodies, applied before the app sees them.

Only a file upload may be large; every other request that changes something carries a small JSON body. Behind Home Assistant's
ingress proxy a body usually arrives *without a declared length* (chunked), so the length cannot be demanded up front. Instead:

* a declared length over the limit is refused at once (413);
* an undeclared length is read, up to the limit, before the app runs: if it fits, the app gets exactly that body; if it
  does not, the request is refused (413) and the app never runs. Memory use is bounded by the limit either way.
"""
from __future__ import annotations

import json
from typing import Any

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


async def _refuse(send: Any, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


class BodyLimit:
    """ASGI middleware: refuse request bodies over `limit` bytes for /api/ requests that change something (except an upload)."""

    def __init__(self, app: Any, limit: int, exempt: tuple[tuple[str, str], ...] = (("PUT", "/api/uploads"),)) -> None:
        self.app, self.limit, self.exempt = app, limit, exempt

    def applies(self, scope: dict[str, Any]) -> bool:
        return (scope["type"] == "http" and scope["method"] in MUTATING and scope["path"].startswith("/api/")
                and (scope["method"], scope["path"]) not in self.exempt)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if not self.applies(scope):
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        declared = headers.get(b"content-length")
        if declared is not None:
            if not declared.isdigit() or int(declared) > self.limit:
                await _refuse(send, 413, "Request body too large")
                return
            await self.app(scope, receive, send)               # a declared length is enforced by the server itself: nothing more to do
            return
        chunks: list[bytes] = []
        total = 0
        while True:                                            # length not declared: read it, up to the limit, before the app runs
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            total += len(body)
            if total > self.limit:
                await _refuse(send, 413, "Request body too large")
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()                             # afterwards, whatever the server says next (a disconnect)

        await self.app(scope, replay, send)
