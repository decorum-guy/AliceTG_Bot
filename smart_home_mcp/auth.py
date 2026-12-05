from __future__ import annotations

import asyncio
import hmac
import time
from collections import deque
from contextvars import ContextVar

from starlette.responses import JSONResponse

principal: ContextVar[str] = ContextVar("smart_home_principal", default="none")


class BearerBoundary:
    """Protect discovery and every MCP method, not just tool implementations."""

    def __init__(self, app, *, read_token: str, control_token: str = "", per_minute: int = 120,
                 cloud=None, cloud_path: str = "", oauth_paths=()):
        self.app = app
        self.read_token = read_token.encode()
        self.control_token = control_token.encode()
        if len(self.read_token) < 32:
            raise ValueError("Gateway authentication must be configured")
        self.per_minute = per_minute
        self.requests = {"read": deque(), "control": deque(), "cloud": deque(), "samsung_update": deque()}
        self.cloud = cloud
        self.cloud_path = cloud_path
        self.oauth_paths = frozenset(oauth_paths)
        self.slots = asyncio.Semaphore(8)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/health/live" and scope["method"] == "GET":
            await self.app(scope, receive, send)
            return
        if scope["path"] in self.oauth_paths:
            await self.app(scope, receive, send)
            return
        cloud_request = self.cloud is not None and scope["path"] == self.cloud_path
        headers = [value for key, value in scope["headers"] if key.lower() == b"authorization"]
        candidate = b""
        if len(headers) == 1:
            scheme, _, value = headers[0].partition(b" ")
            if scheme.lower() == b"bearer" and 0 < len(value) <= 4096:
                candidate = value
        identity = "none"
        if cloud_request:
            if candidate:
                identity = await self.cloud.identity(candidate)
        elif candidate and hmac.compare_digest(candidate, self.read_token):
            identity = "read"
        elif candidate and self.control_token and hmac.compare_digest(candidate, self.control_token):
            identity = "control"
        if identity == "none":
            await JSONResponse({"error": "unauthorized"}, status_code=401, headers={
                "WWW-Authenticate": self.cloud.challenge if cloud_request else 'Bearer realm="smart-home"',
                "Cache-Control": "no-store",
            })(scope, receive, send)
            return
        now = time.monotonic()
        recent = self.requests[identity]
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= self.per_minute:
            await JSONResponse({"error": "rate_limited"}, status_code=429,
                               headers={"Retry-After": "60", "Cache-Control": "no-store"})(scope, receive, send)
            return
        recent.append(now)
        try:
            await asyncio.wait_for(self.slots.acquire(), timeout=0.1)
        except TimeoutError:
            await JSONResponse({"error": "busy"}, status_code=503,
                               headers={"Retry-After": "2"})(scope, receive, send)
            return
        reset = principal.set(identity)
        if cloud_request:
            scope = dict(scope, path="/mcp", raw_path=b"/mcp")
        try:
            async def no_store(message):
                if message["type"] == "http.response.start":
                    message["headers"] = list(message.get("headers", [])) + [(b"cache-control", b"no-store")]
                await send(message)
            await self.app(scope, receive, no_store)
        finally:
            principal.reset(reset)
            self.slots.release()
