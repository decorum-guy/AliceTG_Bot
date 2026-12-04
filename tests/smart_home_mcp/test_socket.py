import socket
import stat
import tempfile
from pathlib import Path
import unittest

from smart_home_mcp.__main__ import open_private_socket


class SocketTests(unittest.TestCase):
    def test_permissions_and_live_listener_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.sock"
            with open_private_socket(path):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o660)
                inode = path.stat().st_ino
                with self.assertRaises(ValueError):
                    open_private_socket(path)
                self.assertEqual(path.stat().st_ino, inode)

    def test_regular_file_not_removed_and_stale_socket_recovered(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mcp.sock"
            path.write_text("keep", encoding="utf-8")
            with self.assertRaises(ValueError):
                open_private_socket(path)
            self.assertEqual(path.read_text(), "keep")
            path.unlink()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
                stale.bind(str(path))
            with open_private_socket(path):
                self.assertTrue(stat.S_ISSOCK(path.stat().st_mode))


if __name__ == "__main__":
    unittest.main()
