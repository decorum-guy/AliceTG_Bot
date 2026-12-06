from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from fastmcp.server.auth.auth import AccessToken
import httpx
from starlette.testclient import TestClient

from smart_home_mcp.cloud_auth import CLOUD_PATH, READ_SCOPE, RESOURCE_METADATA_PATH, UPDATE_SCOPE, load_cloud_oauth
from smart_home_mcp.config import GatewayConfig, Runtime
from smart_home_mcp.samsung_updates import API_PATH, SamsungUpdater
from smart_home_mcp.server import create_app

ORIGIN = "https://home.example.test"
CALLBACK = "https://chatgpt.com/connector/oauth/fixture"
MCP_URL = ORIGIN + CLOUD_PATH
BASIC_HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
LEGACY = "local-" + "L" * 40
UPSTREAM = "fixture-only-idp-token"
VERIFIER = "p" * 48
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


class FakeGateway:
    async def states(self, entity_ids):
        return {"entities": [{"entity_id": name, "state": "off"} for name in entity_ids]}

    async def close(self):
        pass


class CloudAuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.settings = {
            "SMART_HOME_OAUTH_GITHUB_CLIENT_ID": "fixture",
            "SMART_HOME_OAUTH_GITHUB_CLIENT_SECRET": "fixture-secret",
            "SMART_HOME_OAUTH_GITHUB_OWNER_ID": "123",
            "SMART_HOME_OAUTH_SIGNING_KEY": "fictional-signing-key-" + "S" * 43,
            "SMART_HOME_OAUTH_STORAGE_KEY": Fernet.generate_key().decode("ascii"),
        }
        self.runtime = Runtime(GatewayConfig(), "http://127.0.0.1:18123", "test-ha", LEGACY,
                               public_url=ORIGIN + "/mcp", state_dir=Path(temp.name),
                               environment=self.settings)

    def app(self):
        return create_app(self.runtime, gateway=FakeGateway())

    def client(self):
        return TestClient(self.app(), base_url=ORIGIN, follow_redirects=False)

    def auth_code(self, client, scopes=READ_SCOPE):
        reg = client.post("/register", json={
            "redirect_uris": [CALLBACK], "client_name": "ChatGPT fixture",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            "token_endpoint_auth_method": "none", "scope": scopes,
        })
        self.assertEqual(reg.status_code, 201, reg.text)
        client_id = reg.json()["client_id"]
        parameters = {
            "client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code",
            "scope": scopes, "state": "flow-state", "resource": MCP_URL,
            "code_challenge": CHALLENGE, "code_challenge_method": "S256",
        }
        other_resource = client.get("/authorize", params=dict(parameters, resource=ORIGIN + "/other"))
        self.assertEqual(parse_qs(urlsplit(other_resource.headers["location"]).query)["error"], ["invalid_request"])
        page = client.get("/authorize", params=parameters)
        consent = client.get(page.headers["location"])
        fields = dict(re.findall(r'name="(csrf_token|txn_id)" value="([^"]+)"', consent.text))
        self.assertEqual(len(fields), 2)
        upstream = client.post("/consent", data=dict(fields, action="approve"))
        upstream_params = parse_qs(urlsplit(upstream.headers["location"]).query)
        self.assertEqual(upstream_params["code_challenge_method"], ["S256"])
        self.assertEqual(upstream_params["scope"], [READ_SCOPE])
        with patch("fastmcp.server.auth.oauth_proxy.proxy.AsyncOAuth2Client.fetch_token",
                   AsyncMock(return_value={"access_token": UPSTREAM, "scope": READ_SCOPE})):
            callback = client.get("/auth/callback", params={"code": "fixture-code", "state": upstream_params["state"][0]})
        self.assertEqual(callback.status_code, 302)
        params = parse_qs(urlsplit(callback.headers["location"]).query)
        self.assertEqual(params["state"], ["flow-state"])
        return {"grant_type": "authorization_code", "code": params["code"][0], "client_id": client_id,
                "redirect_uri": CALLBACK, "code_verifier": VERIFIER, "resource": MCP_URL}

    def call(self, client, token, method, params=None, path=CLOUD_PATH):
        payload = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params:
            payload["params"] = params
        return client.post(path, headers={**BASIC_HEADERS, "Authorization": f"Bearer {token}"}, json=payload)

    def test_discovery_and_credential_separation(self):
        with self.client() as client:
            response = self.call(client, LEGACY, "tools/list")
            self.assertEqual(response.status_code, 401)
            self.assertIn(ORIGIN + RESOURCE_METADATA_PATH, response.headers["WWW-Authenticate"])
            protected = client.get(RESOURCE_METADATA_PATH).json()
            self.assertEqual(protected["resource"], MCP_URL)
            metadata = client.get("/.well-known/oauth-authorization-server").json()
            self.assertEqual(metadata["issuer"], protected["authorization_servers"][0])
            self.assertEqual(metadata["code_challenge_methods_supported"], ["S256"])
            self.assertEqual(protected["scopes_supported"], [READ_SCOPE])
            self.assertEqual(client.get("/health/live").status_code, 200)
            evil = client.post("/register", json={"redirect_uris": ["https://evil.example/"]})
            self.assertEqual(evil.status_code, 400, evil.text)
            base = self.call(client, LEGACY, "tools/list", path="/mcp")
            self.assertEqual(base.status_code, 200)
            self.assertTrue(all(not tool.get("_meta") for tool in base.json()["result"]["tools"]))

    def test_pkce_owner_binding_and_persistent_encrypted_grant(self):
        github_identity = AccessToken(token=UPSTREAM, client_id="123", scopes=[READ_SCOPE], claims={"sub": "123"})
        with patch("smart_home_mcp.cloud_auth.GitHubTokenVerifier.verify_token", AsyncMock(return_value=github_identity)) as verifier:
            with self.client() as client:
                form = self.auth_code(client)
                wrong_pkce = client.post("/token", data=dict(form, code_verifier="x" * 48))
                self.assertEqual(wrong_pkce.json()["error"], "invalid_grant")
                self.assertIn(wrong_pkce.status_code, (400, 401))
                response = client.post("/token", data=form)
                self.assertEqual(response.status_code, 200, response.text)
                token = response.json()["access_token"]
                self.assertNotEqual(token, UPSTREAM)
                self.assertEqual(client.post("/token", data=form).json()["error"], "invalid_grant")

            with self.client() as client:
                tools = self.call(client, token, "tools/list").json()["result"]["tools"]
                self.assertEqual(len(tools), 8)
                for tool in tools:
                    self.assertTrue(tool["annotations"]["readOnlyHint"])
                    self.assertEqual(tool["_meta"]["securitySchemes"], [{"type": "oauth2", "scopes": [READ_SCOPE]}])
                result = self.call(client, token, "tools/call", {"name": "home_get_states", "arguments": {
                    "entity_ids": ["switch.kofemashina"],
                }}).json()["result"]
                self.assertEqual(result["structuredContent"]["entities"][0]["state"], "off")
                self.assertEqual(self.call(client, token, "tools/list", path="/mcp").status_code, 401)
                self.assertEqual(self.call(client, UPSTREAM, "tools/list").status_code, 401)
                verifier.return_value = github_identity.model_copy(update={"claims": {"sub": "999"}})
                self.assertEqual(self.call(client, token, "tools/list").status_code, 401)
                failed = client.post("/token", data=self.auth_code(client))
                self.assertEqual(failed.json()["error"], "invalid_grant")
                self.assertIn(failed.status_code, (400, 401))
                self.assertNotIn("access_token", failed.json())
            self.assertTrue(any(self.runtime.state_dir.rglob("*.json")))
            for item in self.runtime.state_dir.rglob("*"):
                if item.is_file():
                    self.assertNotIn(UPSTREAM.encode(), item.read_bytes())

    def test_samsung_install_uses_separately_consented_scope(self):
        self.settings["SMART_HOME_SAMSUNG_UPDATE_TOKEN_FILE"] = "/fixture-path"
        github_identity = AccessToken(token=UPSTREAM, client_id="123", scopes=[READ_SCOPE], claims={"sub": "123"})
        updater = AsyncMock()
        updater.request.return_value = {"status": "accepted"}
        with patch("smart_home_mcp.server.SamsungUpdater.from_runtime", return_value=updater), patch(
            "smart_home_mcp.cloud_auth.GitHubTokenVerifier.verify_token", AsyncMock(return_value=github_identity)
        ), self.client() as client:
            tools = ["samsung_update_release", "samsung_update_request", "samsung_update_receipt"]
            arguments = {"revision": "a" * 40, "request_id": "samsung-" + "a" * 40}
            call = {"name": tools[1], "arguments": arguments}
            read = client.post("/token", data=self.auth_code(client)).json()["access_token"]
            read_tools = self.call(client, read, "tools/list").json()["result"]["tools"]
            self.assertTrue(all(tool["name"] not in tools for tool in read_tools))
            self.assertTrue(self.call(client, read, "tools/call", call).json()["result"]["isError"])
            updater.request.assert_not_awaited()

            consented = client.post("/token", data=self.auth_code(client, f"{READ_SCOPE} {UPDATE_SCOPE}"))
            self.assertEqual(consented.status_code, 200, consented.text)
            write = consented.json()["access_token"]
            update_tools = [
                tool for tool in self.call(client, write, "tools/list").json()["result"]["tools"]
                if tool["name"] in tools
            ]
            self.assertEqual(len(update_tools), 3)
            for tool in update_tools:
                self.assertEqual(tool["_meta"]["securitySchemes"], [
                    {"type": "oauth2", "scopes": [READ_SCOPE, UPDATE_SCOPE]},
                ])
            installed = self.call(client, write, "tools/call", call).json()["result"]
            self.assertEqual(installed["structuredContent"], {"status": "accepted"})
            updater.request.assert_awaited_once_with(arguments["revision"], arguments["request_id"])

    def test_incomplete_configuration_fails_closed(self):
        self.settings.pop("SMART_HOME_OAUTH_GITHUB_OWNER_ID")
        with self.assertRaises(ValueError):
            load_cloud_oauth(self.runtime)

    @contextmanager
    def samsung_terminal_upstream(self, attempt_status, result, token):
        source = os.environ.get("PANEL_RECEIPTS_TEST_REPO")
        if not source:
            yield lambda request: httpx.Response(200, json=result)
            return

        # Optional paired-repository run through the production router and
        # worker with fixture CI evidence and a simulated installer.
        from fastapi import FastAPI
        from panel_agent.samsung_update_requests import build_samsung_update_router

        module = Path(source) / "scripts" / "auto-deploy" / "auto_deploy.py"
        spec = importlib.util.spec_from_file_location("panel_worker", module)
        worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker)
        revision = result["revision"]
        calls = []

        class GitHub:
            def main(self, _target):
                return revision

            def green(self, _target, _revision):
                return []

        def adapter(_target, sha, _state_root):
            calls.append(sha)
            return {"status": attempt_status, "revision": "b" * 40}

        state = worker.State(self.runtime.state_dir / attempt_status)
        config = {"targets": [{"id": "panel", "enabled": True}]}
        worker.reconcile(config, state, GitHub(), adapter)
        self.assertEqual(state.attempt("panel", revision), attempt_status)
        app = FastAPI()
        app.include_router(build_samsung_update_router(state.path, token))
        with TestClient(app) as panel:
            def send(request):
                response = panel.request(
                    request.method, request.url.path, content=request.content,
                    headers={"Authorization": request.headers["Authorization"], "Content-Type": "application/json"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                return httpx.Response(response.status_code, json=response.json())

            yield send
        worker.reconcile(config, worker.State(state.directory), GitHub(), adapter)
        self.assertEqual(calls, [revision])

    def test_samsung_mcp_delivers_terminal_receipt_when_post_response_is_lost(self):
        self.settings["SMART_HOME_SAMSUNG_UPDATE_TOKEN_FILE"] = "/fixture-path"
        owner = AccessToken(token=UPSTREAM, client_id="123", scopes=[READ_SCOPE], claims={"sub": "123"})
        revision = "a" * 40
        request_id = "samsung-" + revision
        upstream_token = "test-dedicated-updater-token-" + "x" * 40
        cases = {"rolled_back": "rollback", "failed_healthy": "rejected"}
        for attempt_status, status in cases.items():
            with self.subTest(attempt=attempt_status):
                result = {"requestId": request_id, "revision": revision, "status": status,
                          "reason": "deployment_not_completed"}
                requests = []
                with self.samsung_terminal_upstream(attempt_status, result, upstream_token) as send:
                    def lose_post_response(request):
                        requests.append((request.method, request.url.path))
                        self.assertEqual(request.headers["Authorization"], "Bearer " + upstream_token)
                        response = send(request)
                        if request.method == "POST":
                            raise httpx.ReadTimeout("response lost after commit", request=request)
                        return response

                    updater = SamsungUpdater("http://127.0.0.1:18787", upstream_token,
                                             transport=httpx.MockTransport(lose_post_response))
                    with patch("smart_home_mcp.server.SamsungUpdater.from_runtime", return_value=updater), patch(
                        "smart_home_mcp.cloud_auth.GitHubTokenVerifier.verify_token", AsyncMock(return_value=owner)
                    ), self.client() as client:
                        consented = client.post("/token", data=self.auth_code(client, f"{READ_SCOPE} {UPDATE_SCOPE}"))
                        self.assertEqual(consented.status_code, 200, consented.text)
                        token = consented.json()["access_token"]
                        response = self.call(client, token, "tools/call", {
                            "name": "samsung_update_request",
                            "arguments": {"revision": revision, "request_id": request_id},
                        }).json()["result"]
                        self.assertEqual(response["structuredContent"], result)
                        read = self.call(client, token, "tools/call", {
                            "name": "samsung_update_receipt", "arguments": {"request_id": request_id},
                        }).json()["result"]
                        self.assertEqual(read["structuredContent"], result)
                self.assertEqual(requests, [
                    ("POST", API_PATH + "/requests"),
                    ("GET", API_PATH + "/requests/" + request_id),
                    ("GET", API_PATH + "/requests/" + request_id),
                ])
