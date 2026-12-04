"""Bounded Home Assistant reads and single-dispatch service calls.

This client is deliberately independent of the Telegram bot's HA client. Its
credentials, lifetime and timeouts therefore cannot change the existing bot.
Entity authorization belongs to the gateway policy, before calling this class.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import re
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp


_ENTITY = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+\Z")
_SERVICE_PART = re.compile(r"[a-z0-9_]+\Z")
_PERIODS = frozenset({"5minute", "hour", "day", "week", "month"})
_STATISTIC_TYPES = ("mean", "min", "max", "state", "sum", "change")


class HAError(RuntimeError):
    """A sanitized upstream failure; never includes a URL, token or body."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class HADispatchUncertain(HAError):
    """A service call may have executed. Do not retry it automatically."""


def _entity_id(value: str) -> str:
    if not isinstance(value, str) or len(value) > 255 or not _ENTITY.fullmatch(value):
        raise ValueError("Invalid Home Assistant entity ID")
    return value


def _entity_ids(values: list[str]) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= 8:
        raise ValueError("Choose between one and eight entities")
    result = [_entity_id(value) for value in values]
    if len(set(result)) != len(result):
        raise ValueError("Entity IDs must be unique")
    return result


def _window(start: datetime, end: datetime, *, max_days: int) -> tuple[datetime, datetime]:
    if any(not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
           for value in (start, end)):
        raise ValueError("Start and end must include a timezone")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if not timedelta(0) < end - start <= timedelta(days=max_days):
        raise ValueError(f"Time window must be positive and no longer than {max_days} days")
    return start, end


def _reject_constant(_: str) -> None:
    raise ValueError("Non-finite JSON value")


def _json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON value")
    return number


def _loads(payload: str | bytes) -> Any:
    return json.loads(payload, parse_constant=_reject_constant, parse_float=_json_float)


