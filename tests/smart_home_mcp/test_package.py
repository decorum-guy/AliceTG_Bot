from __future__ import annotations

from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import zipfile


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build-smart-home-plugin.py"
spec = importlib.util.spec_from_file_location("smart_home_plugin_builder", SCRIPT)
assert spec is not None and spec.loader is not None
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

# Explicit test fixtures, never a deployed endpoint or a household credential.
TEST_URL = "https://home.example.test/mcp"
TEST_TOKEN = "fixture-only-bearer-credential-never-live"


def manifest():
    return json.loads(builder.MANIFEST_PATH.read_text(encoding="utf-8"))


def verification(url=TEST_URL):
    return builder.EndpointVerification(url, tuple(sorted(builder.REQUIRED_TOOLS)))


def tool(name, *, read_only=True):
    return SimpleNamespace(name=name, annotations=SimpleNamespace(readOnlyHint=read_only))


def page(tools=None, cursor=None):
    if tools is None:
        tools = [tool(name) for name in sorted(builder.REQUIRED_TOOLS)]
    return SimpleNamespace(tools=tools, nextCursor=cursor)


@asynccontextmanager
async def context(value):
    yield value


class PackageTests(unittest.TestCase):
    def test_archive_has_only_manifests_and_correct_auth_declaration(self):
        data = builder.build_archive(manifest(), verification())
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), [
                "artem-smart-home/plugin.json", "artem-smart-home/mcp.json",
            ])
            plugin = json.loads(archive.read("artem-smart-home/plugin.json"))
            mcp = json.loads(archive.read("artem-smart-home/mcp.json"))
            self.assertEqual(plugin["$schema"], builder.PLUGIN_SCHEMA)
            self.assertEqual(plugin["extensions"]["com.openai"]["interface"]["displayName"], "Артём — умный дом")
            self.assertEqual(mcp["$schema"], builder.MCP_SCHEMA)
            server = mcp["mcpServers"]["artem-smart-home"]
            self.assertEqual(server["url"], TEST_URL)
            self.assertEqual(server["type"], "streamable-http")
            self.assertEqual(server["extensions"]["com.openai"]["auth"], {"type": "api_key", "headerScheme": "bearer"})
            self.assertNotIn("headers", server)
            for name in archive.namelist():
                self.assertNotIn(TEST_TOKEN, archive.read(name).decode("utf-8"))
                self.assertEqual(archive.getinfo(name).external_attr >> 16, 0o100644)
        self.assertEqual(data, builder.build_archive(manifest(), verification()))

    def test_bad_urls_cannot_be_packaged(self):
        for value in (
            "http://home.example.test/mcp", "https://home.example.test/",
            "https://home.example.test/mcp/", "https://user:secret@home.example.test/mcp",
            "https://home.example.test/mcp?token=secret", "https://home.example.test/mcp#fragment",
            "https://home.example.test/mcp?", "https://home.example.test/mcp#",
            "https:///mcp", "https://home.example.test:65536/mcp", "https://home.example.test/mcp\n",
            "https://bad host.example.test/mcp", "https://home.example.test\\@other.example.test/mcp",
        ):
            with self.subTest(value=value), self.assertRaises(builder.BuildError):
                builder.build_archive(manifest(), verification(value))

    def test_incomplete_verification_cannot_be_packaged(self):
        incomplete = builder.EndpointVerification(TEST_URL, ("home_overview",))
        with self.assertRaises(builder.BuildError):
            builder.build_archive(manifest(), incomplete)

    def test_invalid_metadata_cannot_be_packaged(self):
        data = manifest()
        data["extensions"]["com.openai"]["interface"]["shortDescription"] = "x" * 31
        with self.assertRaises(builder.BuildError):
            builder.build_archive(data, verification())

    def test_cli_has_no_skip_or_token_argument_and_runs_from_other_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--help"], cwd=directory,
                capture_output=True, text=True, timeout=10, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--url", result.stdout)
        self.assertIn("--output", result.stdout)
        self.assertNotIn("--skip", result.stdout)
        self.assertNotIn("--token", result.stdout)

    def test_cli_missing_token_stops_before_verification(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(builder, "create_verified_archive") as create:
            with redirect_stderr(io.StringIO()) as stderr:
                status = builder.main(["--url", TEST_URL, "--output", "unused.zip"])
        self.assertEqual(status, 2)
        self.assertIn("SMART_HOME_MCP_TOKEN", stderr.getvalue())
        create.assert_not_called()

    def test_cli_does_not_print_secrets_from_transport_exception(self):
        failed = AsyncMock(side_effect=RuntimeError(f"private detail: {TEST_TOKEN}"))
        with patch.dict(os.environ, {"SMART_HOME_MCP_TOKEN": TEST_TOKEN}), patch.object(builder, "create_verified_archive", failed):
            with redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as stdout:
                status = builder.main(["--url", TEST_URL, "--output", "unused.zip"])
        self.assertEqual(status, 2)
        self.assertNotIn(TEST_TOKEN, stderr.getvalue() + stdout.getvalue())
        self.assertIn("RuntimeError", stderr.getvalue())


class VerifiedArchiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_verifier_receives_credential_but_archive_does_not(self):
        verifier = AsyncMock(return_value=verification())
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "plugin.zip"
            result = await builder.create_verified_archive(TEST_URL, output, TEST_TOKEN, verifier=verifier)
            self.assertEqual(result, output.resolve())
            verifier.assert_awaited_once_with(TEST_URL, TEST_TOKEN)
            with zipfile.ZipFile(output) as archive:
                contents = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
                self.assertNotIn(TEST_TOKEN, contents)
            self.assertEqual(list(output.parent.iterdir()), [output])

    async def test_failed_live_verification_leaves_existing_archive_untouched(self):
        verifier = AsyncMock(side_effect=RuntimeError("fixture transport failure"))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "plugin.zip"
            output.write_bytes(b"previous archive fixture")
            with self.assertRaises(RuntimeError):
                await builder.create_verified_archive(TEST_URL, output, TEST_TOKEN, verifier=verifier)
            self.assertEqual(output.read_bytes(), b"previous archive fixture")
            self.assertEqual(list(Path(directory).iterdir()), [output])

    async def test_verifier_cannot_substitute_endpoint(self):
        verifier = AsyncMock(return_value=verification("https://other.example.test/mcp"))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "plugin.zip"
            with self.assertRaises(builder.BuildError):
                await builder.create_verified_archive(TEST_URL, output, TEST_TOKEN, verifier=verifier)
            self.assertFalse(output.exists())


class LiveVerifierContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = SimpleNamespace(
            initialize=AsyncMock(), list_tools=AsyncMock(return_value=page()),
            call_tool=AsyncMock(return_value=SimpleNamespace(
                isError=False, structuredContent={"gateway": "running", "home_assistant": "unreachable_or_unauthorized"}, content=[],
            )),
        )
        self.client = object()
        self.http = patch("httpx.AsyncClient", side_effect=lambda **kwargs: context(self.client))
        self.transport = patch(
            "mcp.client.streamable_http.streamable_http_client",
            side_effect=lambda *args, **kwargs: context(("read", "write", lambda: None)),
        )
        self.sessions = patch("mcp.ClientSession", side_effect=lambda *args, **kwargs: context(self.session))
        self.http_mock = self.http.start()
        self.transport_mock = self.transport.start()
        self.sessions.start()
        self.addCleanup(self.http.stop)
        self.addCleanup(self.transport.stop)
        self.addCleanup(self.sessions.stop)

    async def test_real_verifier_logic_discovers_paginated_tools_and_only_calls_overview(self):
        tools = page().tools
        tools.append(tool("home_execute_action", read_only=False))
        self.session.list_tools.side_effect = [page(tools[:4], "next"), page(tools[4:])]
        report = await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.assertEqual(report.url, TEST_URL)
        self.assertIn("home_execute_action", report.tool_names)
        self.session.initialize.assert_awaited_once()
        self.session.call_tool.assert_awaited_once_with("home_overview", {})
        self.assertEqual(self.session.list_tools.await_args_list[1].kwargs, {"cursor": "next"})
        kwargs = self.http_mock.call_args.kwargs
        self.assertEqual(kwargs["headers"], {"Authorization": f"Bearer {TEST_TOKEN}"})
        self.assertFalse(kwargs["follow_redirects"])
        self.assertTrue(kwargs["verify"])
        self.transport_mock.assert_called_once_with(TEST_URL, http_client=self.client, terminate_on_close=False)

    async def test_missing_tools_rejected_before_any_call(self):
        self.session.list_tools.return_value = page([tool("home_overview")])
        with self.assertRaises(builder.BuildError):
            await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.session.call_tool.assert_not_awaited()

    async def test_non_readonly_annotation_rejected_before_any_call(self):
        tools = page().tools
        for entry in tools:
            if entry.name == "home_overview":
                entry.annotations.readOnlyHint = False
        self.session.list_tools.return_value = page(tools)
        with self.assertRaises(builder.BuildError):
            await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.session.call_tool.assert_not_awaited()

    async def test_tool_error_is_rejected_without_using_returned_message(self):
        self.session.call_tool.return_value = SimpleNamespace(
            isError=True, structuredContent={"secret": TEST_TOKEN}, content=[],
        )
        with self.assertRaises(builder.BuildError) as raised:
            await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.assertNotIn(TEST_TOKEN, str(raised.exception))

    async def test_legacy_json_text_overview_is_accepted(self):
        self.session.call_tool.return_value = SimpleNamespace(
            isError=False, structuredContent=None,
            content=[SimpleNamespace(type="text", text='{"gateway":"running"}')],
        )
        report = await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.assertEqual(report.url, TEST_URL)

    async def test_unexpected_overview_response_is_rejected(self):
        self.session.call_tool.return_value = SimpleNamespace(
            isError=False, structuredContent={"unexpected": True}, content=[],
        )
        with self.assertRaises(builder.BuildError):
            await builder.verify_endpoint(TEST_URL, TEST_TOKEN)

    async def test_repeated_cursor_does_not_loop_forever(self):
        self.session.list_tools.side_effect = [page([], "repeat"), page([], "repeat")]
        with self.assertRaises(builder.BuildError):
            await builder.verify_endpoint(TEST_URL, TEST_TOKEN)
        self.assertEqual(self.session.list_tools.await_count, 2)
        self.session.call_tool.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
