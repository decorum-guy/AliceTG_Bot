from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import socket
import tempfile
import unittest
from datetime import datetime, timezone

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import uvicorn

from smart_home_mcp.config import ActionConfig, GatewayConfig, Runtime
from smart_home_mcp.gateway import Gateway
from smart_home_mcp.server import create_app


class FakeHA:
    def __init__(self):
        self.value = "on"
        self.calls = []
        self.updated = "2026-12-01T10:00:00+00:00"

    async def close(self):
        pass

    async def state(self, entity):
        return {"entity_id": entity, "state": self.value,
                "last_updated": self.updated,
                "attributes": {"friendly_name": "Coffee", "unit_of_measurement": "W",
                               "entity_picture": "https://private.invalid/?token=do-not-return"}}

    async def states(self):
        return [await self.state("switch.kofemashina")]

    async def call_service(self, domain, service, data):
        self.calls.append((domain, service, data))
        self.value = "off"
        self.updated = datetime.now(timezone.utc).isoformat()


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        logging.getLogger("mcp").setLevel(logging.CRITICAL)
        self.directory = tempfile.TemporaryDirectory()
        self.fake = FakeHA()
        self.config = GatewayConfig()
        self.server = None
        self.task = None
        self.read_token = "r" * 40
        self.control_token = "c" * 40

    async def start(self, actions=False):
        config = self.config
        if actions:
            config = GatewayConfig(enable_actions=True, actions={
                "coffee-off": ActionConfig(label="Stop coffee machine", domain="switch", service="turn_off",
                                           entity_id="switch.kofemashina", expected_state="off"),
            })
        runtime = Runtime(config=config, ha_url="http://127.0.0.1:18123", ha_token="upstream-secret",
                          read_token=self.read_token, control_token=self.control_token,
                          state_dir=Path(self.directory.name))
        gateway = Gateway(runtime, ha=self.fake)
        app = create_app(runtime, gateway=gateway)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.sock.setblocking(False)
        port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False, lifespan="on"))
        self.task = asyncio.create_task(self.server.serve(sockets=[self.sock]))
        async with asyncio.timeout(5):
            while not self.server.started:
                if self.task.done():
                    await self.task
                await asyncio.sleep(0.01)

    async def asyncTearDown(self):
        if self.server:
            self.server.should_exit = True
        if self.task:
            await asyncio.wait_for(self.task, 5)
        self.directory.cleanup()

    async def test_real_sdk_initialize_list_and_read(self):
        await self.start()
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {self.read_token}"}, trust_env=False) as http:
            async with streamable_http_client(self.url + "/mcp", http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    self.assertEqual(init.serverInfo.name, "Artem Smart Home")
                    listing = await session.list_tools()
                    names = {tool.name for tool in listing.tools}
                    self.assertEqual(len(names), 8)
                    self.assertNotIn("home_execute_action", names)
                    self.assertTrue(all(tool.annotations.readOnlyHint for tool in listing.tools))
                    state = await session.call_tool("home_get_states", {"entity_ids": ["switch.kofemashina"]})
                    self.assertFalse(state.isError)
                    result = state.structuredContent
                    self.assertEqual(result["entities"][0]["state"], "on")
                    self.assertNotIn("do-not-return", json.dumps(result))
                    rejected = await session.call_tool("home_get_states", {"entity_ids": ["lock.front_door"]})
                    self.assertTrue(rejected.isError)
                    hidden = await session.call_tool("home_execute_action", {"action_id": "coffee-off", "request_id": "abc123456789012345"})
                    self.assertTrue(hidden.isError)
        self.assertEqual(self.fake.calls, [])

    async def test_all_mcp_methods_require_auth_health_is_minimal(self):
        await self.start()
        async with httpx.AsyncClient(trust_env=False) as http:
            for path, method in (("/mcp", "POST"), ("/mcp", "GET"), ("/mcp", "DELETE"), ("/mcp/", "POST")):
                response = await http.request(method, self.url + path, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(response.status_code, 401)
                self.assertIn("WWW-Authenticate", response.headers)
            wrong = await http.post(self.url + "/mcp", headers={"Authorization": "Bearer upstream-secret"})
            self.assertEqual(wrong.status_code, 401)
            duplicate = await http.post(self.url + "/mcp", headers=[("Authorization", f"Bearer {self.read_token}"), ("Authorization", f"Bearer {self.read_token}")])
            self.assertEqual(duplicate.status_code, 401)
            health = await http.get(self.url + "/health/live")
            self.assertEqual(health.json(), {"status": "live", "service": "smart-home-mcp"})

    async def test_host_origin_and_oversized_body_rejected(self):
        await self.start()
        headers = {"Authorization": f"Bearer {self.read_token}", "Accept": "application/json, text/event-stream"}
        async with httpx.AsyncClient(trust_env=False) as http:
            bad_host = await http.post(self.url + "/mcp", headers={**headers, "Host": "evil.invalid"}, json={})
            self.assertEqual(bad_host.status_code, 421)
            bad_origin = await http.post(self.url + "/mcp", headers={**headers, "Origin": "https://evil.invalid"}, json={})
            self.assertEqual(bad_origin.status_code, 403)
            large = await http.post(self.url + "/mcp", headers={**headers, "Content-Type": "application/json"}, content=" " * 65537)
            self.assertEqual(large.status_code, 413)

    async def test_control_token_guard_and_idempotent_dispatch(self):
        await self.start(actions=True)
        for token, should_succeed in ((self.read_token, False), (self.control_token, True)):
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False) as http:
                async with streamable_http_client(self.url + "/mcp", http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        arguments = {"action_id": "coffee-off", "request_id": "test-action-00000001"}
                        result = await session.call_tool("home_execute_action", arguments)
                        self.assertEqual(not result.isError, should_succeed)
                        if should_succeed:
                            self.assertEqual(result.structuredContent["status"], "confirmed")
                            repeated = await session.call_tool("home_execute_action", arguments)
                            self.assertTrue(repeated.structuredContent["replayed"])
        self.assertEqual(len(self.fake.calls), 1)


if __name__ == "__main__":
    unittest.main()