def _valid_state(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    entity_id = value.get("entity_id")
    if not isinstance(entity_id, str) or len(entity_id) > 255 or not _ENTITY.fullmatch(entity_id):
        return False
    if not isinstance(value.get("state"), str):
        return False
    if "attributes" in value and not isinstance(value["attributes"], dict):
        return False
    return all(key not in value or isinstance(value[key], str)
               for key in ("last_changed", "last_updated", "last_reported"))


def _finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class HAClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout_seconds: float = 15,
        max_response_bytes: int = 8_000_000,
    ) -> None:
        parts = urlsplit(base_url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username
                or parts.password or parts.query or parts.fragment):
            raise ValueError("Home Assistant URL must be an HTTP(S) URL without credentials or query")
        try:
            parts.port
        except ValueError:
            raise ValueError("Invalid Home Assistant URL port") from None
        if not isinstance(token, str) or not token.strip() or any(char in token for char in "\r\n"):
            raise ValueError("Home Assistant token is required")
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 60:
            raise ValueError("Home Assistant timeout must be between zero and sixty seconds")
        if not isinstance(max_response_bytes, int) or not 1024 <= max_response_bytes <= 32_000_000:
            raise ValueError("Invalid Home Assistant response size limit")
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._max_response_bytes = max_response_bytes
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise HAError("Home Assistant client is closed")
        if self._session is None:
            trace = aiohttp.TraceConfig()

            async def reject_redirect(*_: Any) -> None:
                # ws_connect does not expose allow_redirects. A public trace
                # hook blocks redirects before any WebSocket token is sent.
                raise HAError("Home Assistant redirects are not permitted")

            trace.on_request_redirect.append(reject_redirect)
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout_seconds),
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                trace_configs=[trace],
            )
        return self._session

    async def close(self) -> None:
        self._closed = True
        if self._session is not None:
            await self._session.close()

    async def _read_json(self, response: aiohttp.ClientResponse) -> Any:
        if response.content_length is not None and response.content_length > self._max_response_bytes:
            raise HAError("Home Assistant response exceeds the size limit; narrow the request")
        chunks = bytearray()
        async for chunk in response.content.iter_chunked(65_536):
            chunks.extend(chunk)
            if len(chunks) > self._max_response_bytes:
                raise HAError("Home Assistant response exceeds the size limit; narrow the request")
        try:
            return _loads(bytes(chunks))
        except (ValueError, UnicodeError, RecursionError):
            raise HAError("Home Assistant returned invalid JSON") from None

    async def _get(self, path: str, *, params: dict[str, str] | None = None,
                   missing_ok: bool = False) -> Any:
        session = self._get_session()
        try:
            async with session.get(
                f"{self._base_url}{path}", params=params,
                headers={"Authorization": f"Bearer {self._token}"},
                allow_redirects=False,
            ) as response:
                if missing_ok and response.status == 404:
                    return None
                if not 200 <= response.status < 300:
                    raise HAError("Home Assistant read failed", status=response.status)
                return await self._read_json(response)
        except HAError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError):
            raise HAError("Home Assistant read is unavailable") from None

    async def states(self) -> list[dict[str, Any]]:
        result = await self._get("/api/states")
        if not isinstance(result, list) or not all(_valid_state(item) for item in result):
            raise HAError("Home Assistant returned an invalid state list")
        return result

    async def state(self, entity_id: str) -> dict[str, Any] | None:
        entity_id = _entity_id(entity_id)
        result = await self._get(f"/api/states/{entity_id}", missing_ok=True)
        if result is not None and (not _valid_state(result) or result["entity_id"] != entity_id):
            raise HAError("Home Assistant returned an invalid state")
        return result

    async def history(self, entity_ids: list[str], start: datetime,
                      end: datetime) -> list[list[dict[str, Any]]]:
        entity_ids = _entity_ids(entity_ids)
        start, end = _window(start, end, max_days=7)
        result = await self._get(
            f"/api/history/period/{quote(start.isoformat(), safe='')}",
            params={
                "filter_entity_id": ",".join(entity_ids),
                "end_time": end.isoformat(),
                "significant_changes_only": "0",
                "no_attributes": "1",
            },
        )
        if not isinstance(result, list) or len(result) > len(entity_ids):
            raise HAError("Home Assistant returned an invalid history response")
        seen: set[str] = set()
        for series in result:
            if not isinstance(series, list) or not all(_valid_state(item) for item in series):
                raise HAError("Home Assistant returned an invalid history series")
            if not series:
                continue
            entity_id = series[0]["entity_id"]
            if (entity_id not in entity_ids or entity_id in seen
                    or any(item["entity_id"] != entity_id for item in series)):
                raise HAError("Home Assistant returned history for an unexpected entity")
            seen.add(entity_id)
        # Return the complete bounded response. No hidden slicing, downsampling
        # or conversion of absent/unknown measurements to zero is performed.
        return result

    async def _ws_message(self, socket: aiohttp.ClientWebSocketResponse) -> dict[str, Any]:
        message = await socket.receive()
        if message.type != aiohttp.WSMsgType.TEXT:
            raise HAError("Home Assistant statistics connection closed or returned an invalid message")
        try:
            result = _loads(message.data)
        except (ValueError, UnicodeError, RecursionError):
            raise HAError("Home Assistant returned invalid statistics JSON") from None
        if not isinstance(result, dict):
            raise HAError("Home Assistant returned an invalid statistics message")
        return result

    async def statistics(self, entity_ids: list[str], start: datetime,
                         end: datetime, period: str) -> dict[str, list[dict[str, Any]]]:
        entity_ids = _entity_ids(entity_ids)
        start, end = _window(start, end, max_days=366)
        if period not in _PERIODS:
            raise ValueError("Unsupported statistics period")
        session = self._get_session()
        try:
            # One deadline covers connect, authentication and the complete
            # command; a peer cannot extend it by sending partial messages.
            async with asyncio.timeout(self._timeout_seconds):
                async with session.ws_connect(
                    f"{self._base_url}/api/websocket",
                    max_msg_size=self._max_response_bytes,
                    timeout=aiohttp.ClientWSTimeout(ws_close=min(2, self._timeout_seconds)),
                ) as socket:
                    if (await self._ws_message(socket)).get("type") != "auth_required":
                        raise HAError("Home Assistant statistics authentication failed")
                    await socket.send_json({"type": "auth", "access_token": self._token})
                    if (await self._ws_message(socket)).get("type") != "auth_ok":
                        raise HAError("Home Assistant statistics authentication failed")
                    await socket.send_json({
                        "id": 1,
                        "type": "recorder/statistics_during_period",
                        "statistic_ids": entity_ids,
                        "start_time": start.isoformat(),
                        "end_time": end.isoformat(),
                        "period": period,
                        "types": list(_STATISTIC_TYPES),
                    })
                    message = await self._ws_message(socket)
                    if (type(message.get("id")) is not int or message["id"] != 1 or message.get("type") != "result"
                            or message.get("success") is not True):
                        raise HAError("Home Assistant statistics request failed")
                    result = message.get("result")
        except HAError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError):
            raise HAError("Home Assistant statistics are unavailable") from None
        if not isinstance(result, dict) or any(key not in entity_ids for key in result):
            raise HAError("Home Assistant returned an invalid statistics response")
        for rows in result.values():
            if not isinstance(rows, list):
                raise HAError("Home Assistant returned invalid statistics rows")
            for row in rows:
                if not isinstance(row, dict) or not _finite_number(row.get("start")):
                    raise HAError("Home Assistant returned an invalid statistics row")
                for key in ("end", *_STATISTIC_TYPES):
                    if key in row and row[key] is not None and not _finite_number(row[key]):
                        raise HAError("Home Assistant returned an invalid statistics value")
        return result

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        if any(not isinstance(part, str) or not _SERVICE_PART.fullmatch(part)
               for part in (domain, service)) or not isinstance(data, dict):
            raise ValueError("Invalid Home Assistant service request")
        try:
            # Validate before dispatch: a serialization failure cannot produce
            # an accidental second call from a retrying caller.
            payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Invalid Home Assistant service data") from None
        if len(payload) > 16_384:
            raise ValueError("Home Assistant service data exceeds the size limit")
        session = self._get_session()
        try:
            async with session.post(
                f"{self._base_url}/api/services/{domain}/{service}", data=payload,
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                allow_redirects=False,
            ) as response:
                if response.status >= 500 or response.status == 408:
                    raise HADispatchUncertain("Home Assistant action outcome is uncertain", status=response.status)
                if not 200 <= response.status < 300:
                    raise HAError("Home Assistant action was rejected", status=response.status)
                # HTTP acceptance is not state confirmation. The gateway must
                # perform its own fresh read-back when an action needs one.
        except HAError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError, RuntimeError):
            raise HADispatchUncertain("Home Assistant action outcome is uncertain") from None
