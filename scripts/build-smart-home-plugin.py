#!/usr/bin/env python3
"""Verify a deployed MCP endpoint, then package its private native plugin.

This command never deploys the server or uploads/installs a plugin. A credential
comes only from SMART_HOME_MCP_TOKEN; neither credentials nor probe output belong
in the archive. The CLI intentionally has no way to skip the live verification.
"""
from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
import io
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any, NamedTuple
from urllib.parse import urlsplit
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "plugins" / "artem-smart-home" / "plugin.json"
PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
REQUIRED_TOOLS = frozenset({
    "home_overview", "home_find_entities", "home_get_states", "home_get_history",
    "home_get_statistics", "coffee_diagnostics", "home_service_status", "home_host_status",
})


class BuildError(ValueError):
    """An actionable, credential-free error suitable for CLI output."""


class EndpointVerification(NamedTuple):
    url: str
    tool_names: tuple[str, ...]


def validate_url(url: str) -> str:
    """Accept only an explicit HTTPS MCP endpoint without URL credentials."""
    if not isinstance(url, str) or any(character.isspace() or ord(character) < 32 for character in url):
        raise BuildError("Use an HTTPS URL ending in /mcp, without whitespace")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise BuildError("The endpoint URL is invalid") from None
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or "?" in url or "#" in url or not parsed.path.endswith("/mcp")
        or "\\" in url or (port is not None and not 1 <= port <= 65535)
    ):
        raise BuildError("Use an HTTPS URL ending in /mcp, without credentials, query or fragment")
    return url


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    if manifest.get("$schema") != PLUGIN_SCHEMA or manifest.get("name") != "artem-smart-home":
        raise BuildError("The plugin template has an unexpected schema or name")
    if not isinstance(manifest.get("version"), str) or not re.fullmatch(
        r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", manifest["version"]
    ):
        raise BuildError("The plugin template requires a release SemVer version")
    try:
        interface = manifest["extensions"]["com.openai"]["interface"]
        display_name = interface["displayName"]
        description = interface["shortDescription"]
        capabilities = interface["capabilities"]
        if not isinstance(display_name, str) or not display_name.strip():
            raise ValueError
        if not isinstance(description, str) or not description.strip() or len(description) > 30:
            raise ValueError
        if interface["category"] != "Productivity" or not isinstance(capabilities, list):
            raise ValueError
        if any(not isinstance(value, str) or not value.strip() for value in capabilities):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise BuildError("The plugin template contains invalid OpenAI interface metadata") from None


async def verify_endpoint(url: str, token: str) -> EndpointVerification:
    """Use the real MCP client; perform discovery and one known read-only call.

    Upstream service errors can appear in home_overview. A successful response
    proves the MCP connection, not that every device or upstream is healthy.
    """
    validate_url(url)
    if not token or token != token.strip() or any(ord(char) < 32 or ord(char) > 126 for char in token):
        raise BuildError("SMART_HOME_MCP_TOKEN must contain a nonblank ASCII credential without whitespace at its edges")

    # Lazy imports keep --help and the pure packaging tests independent of the
    # bot environment. Run this command with requirements-smart-home-mcp.txt.
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(20.0, connect=10.0),
        follow_redirects=False, verify=True, trust_env=False,
    ) as client:
        async with streamable_http_client(url, http_client=client, terminate_on_close=False) as streams:
            async with ClientSession(
                streams[0], streams[1], read_timeout_seconds=timedelta(seconds=25)
            ) as session:
                await session.initialize()
                tools = {}
                cursor = None
                seen_cursors = set()
                for _ in range(10):
                    page = await session.list_tools(cursor=cursor)
                    for tool in page.tools:
                        if tool.name in tools or len(tools) >= 128:
                            raise BuildError("MCP discovery returned duplicate or excessive tools")
                        tools[tool.name] = tool
                    cursor = page.nextCursor
                    if not cursor:
                        break
                    if cursor in seen_cursors:
                        raise BuildError("MCP discovery returned a repeated pagination cursor")
                    seen_cursors.add(cursor)
                else:
                    raise BuildError("MCP discovery exceeded its pagination limit")

                if not REQUIRED_TOOLS.issubset(tools):
                    missing = ", ".join(sorted(REQUIRED_TOOLS - tools.keys()))
                    raise BuildError(f"The endpoint is missing required diagnostic tools: {missing}")
                for name in REQUIRED_TOOLS:
                    annotations = tools[name].annotations
                    if annotations is None or annotations.readOnlyHint is not True:
                        raise BuildError(f"Required diagnostic tool is not declared read-only: {name}")
                # Never call additional discovered tools, including opt-in
                # home_execute_action. No physical device action is tested here.
                result = await session.call_tool("home_overview", {})
                if result.isError:
                    raise BuildError("home_overview reported an MCP tool error; no archive was created")
                overview = result.structuredContent
                if overview is None:
                    for content in result.content:
                        if content.type == "text":
                            try:
                                candidate = json.loads(content.text)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(candidate, dict):
                                overview = candidate
                                break
                if not isinstance(overview, dict) or overview.get("gateway") != "running":
                    raise BuildError("home_overview returned an unexpected response; no archive was created")
    return EndpointVerification(url=url, tool_names=tuple(sorted(tools)))


