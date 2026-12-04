from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from smart_home_mcp.ha import HAClient, HADispatchUncertain, HAError


START = datetime(2026, 12, 4, 8, 30, tzinfo=timezone.utc)
END = START + timedelta(minutes=20)
POWER = "sensor.coffee_power"
TOKEN = "test-token-never-used-outside-local-test-server"


def state(entity_id: str = POWER, value: str = "1400") -> dict:
    return {"entity_id": entity_id, "state": value, "attributes": {"unit_of_measurement": "W"},
            "last_changed": START.isoformat(), "last_updated": START.isoformat()}


class HAClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.calls: list[dict] = []
        self.response = [state()]
        self.status = 200
        self.raw_body: str | None = None
        self.delay = 0.0
        self.ws_mode = "normal"
        self.ws_result = {POWER: [{"start": START.timestamp() * 1000, "mean": 1200, "sum": None}]}
        self.ws_auth: dict | None = None
        self.ws_command: dict | None = None
        app = web.Application()
        app.router.add_get("/api/websocket", self.websocket)
        app.router.add_route("*", "/{tail:.*}", self.http)
        self.server = TestServer(app)
        await self.server.start_server()
        self.client = HAClient(str(self.server.make_url("/")).rstrip("/"), TOKEN, timeout_seconds=1)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()

    async def http(self, request: web.Request) -> web.Response:
        self.calls.append({"path": request.path, "method": request.method,
                           "query": dict(request.query), "authorization": request.headers.get("Authorization"),
                           "body": await request.text()})
        if self.delay:
            await asyncio.sleep(self.delay)
        if 300 <= self.status < 400:
            return web.Response(status=self.status, headers={"Location": "/unexpected-target"})
        if self.raw_body is not None:
            return web.Response(text=self.raw_body, status=self.status)
        return web.json_response(self.response, status=self.status)

    async def websocket(self, request: web.Request) -> web.StreamResponse:
        self.calls.append({"path": request.path, "method": "WS", "authorization": request.headers.get("Authorization")})
        if self.ws_mode == "redirect":
            return web.Response(status=302, headers={"Location": "/unexpected-target"})
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        if self.ws_mode == "no_greeting":
            await asyncio.sleep(0.08)
            await socket.close()
            return socket
        await socket.send_json({"type": "auth_required"})
        self.ws_auth = await socket.receive_json()
        if self.ws_mode == "bad_auth":
            await socket.send_json({"type": "auth_invalid", "message": "private upstream details"})
            await socket.close()
            return socket
        await socket.send_json({"type": "auth_ok"})
        self.ws_command = await socket.receive_json()
        if self.ws_mode == "huge":
            await socket.send_str("x" * 5000)
        elif self.ws_mode == "malformed":
            await socket.send_str("{not json")
        else:
            await socket.send_json({
                "id": 2 if self.ws_mode == "wrong_id" else 1,
                "type": "result", "success": self.ws_mode != "error",
                "result": self.ws_result,
                "error": {"message": "private upstream details"},
            })
        await socket.close()
        return socket

    async def test_states_and_state_read_missing_entity(self) -> None:
        self.assertEqual(await self.client.states(), [state()])
        self.assertEqual(self.calls[-1]["authorization"], f"Bearer {TOKEN}")
        self.response = state()
        self.assertEqual(await self.client.state(POWER), state())
        self.status = 404
        self.assertIsNone(await self.client.state("sensor.missing"))

    async def test_rejects_mismatched_entity_and_invalid_collection(self) -> None:
        self.response = state("sensor.unrequested")
        with self.assertRaises(HAError):
            await self.client.state(POWER)
        self.response = ["not a state"]
        with self.assertRaises(HAError):
            await self.client.states()

    async def test_nonfinite_json_exponent_is_rejected(self) -> None:
        self.raw_body = '[{"entity_id":"sensor.coffee_power","state":"1","attributes":{"bad":1e9999}}]'
        with self.assertRaises(HAError):
            await self.client.states()

    async def test_history_requests_full_filtered_changes_and_retains_initial_state(self) -> None:
        initial = state()
        initial["last_changed"] = (START - timedelta(minutes=10)).isoformat()
        self.response = [[initial, state(value="unavailable"), state(value="0")]]
        result = await self.client.history([POWER], START, END)
        self.assertEqual(result, self.response)
        query = self.calls[-1]["query"]
        self.assertEqual(query["filter_entity_id"], POWER)
        self.assertEqual(query["significant_changes_only"], "0")
        self.assertEqual(query["no_attributes"], "1")
        self.assertEqual(query["end_time"], END.isoformat())
        self.assertNotIn("minimal_response", query)
        self.assertNotIn("skip_initial_state", query)

    async def test_history_rejects_unexpected_or_mixed_entities(self) -> None:
        for result in ([[state("sensor.other")]], [[state(), state("sensor.other")]], ["wrong"]):
            with self.subTest(result=result):
                self.response = result
                with self.assertRaises(HAError):
                    await self.client.history([POWER], START, END)

    async def test_invalid_queries_never_reach_upstream(self) -> None:
        invalid = [([], START, END), ([POWER] * 2, START, END),
                   (["sensor.x/../secret"], START, END), ([POWER], START.replace(tzinfo=None), END),
                   ([POWER], END, START), ([POWER], START, START + timedelta(days=8)),
                   ([f"sensor.x_{i}" for i in range(9)], START, END)]
        for entities, start_at, end_at in invalid:
            with self.subTest(entities=entities, start=start_at, end=end_at):
                with self.assertRaises(ValueError):
                    await self.client.history(entities, start_at, end_at)
        self.assertEqual(self.calls, [])

    async def test_statistics_uses_websocket_auth_and_exact_recorder_payload(self) -> None:
        self.assertEqual(await self.client.statistics([POWER], START, END, "hour"), self.ws_result)
        self.assertIsNone(self.calls[0]["authorization"])
        self.assertEqual(self.ws_auth, {"type": "auth", "access_token": TOKEN})
        self.assertEqual(self.ws_command["id"], 1)
        self.assertEqual(self.ws_command["type"], "recorder/statistics_during_period")
        self.assertEqual(self.ws_command["statistic_ids"], [POWER])
        self.assertEqual(self.ws_command["start_time"], START.isoformat())
        self.assertEqual(self.ws_command["end_time"], END.isoformat())
        self.assertEqual(self.ws_command["period"], "hour")
        self.assertEqual(set(self.ws_command["types"]), {"mean", "min", "max", "state", "sum", "change"})

    async def test_statistics_rejects_auth_protocol_and_upstream_errors_without_details(self) -> None:
        for mode in ("bad_auth", "wrong_id", "error", "malformed"):
            with self.subTest(mode=mode):
                self.ws_mode = mode
                with self.assertRaises(HAError) as failure:
                    await self.client.statistics([POWER], START, END, "hour")
                self.assertNotIn(TOKEN, str(failure.exception))
                self.assertNotIn("private upstream", str(failure.exception))

    async def test_statistics_rejects_unrequested_entity_nonfinite_and_bad_rows(self) -> None:
        for result in ({"sensor.other": []}, {POWER: [{}]}, {POWER: "bad"},
                       {POWER: [{"start": 1, "mean": "private string"}]},
                       {POWER: [{"start": 1, "mean": 10 ** 400}]},
                       {POWER: [{"start": 1, "mean": float("nan")}]}):
            with self.subTest(result=result):
                self.ws_result = result
                with self.assertRaises(HAError):
                    await self.client.statistics([POWER], START, END, "hour")

    async def test_statistics_bounds_and_period_are_checked_before_connection(self) -> None:
        with self.assertRaises(ValueError):
            await self.client.statistics([POWER], START, END, "minute")
        with self.assertRaises(ValueError):
            await self.client.statistics([POWER], START, START + timedelta(days=367), "day")
        self.assertEqual(self.calls, [])

    async def test_http_and_websocket_redirects_are_not_followed(self) -> None:
        self.status = 302
        with self.assertRaises(HAError):
            await self.client.states()
        self.assertEqual(len(self.calls), 1)
        self.ws_mode = "redirect"
        with self.assertRaises(HAError):
            await self.client.statistics([POWER], START, END, "hour")
        self.assertEqual(len(self.calls), 2)
        self.assertIsNone(self.ws_auth)

    async def test_oversized_http_and_websocket_are_rejected_without_truncation(self) -> None:
        small_client = HAClient(str(self.server.make_url("/")).rstrip("/"), TOKEN,
                                max_response_bytes=1024, timeout_seconds=1)
        try:
            self.raw_body = json.dumps([state(value="9" * 5000)])
            with self.assertRaises(HAError):
                await small_client.states()
            self.ws_mode = "huge"
            with self.assertRaises(HAError):
                await small_client.statistics([POWER], START, END, "hour")
        finally:
            await small_client.close()

    async def test_one_deadline_covers_websocket_greeting(self) -> None:
        short_client = HAClient(str(self.server.make_url("/")).rstrip("/"), TOKEN, timeout_seconds=0.02)
        try:
            self.ws_mode = "no_greeting"
            with self.assertRaises(HAError):
                await short_client.statistics([POWER], START, END, "hour")
        finally:
            await short_client.close()

    async def test_service_is_dispatched_once_and_http_acceptance_returns_no_confirmation(self) -> None:
        self.response = []
        self.assertIsNone(await self.client.call_service("switch", "turn_off", {"entity_id": "switch.coffee"}))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(json.loads(self.calls[0]["body"]), {"entity_id": "switch.coffee"})
        self.assertEqual(self.calls[0]["path"], "/api/services/switch/turn_off")

    async def test_service_timeout_and_500_are_uncertain_and_never_retried(self) -> None:
        self.status = 500
        self.raw_body = f"private upstream error {TOKEN}"
        with self.assertRaises(HADispatchUncertain) as failure:
            await self.client.call_service("switch", "turn_off", {"entity_id": "switch.coffee"})
        self.assertNotIn(TOKEN, str(failure.exception))
        self.assertEqual(len(self.calls), 1)
        short_client = HAClient(str(self.server.make_url("/")).rstrip("/"), TOKEN, timeout_seconds=0.02)
        try:
            self.status = 200
            self.delay = 0.08
            with self.assertRaises(HADispatchUncertain):
                await short_client.call_service("switch", "turn_off", {"entity_id": "switch.coffee"})
            self.assertEqual(len(self.calls), 2)
        finally:
            await short_client.close()

    async def test_rejected_service_and_invalid_data_do_not_retry(self) -> None:
        self.status = 403
        with self.assertRaises(HAError) as failure:
            await self.client.call_service("switch", "turn_off", {})
        self.assertNotIsInstance(failure.exception, HADispatchUncertain)
        with self.assertRaises(ValueError):
            await self.client.call_service("../secret", "turn_off", {})
        with self.assertRaises(ValueError):
            await self.client.call_service("switch", "turn_off", {"value": float("nan")})
        self.assertEqual(len(self.calls), 1)

    async def test_closed_client_cannot_reopen(self) -> None:
        await self.client.close()
        with self.assertRaises(HAError):
            await self.client.states()
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
