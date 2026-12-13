"""Access logging as pure ASGI middleware.

Pure ASGI (not ``BaseHTTPMiddleware``) because the latter wraps the response
body and can interfere with streaming. This middleware only observes the
response start, so SSE chunks pass through untouched.

Logged fields: method, path, status, duration, request id. Never headers or
bodies, so neither virtual keys nor provider keys can end up in logs.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("prism.access")


class AccessLogMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = time.monotonic()
        status = {"code": 500, "request_id": "-"}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                for name, value in message.get("headers", []):
                    if name == b"x-request-id":
                        status["request_id"] = value.decode()
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # For streams this fires when the stream ends, so duration = full stream time.
            log.info("%s %s %s %dms request_id=%s", scope["method"], scope["path"], status["code"],
                     int((time.monotonic() - started) * 1000), status["request_id"])
