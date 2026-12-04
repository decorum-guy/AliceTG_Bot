import json
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from smart_home_mcp.config import ServiceConfig
from smart_home_mcp.services import probe_service, probe_services


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []

        async def handler(request):
            self.requests.append(dict(request.headers))
            if request.path == "/ready":
                return web.json_response({"ok": True, "service": "panel", "secret": "do-not-return",
                                          "integrationsConfigured": {"homeAssistant": True, "private": "do-not-return"}})
            if request.path == "/redirect":
                raise web.HTTPFound("/ready")
            if request.path == "/large":
                return web.Response(body=b"x" * 65537)
            if request.path == "/nan":
                return web.Response(text='{"status": NaN}', content_type="application/json")
            if request.path == "/infinity":
                return web.Response(text='{"status": 1e9999}', content_type="application/json")
            if request.path == "/deep":
                return web.Response(text='{"status":' + '[' * 12000 + '0' + ']' * 12000 + '}',
                                    content_type="application/json")
            return web.json_response({"ok": False}, status=503)

        app = web.Application()
        app.router.add_get("/{path}", handler)
        self.server = TestServer(app)
        await self.server.start_server()

    async def asyncTearDown(self):
        await self.server.close()

    async def test_only_projected_values_and_dedicated_upstream_header(self):
        config = ServiceConfig(label="Samsung", url_env="SMART_HOME_PANEL_URL", token_env="SMART_HOME_PANEL_TOKEN",
                               fields=["ok", "service", "integrationsConfigured.homeAssistant"])
        result = await probe_service("samsung-panel", config, {
            "SMART_HOME_PANEL_URL": str(self.server.make_url("/ready")), "SMART_HOME_PANEL_TOKEN": "upstream-only",
        })
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["details"]["integrationsConfigured.homeAssistant"], True)
        self.assertNotIn("do-not-return", json.dumps(result))
        self.assertNotIn("upstream-only", json.dumps(result))
        self.assertEqual(self.requests[-1]["Authorization"], "Bearer upstream-only")

    async def test_missing_auth_is_not_sent_as_unauthenticated_request(self):
        config = ServiceConfig(label="Samsung", url_env="SMART_HOME_PANEL_URL", token_env="SMART_HOME_PANEL_TOKEN")
        result = await probe_service("samsung-panel", config, {"SMART_HOME_PANEL_URL": str(self.server.make_url("/ready"))})
        self.assertEqual(result["status"], "configuration_error")
        self.assertEqual(self.requests, [])

    async def test_redirect_is_not_followed_and_response_bounded(self):
        config = ServiceConfig(label="Samsung", url_env="SMART_HOME_PANEL_URL")
        for path, status in (("/redirect", "redirect_rejected"), ("/large", "response_too_large"), ("/down", "not_ready")):
            result = await probe_service("samsung-panel", config, {"SMART_HOME_PANEL_URL": str(self.server.make_url(path))})
            self.assertEqual(result["status"], status)
        self.assertEqual(len(self.requests), 3)

    async def test_unconfigured_is_not_healthy(self):
        config = ServiceConfig(label="Samsung", url_env="SMART_HOME_PANEL_URL")
        self.assertEqual((await probe_service("samsung-panel", config, {}))["status"], "not_configured")

    async def test_nonfinite_values_are_invalid_response(self):
        config = ServiceConfig(label="Samsung", url_env="SMART_HOME_PANEL_URL")
        for path in ("/nan", "/infinity"):
            result = await probe_service("samsung-panel", config, {"SMART_HOME_PANEL_URL": str(self.server.make_url(path))})
            self.assertEqual(result["status"], "invalid_response")

    async def test_nested_invalid_response_does_not_abort_other_health_probes(self):
        configs = {
            "broken": ServiceConfig(label="Broken", url_env="SMART_HOME_BROKEN_URL"),
            "healthy": ServiceConfig(label="Healthy", url_env="SMART_HOME_HEALTHY_URL", fields=["ok"]),
        }
        results = await probe_services(configs, {
            "SMART_HOME_BROKEN_URL": str(self.server.make_url("/deep")),
            "SMART_HOME_HEALTHY_URL": str(self.server.make_url("/ready")),
        })
        self.assertEqual({item["id"]: item["status"] for item in results},
                         {"broken": "invalid_response", "healthy": "ready"})
        self.assertEqual(len(self.requests), 2)


if __name__ == "__main__":
    unittest.main()