def build_archive(manifest: Mapping[str, Any], verification: EndpointVerification) -> bytes:
    """Pure, deterministic serialization after verification; no credentials/I/O."""
    validate_manifest(manifest)
    url = validate_url(verification.url)
    if not REQUIRED_TOOLS.issubset(verification.tool_names):
        raise BuildError("Verification did not confirm every required diagnostic tool")
    mcp = {
        "$schema": MCP_SCHEMA,
        "mcpServers": {
            "artem-smart-home": {
                "type": "streamable-http",
                "url": url,
                "extensions": {"com.openai": {"auth": {"type": "api_key", "headerScheme": "bearer"}}},
            },
        },
    }
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in (("plugin.json", manifest), ("mcp.json", mcp)):
            member = zipfile.ZipInfo(f"artem-smart-home/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o100644 << 16
            archive.writestr(member, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    return target.getvalue()


async def create_verified_archive(
    url: str,
    output: Path,
    token: str,
    *,
    verifier: Callable[[str, str], Awaitable[EndpointVerification]] = verify_endpoint,
) -> Path:
    """Verify first, then atomically write. The injectable verifier is for tests."""
    validate_url(url)
    output = Path(output).expanduser().resolve()
    if output.suffix.lower() != ".zip":
        raise BuildError("--output must be a ZIP filename")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    validate_manifest(manifest)
    verification = await asyncio.wait_for(verifier(url, token), timeout=45)
    if verification.url != url:
        raise BuildError("Verification returned a different endpoint")
    data = build_archive(manifest, verification)
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{output.name}.", dir=output.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.replace(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Deployed HTTPS MCP endpoint ending in /mcp")
    parser.add_argument("--output", type=Path, required=True, help="Destination ZIP (absolute or relative)")
    args = parser.parse_args(argv)
    token = os.environ.get("SMART_HOME_MCP_TOKEN", "")
    if not token:
        print("Build failed: set SMART_HOME_MCP_TOKEN through your local secret environment.", file=sys.stderr)
        return 2
    # SDK debug logs must not emit request data or returned household information.
    previous_logging_disable = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        output = asyncio.run(create_verified_archive(args.url, args.output, token))
    except BuildError as error:
        print(f"Build failed: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        # Exception messages can include HTTP headers or private endpoint data.
        print(f"Build failed ({type(error).__name__}): live verification or packaging failed; no new archive was created.", file=sys.stderr)
        return 2
    finally:
        logging.disable(previous_logging_disable)
    print("Verified MCP discovery and home_overview; all 8 required diagnostic tools are declared read-only.")
    print("This does not establish that every upstream service is healthy or that ChatGPT is connected.")
    print(f"Created: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
