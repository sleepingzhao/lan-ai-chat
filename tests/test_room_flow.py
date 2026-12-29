"""End-to-end room exercise with real listeners and deterministic host Agent decisions."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import ThreadingHTTPServer

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import chat
import room_server


def eventually(check, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.1)
    raise AssertionError("Timed out waiting for " + str(check))


class Flow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.root = Path(temp.name)
        self.addCleanup(temp.cleanup)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), room_server.Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.server.relay = room_server.Relay(str(self.root / "rooms.sqlite"))
        self.addCleanup(self.server.relay.db.close)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.profiles = {}
        self.addCleanup(self.stop_listeners)
        for who in ("tester", "frontend", "backend"):
            (self.root / who / "workspace").mkdir(parents=True)

    def cli(self, who, *args, wait=True):
        home = self.root / who
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONUTF8":"1",
               "LAN_AI_CHAT_HOME": str(home / "state"), "LAN_AI_CHAT_SERVER": self.url,
               "LAN_CHAT_APPROVAL_UI": "terminal", "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("CODEX_THREAD_ID", None)
        env.pop("LAN_AI_CHAT_CODEX_ENDPOINT", None)
        if hasattr(self, "client_env"):
            env = self.client_env(who, env)
        cmd = [sys.executable, "-B", str(SCRIPTS / "chat.py"), *args]
        p = subprocess.Popen(cmd, cwd=home / "workspace", env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if not wait:
            return p
        return self.read(p)

    def read(self, p):
        try:
            out, err = p.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
        self.assertEqual(p.returncode, 0, err.decode("utf-8", errors="replace"))
        return json.loads(out)

    def stop_listeners(self):
        for who in self.profiles:
            self.cli(who, "stop")
        # End active server polls immediately on teardown, so the tested host-stop
        # path can finish without sleeping an extra entire idle poll interval.
        relay = self.server.relay
        with relay.changed, relay.db:
            relay.db.execute("UPDATE members SET active=0")
            relay.changed.notify_all()
        eventually(lambda: all(not chat.running(path) and not chat.running(path,"supervisor")
                               for path in self.profiles.values()))

    def register(self, who, *args):
        result = self.cli(who, *args)
        entries = self.cli(who, "rooms")
        self.assertEqual(len(entries), 1)
        profile_dir = Path(entries[0]["profile"])
        self.profiles[who] = profile_dir
        self.assertTrue(self.cli(who, "status")["running"])
        config = json.loads((profile_dir / "profile.json").read_text(encoding="utf-8"))
        self.assertFalse(config.get("model_url"))
        self.assertEqual(config["workspace"], str(self.root / who / "workspace"))
        self.assertEqual(result["room_id"], entries[0]["room_id"])
        return result

    def send(self, to, text, kind="request"):
        return self.cli("tester", "send", "--to", to, "--text", text, "--kind", kind)["id"]

    def next(self, who):
        return self.cli(who, "next", "--wait", "0")["events"]

    def await_event(self, who, eid):
        events = self.cli(who, "next", "--wait", "5")["events"]
        self.assertEqual([entry["id"] for entry in events], [eid])

    def respond(self, who, eid, action, *args):
        return self.cli(who, "respond", str(eid), "--action", action, *args)

    def test_three_members(self):
        self.register("tester", "create", "--room", "release", "--name", "tester")
        for who in ("frontend", "backend"):
            invite = self.cli("tester", "invite", "--name", who)["join_text"]
            result = self.register(who, "join", "--invite", invite)
            replay = self.cli(who, "join", "--invite", invite)
            self.assertEqual(replay["member_id"], result["member_id"])
            self.assertEqual(len(self.cli(who, "rooms")), 1)
        self.assertEqual(len(self.cli("tester", "members")["members"]), 3)

        waiting = self.cli("frontend", "next", "--wait", "9", wait=False)
        try:
            eventually(lambda: self.cli("frontend", "status")["host_waiting"])
            note = self.send("*", "Status recorded", "note")
            for who in ("backend", "frontend"):
                eventually(lambda: any(m["id"] == note for m in self.cli(who, "inbox")))
            self.assertIsNone(waiting.poll())
            self.assertEqual(self.next("backend"), [])
            eid = self.send("*", "Each role, propose one regression test.")
            self.assertEqual(self.read(waiting)["events"][0]["id"], eid)
        finally:
            if waiting.poll() is None:
                waiting.kill()
                waiting.communicate()
        self.await_event("backend", eid)
        for who in ("frontend", "backend"):
            self.respond(who, eid, "answer", "--text", who + " regression test")
        eventually(lambda: len([m for m in self.cli("tester", "inbox") if m["reply_to"] == eid]) == 2)
        self.assertEqual(self.next("tester"), [])

        direct = self.send("backend", "Which API should we test?")
        self.await_event("backend", direct)
        self.assertEqual(self.next("frontend"), [])
        self.respond("backend", direct, "answer", "--text", "Login API")
        self.assertFalse(any(m["id"] == direct for m in self.cli("frontend", "inbox")))

        fixture = self.root / "backend" / "workspace" / "demo.txt"
        fixture.write_text("original")
        for decision in ("deny", "approve"):
            eid = self.send("backend", "Please delete demo.txt.")
            self.await_event("backend", eid)
            result = self.respond("backend", eid, "delete", "--path", "demo.txt")
            ticket = result["approval_id"]
            preview = self.cli("backend", "preview", ticket)
            self.assertEqual(preview["path"], "demo.txt")
            self.assertEqual(fixture.read_text(), "original")
            self.cli("backend", "confirm", ticket, "--code", preview["code"], "--decision", decision)
            self.assertEqual(fixture.exists(), decision == "deny")
        self.cli("tester", "kick", "--member", "frontend")
        eventually(lambda: not self.cli("frontend", "status")["running"])
        kicked = json.loads((self.profiles["frontend"] / "profile.json").read_text(encoding="utf-8"))
        with self.assertRaises(urllib.error.HTTPError) as denied:
            chat.api(kicked, "/poll?after=0&timeout=0")
        self.assertIn(denied.exception.code, (401,403))

    def test_persistent_watch_allows_user_to_speak(self):
        self.register("tester", "create", "--room", "investigation", "--name", "tester")
        for name in ("backend", "frontend"):
            invite = self.cli("tester", "invite", "--name", name)["join_text"]
            self.register(name, "join", "--invite", invite)

        backend_workspace = self.root / "backend" / "workspace"
        log = backend_workspace / "service.log"
        log.write_text("error: pool timeout after 17s", encoding="utf-8")
        watch = self.cli("backend", "watch", wait=False)
        lines = queue.Queue()

        def read_events():
            for line in watch.stdout:
                lines.put(json.loads(line))
            lines.put(None)

        reader = threading.Thread(target=read_events, daemon=True)
        reader.start()
        def cleanup():
            if watch.poll() is None:
                watch.kill()
            watch.wait(timeout=5)
            reader.join(timeout=3)
            watch.stdout.close()
            watch.stderr.close()
        self.addCleanup(cleanup)
        eventually(lambda: self.cli("backend", "status")["host_waiting"])
        unrelated = self.send("frontend", "Check rendering")
        self.await_event("frontend", unrelated)
        self.respond("frontend", unrelated, "silent")
        note = self.send("*", "Starting investigation", "note")
        eventually(lambda: any(m["id"] == note for m in self.cli("backend", "inbox")))
        first = self.send("backend", "Read service.log and report the timeout.")
        self.assertEqual([m["id"] for m in lines.get(timeout=8)["events"]], [first])

        outgoing = self.cli("backend", "send", "--to", "frontend", "--text", "Check the client timeout")["id"]
        self.await_event("frontend", outgoing)
        self.respond("frontend", outgoing, "answer", "--text", "Client timeout is 20s")
        displayed = lines.get(timeout=8)["replies"][0]
        self.assertEqual((displayed["reply_to"],displayed["text"]), (outgoing,"Client timeout is 20s"))
        self.cli("backend","ack",str(displayed["id"]),"--token",displayed["delivery_token"])
        self.assertTrue(self.cli("backend", "status")["host_waiting"])
        result = self.respond("backend", first, "answer", "--text", log.read_text(encoding="utf-8"))
        self.assertNotIn("approval_id", result)
        self.assertFalse((self.profiles["backend"] / "approvals.sqlite").exists())
        reply = self.cli("tester", "replies", str(first), "--wait", "5")
        self.assertEqual(reply["replies"][0]["text"], log.read_text(encoding="utf-8"))

        second = self.send("backend", "Please delete service.log.")
        self.assertEqual([m["id"] for m in lines.get(timeout=8)["events"]], [second])
        self.assertIsNone(watch.poll())
        ticket = self.respond("backend", second, "delete", "--path", "service.log")["approval_id"]
        preview = self.cli("backend", "preview", ticket)
        self.assertTrue(log.is_file())
        self.cli("backend", "confirm", ticket, "--code", preview["code"], "--decision", "approve")
        self.assertFalse(log.exists())
        self.cli("backend", "stop")
        self.assertEqual(watch.wait(timeout=6), 0)


if __name__ == "__main__":
    unittest.main()
