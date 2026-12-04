"""Exercise the production Unix-socket transport on a Linux runner."""
import asyncio
from pathlib import Path
import stat
import tempfile
import unittest

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import uvicorn

from smart_home_mcp.__main__ import open_private_socket
from smart_home_mcp.config import GatewayConfig, Runtime
from smart_home_mcp.gateway import Gateway
from smart_home_mcp.server import create_app


class StubHA:
    async def close(self):
        pass

    async def state(self, entity):
        return {"entity_id": entity, "state": "off", "attributes": {}}


class UnixTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_mcp_over_private_socket_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.sock"
            token = "private-test-credential-" * 2
            runtime = Runtime(config=GatewayConfig(), ha_url="http://localhost:18123",
                              ha_token="upstream", read_token=token, state_dir=Path(directory))
            gateway = Gateway(runtime, ha=StubHA())
            app = create_app(runtime, gateway=gateway)
            with open_private_socket(path) as listener:
                server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="critical", lifespan="on"))
                task = asyncio.create_task(server.serve(sockets=[listener]))
                try:
                    async with asyncio.timeout(5):
                        while not server.started:
                            if task.done():
                                await task
                            await asyncio.sleep(0.01)
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o660)
                    async with httpx.AsyncClient(
                        transport=httpx.AsyncHTTPTransport(uds=str(path)),
                        headers={"Authorization": f"Bearer {token}"}, trust_env=False,
                    ) as http:
                        async with streamable_http_client("http://localhost:18089/mcp", http_client=http) as (read, write, _):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                result = await session.call_tool("home_overview")
                                self.assertFalse(result.isError)
                                self.assertEqual(result.structuredContent["home_assistant"], "reachable")
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(task, 5)


if __name__ == "__main__":
    unittest.main()
