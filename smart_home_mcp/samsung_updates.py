"""The fixed Samsung updater service, reachable only on its existing loopback tunnel."""
from __future__ import annotations

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

import httpx

API_PATH = "/api/v1/system/samsung-update"
REVISION = re.compile(r"[0-9a-f]{40}")
REQUEST_ID = re.compile(r"samsung-[0-9a-f]{40}")
RECEIPT_STATES = {"accepted", "running", "installed", "rollback", "rejected", "unknown"}
REASONS = {"no_receipt", "main_changed", "ci_missing", "ci_not_green", "ci_jobs_not_green",
           "ci_changed_during_check", "deployment_not_completed", "operator_recovery_required",
           "host_temporarily_busy_or_stopped", "revision_already_attempted", "update_disabled"}


class SamsungUpdater:
    def __init__(self, base: str, token: str, *, transport=None):
        self.base = base
        self.http = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, follow_redirects=False, trust_env=False,
            transport=transport, timeout=httpx.Timeout(6, connect=3),
        )

    @classmethod
    def from_runtime(cls, runtime):
        filename = runtime.environment.get("SMART_HOME_SAMSUNG_UPDATE_TOKEN_FILE", "")
        if not filename:
            return None
        path = Path(filename)
        if not path.is_absolute():
            raise ValueError("Samsung update token file must be absolute")
        with path.open(encoding="ascii") as stream:
            token = stream.read(513).strip()
        if not 32 <= len(token) <= 512 or any(char.isspace() for char in token):
            raise ValueError("Samsung update token file is invalid")
        if token in {runtime.ha_token, runtime.read_token, runtime.control_token}:
            raise ValueError("Samsung updater requires a distinct service credential")
        service = runtime.config.services.get("samsung-panel")
        if service is None or service.url_env != "SMART_HOME_PANEL_HEALTH_URL":
            raise ValueError("The fixed Samsung panel probe must be configured")
        origin = urlsplit(runtime.environment.get(service.url_env, ""))
        if (
            origin.scheme != "http" or origin.hostname != "127.0.0.1" or not origin.port
            or origin.username is not None or origin.password is not None
            or origin.path != "/health/ready" or origin.query or origin.fragment
        ):
            raise ValueError("Samsung updater requires the existing Linux loopback tunnel")
        return cls(f"http://127.0.0.1:{origin.port}", token)

    async def close(self):
        await self.http.aclose()

    async def _read_json(self, method, path, *, body=None):
        try:
            async with self.http.stream(method, self.base + API_PATH + path, json=body) as response:
                if response.status_code == 409:
                    return {"status": "rejected", "reason": "release_not_current_or_green"}
                if response.status_code not in (200, 202):
                    return None
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 16384:
                        return None
                parsed = json.loads(data)
                return parsed if isinstance(parsed, dict) else None
        except (httpx.HTTPError, ValueError):
            return None

    async def release(self):
        result = await self._read_json("GET", "/release")
        if result is None:
            return {"status": "unknown", "reason": "samsung_unavailable"}
        if result.get("status") != "green":
            return {"status": "unavailable"}
        revision = result.get("revision")
        if not isinstance(revision, str) or not REVISION.fullmatch(revision) or result.get("requestId") != "samsung-" + revision:
            return {"status": "unknown", "reason": "invalid_release_receipt"}
        payload = {"status": "green", "revision": revision, "requestId": "samsung-" + revision}
        installed = result.get("installedRevision")
        if isinstance(installed, str) and REVISION.fullmatch(installed):
            payload["installedRevision"] = installed
        return payload

    @staticmethod
    def _receipt(result, request_id):
        revision = request_id.removeprefix("samsung-")
        base = {"requestId": request_id, "revision": revision}
        if result and result.get("status") == "rejected" and result.get("reason") == "release_not_current_or_green":
            return {**base, "status": "rejected", "reason": "release_not_current_or_green"}
        if (
            result is None or result.get("requestId") != request_id or result.get("revision") != revision
            or not isinstance(result.get("status"), str) or result["status"] not in RECEIPT_STATES
        ):
            return {**base, "status": "unknown", "reason": "samsung_receipt_unavailable"}
        receipt = {**base, "status": result["status"]}
        reason = result.get("reason")
        if isinstance(reason, str) and reason in REASONS:
            receipt["reason"] = reason
        return receipt

    async def request(self, revision, request_id):
        if not REVISION.fullmatch(revision) or request_id != "samsung-" + revision:
            return {"status": "rejected", "reason": "invalid_release_or_request_id"}
        body = {"revision": revision, "requestId": request_id}
        result = await self._read_json("POST", "/requests", body=body)
        if result is None:
            # The server may have committed the receipt before the connection was
            # lost. Read that ID only. No transport retry can repeat the POST.
            return await self.receipt(request_id)
        return self._receipt(result, request_id)

    async def receipt(self, request_id):
        if not REQUEST_ID.fullmatch(request_id):
            return {"status": "rejected", "reason": "invalid_request_id"}
        result = await self._read_json("GET", "/requests/" + request_id)
        return self._receipt(result, request_id)
