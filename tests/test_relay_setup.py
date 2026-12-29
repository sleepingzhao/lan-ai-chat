"""Isolated checks for endpoint discovery and automatic local startup."""
import concurrent.futures
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import relay_setup as setup


class RelaySetup(unittest.TestCase):
    def test_unreachable_remote_preserves_address(self):
        with patch.object(setup, "check", return_value=False), patch.object(
            setup, "local_ipv4", return_value=None
        ), patch.object(setup, "launch") as launch:
            with self.assertRaisesRegex(RuntimeError, "192.0.2.5"):
                setup.ensure_relay("http://192.0.2.5:8765")
            launch.assert_not_called()

    def test_default_and_override(self):
        with patch.dict(setup.os.environ, {"LAN_AI_CHAT_SERVER": ""}), patch.object(setup, "check", return_value=True):
            self.assertEqual(setup.ensure_relay(), setup.DEFAULT_SERVER)
            with patch.dict(setup.os.environ, {"LAN_AI_CHAT_SERVER": "https://relay.lan"}):
                self.assertEqual(setup.ensure_relay(), "https://relay.lan")
                self.assertEqual(setup.ensure_relay("http://localhost:9010/"), "http://localhost:9010")

    def test_concurrent_start(self):
        with tempfile.TemporaryDirectory() as temp, socket.socket() as port_probe:
            port_probe.bind(("127.0.0.1", 0))
            port = port_probe.getsockname()[1]
            port_probe.close()
            url = f"http://127.0.0.1:{port}"
            processes = []
            real_launch = setup.launch

            def launch(*args):
                child = real_launch(*args)
                processes.append(child)
                return child

            try:
                with patch.object(Path, "home", return_value=Path(temp)), patch.object(setup, "launch", launch):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                        self.assertEqual(list(pool.map(setup.ensure_relay, [url]*3)), [url]*3)
                self.assertTrue(setup.check(url))
                self.assertEqual(len(processes), 1)
                self.assertTrue((Path(temp) / ".lan-ai-chat" / "rooms.sqlite3").is_file())
            finally:
                for child in processes:
                    child.terminate()
                    child.wait(10)


if __name__ == "__main__":
    unittest.main()
