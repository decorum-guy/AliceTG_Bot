"""Connect local ChatGPT stdio to the owner's stateless Smart Home MCP."""
import json
import os
from pathlib import Path
import stat
import sys
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

READ_ONLY_TOOLS = {
    "coffee_diagnostics", "home_find_entities", "home_get_history", "home_get_states",
    "home_get_statistics", "home_host_status", "home_overview", "home_service_status",
}
METHODS = {"initialize", "notifications/initialized", "ping", "tools/list", "tools/call"}
MAX_MESSAGE = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def load_connection():
    private = Path.home() / "Library/Application Support/ArtemSmartHome"
    config_path = private / "connection.json"
    permissions = config_path.lstat()
    if not stat.S_ISREG(permissions.st_mode) or permissions.st_uid != os.getuid() or permissions.st_mode & 0o077:
        raise ValueError("Invalid local credential permissions")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    endpoint = config["url"]
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or not url.path.endswith("/mcp")
            or url.query or url.fragment or any(char.isspace() for char in endpoint)):
        raise ValueError("Invalid HTTPS configuration")
    token = config["token"]
    if not token or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise ValueError("Invalid local credential")
    return endpoint, token


def output(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
    sys.stdout.flush()


def relay():
    endpoint, token = load_connection()
    client = build_opener(ProxyHandler({}), NoRedirect())
    protocol = None
    while True:
        line = sys.stdin.buffer.readline(MAX_MESSAGE + 1)
        if not line:
            return
        if len(line) > MAX_MESSAGE:
            return
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise ValueError
        except (ValueError, UnicodeError):
            output({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid MCP message"}})
            continue
        method = message.get("method")
        expects_result = "id" in message
        request_id = message.get("id")
        params = message.get("params")
        requested_tool = params.get("name") if isinstance(params, dict) else None
        if not isinstance(method, str) or method not in METHODS or (
            method == "tools/call" and (not isinstance(requested_tool, str) or requested_tool not in READ_ONLY_TOOLS)
        ):
            if expects_result:
                output({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32601, "message": "Tool or method not available"}})
            continue
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if protocol:
            headers["MCP-Protocol-Version"] = protocol
        try:
            request = Request(endpoint, data=line, headers=headers, method="POST")
            with client.open(request, timeout=25) as response:
                if not expects_result:
                    continue
                if response.headers.get_content_type() != "application/json":
                    raise ValueError
                result = json.loads(response.read(MAX_MESSAGE + 1))
            if result.get("jsonrpc") != "2.0" or result.get("id") != request_id:
                raise ValueError
            if method == "initialize" and "result" in result:
                protocol = result["result"]["protocolVersion"]
            elif method == "tools/list" and "result" in result:
                result["result"]["tools"] = [
                    tool for tool in result["result"]["tools"]
                    if tool.get("name") in READ_ONLY_TOOLS
                    and (tool.get("annotations") or {}).get("readOnlyHint") is True
                ]
            output(result)
        except Exception:
            if expects_result:
                output({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32000, "message": "Smart Home MCP is unavailable"}})


if __name__ == "__main__":
    try:
        relay()
    except Exception:
        print("Smart Home MCP could not load its private Mac connection", file=sys.stderr)
        sys.exit(1)
