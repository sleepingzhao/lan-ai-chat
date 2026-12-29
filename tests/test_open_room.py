"""Use a clean, loopback-only real app-server. No turn is started."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import open_room


class DiscoverRoom(unittest.TestCase):
    def test_isolated_server(self):
        cli = shutil.which("codex.exe" if os.name == "nt" else "codex")
        if not cli:
            self.skipTest("Codex CLI unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "home"
            state.mkdir()
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            endpoint = f"ws://127.0.0.1:{port}"
            env = {k:v for k,v in os.environ.items() if not k.startswith(("CODEX_", "OPENAI_"))}
            env.update(CODEX_HOME=str(state), GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
            server = subprocess.Popen([cli,"--disable","plugins","app-server","--listen",endpoint], env=env, cwd=root,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic()+12
                while True:
                    try:
                        ws = open_room.connect(endpoint)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.1)
                try:
                    open_room.rpc(ws,1,"initialize",{"clientInfo":{"name":"smoke","version":"1"},
                                                     "capabilities":{"experimentalApi":True}})
                    client = Mock()
                    client.poll.return_value = None
                    no_threads = open_room.rpc(ws,2,"thread/loaded/list",{})
                    self.assertEqual(no_threads["data"], [])
                    params = {"cwd":str(root),"sandbox":"read-only","approvalPolicy":"never"}
                    thread_id = open_room.rpc(ws,3,"thread/start",params)["thread"]["id"]
                    self.assertEqual(str(open_room.discover_thread(ws,client)),thread_id)
                    open_room.rpc(ws,4,"thread/start",params)
                    with self.assertRaises((RuntimeError,ValueError)):
                        open_room.discover_thread(ws,client)
                finally:
                    ws.close()
            finally:
                server.terminate()
                server.wait(timeout=8)
