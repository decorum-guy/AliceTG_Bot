"""Container liveness only; upstream reachability is checked by home_overview."""
import os

import httpx


def main():
    uds = os.getenv("SMART_HOME_MCP_SOCKET", "")
    transport = httpx.HTTPTransport(uds=uds) if uds else httpx.HTTPTransport()
    port = os.getenv("SMART_HOME_MCP_PORT", "18089")
    with httpx.Client(transport=transport, timeout=3, trust_env=False) as client:
        result = client.get(f"http://localhost:{port}/health/live")
        result.raise_for_status()
        if result.json().get("status") != "live":
            raise SystemExit(1)


if __name__ == "__main__":
    main()
