from __future__ import annotations

import logging
import os
import errno
import socket
import stat
import sys
from pathlib import Path

import uvicorn

from .config import Runtime
from .server import create_app


def open_private_socket(path: Path) -> socket.socket:
    """Prebind: Uvicorn's own uds= path would chmod the socket to 0666."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o770)
    if path.exists():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise ValueError("Socket path is occupied by a non-socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            try:
                probe.connect(str(path))
            except OSError as error:
                if error.errno not in {errno.ECONNREFUSED, errno.ENOENT}:
                    raise ValueError("Socket path cannot be safely reused") from None
            else:
                raise ValueError("Gateway socket is already in use")
        path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(str(path))
        path.chmod(0o660)
        listener.listen(128)
        listener.setblocking(False)
        return listener
    except BaseException:
        listener.close()
        raise


def main() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    try:
        runtime = Runtime.from_env()
        app = create_app(runtime)
        port = int(os.getenv("SMART_HOME_MCP_PORT", "18089"))
        if not 1 <= port <= 65535:
            raise ValueError("Invalid listening port")
        uds = os.getenv("SMART_HOME_MCP_SOCKET", "")
        if uds:
            if not Path(uds).is_absolute():
                raise ValueError("Socket path must be absolute")
            # Only the gateway group and the reverse-proxy container can use the socket.
            os.umask(0o007)
            path = Path(uds)
            with open_private_socket(path) as listener:
                inode = path.stat().st_ino
                try:
                    server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False, log_level="warning"))
                    server.run(sockets=[listener])
                finally:
                    if path.exists() and path.lstat().st_ino == inode:
                        path.unlink()
        else:
            uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, proxy_headers=False, log_level="warning")
    except (ValueError, OSError):
        print("Smart-home gateway could not start: check configuration, credentials and writable runtime directories.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
