from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone
from typing import Any, Mapping

import aiohttp

from .config import ServiceConfig, checked_url


def reject_nonfinite(value):
    raise ValueError("Non-finite health value")


async def probe_service(service_id: str, config: ServiceConfig, env: Mapping[str, str]) -> dict:
    result: dict[str, Any] = {
        "id": service_id, "label": config.label,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "source": "http_health_endpoint",
    }
    url = env.get(config.url_env, "")
    if not url:
        return {**result, "status": "not_configured"}
    try:
        checked_url(url)
    except ValueError:
        return {**result, "status": "configuration_error"}
    headers = {}
    if config.token_env:
        token = env.get(config.token_env, "")
        if not token or "\r" in token or "\n" in token:
            return {**result, "status": "configuration_error"}
        headers[config.auth_header] = f"Bearer {token}" if config.auth_scheme == "bearer" else token
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False) as session:
            async with session.get(url, headers=headers, allow_redirects=False) as response:
                result["http_status"] = response.status
                if response.status in {401, 403}:
                    return {**result, "status": "upstream_auth_failed"}
                if 300 <= response.status < 400:
                    return {**result, "status": "redirect_rejected"}
                chunks = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    chunks.extend(chunk)
                    if len(chunks) > 65536:
                        return {**result, "status": "response_too_large"}
                try:
                    payload = json.loads(chunks, parse_constant=reject_nonfinite)
                except (ValueError, UnicodeError, RecursionError):
                    return {**result, "status": "invalid_response"}
                if not isinstance(payload, dict):
                    return {**result, "status": "invalid_response"}
                details = {}
                for field_name in config.fields:
                    value: Any = payload
                    for part in field_name.split("."):
                        value = value.get(part) if isinstance(value, dict) else None
                    if isinstance(value, float) and not math.isfinite(value):
                        return {**result, "status": "invalid_response"}
                    if value is None or isinstance(value, (bool, int, float)):
                        details[field_name] = value
                    elif isinstance(value, str):
                        details[field_name] = value[:160]
                return {**result, "status": "ready" if 200 <= response.status < 300 else "not_ready",
                        "details": details}
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return {**result, "status": "unreachable"}


async def probe_services(configs: dict[str, ServiceConfig], env: Mapping[str, str]) -> list[dict]:
    # Bound fan-out even when all configured endpoints are offline.
    semaphore = asyncio.Semaphore(4)

    async def one(name, config):
        async with semaphore:
            return await probe_service(name, config, env)

    return await asyncio.gather(*(one(name, config) for name, config in configs.items()))
