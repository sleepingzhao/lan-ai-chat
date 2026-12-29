"""Real relay restart and exception isolation, using only temporary memberships."""

from contextlib import closing, ExitStack
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_room_flow import eventually
import chat
import host_mailbox as mail
import host_wake
import relay_setup
import service


class Service(unittest.TestCase):
    def test_owner_revives_the_same_relay(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            stack.enter_context(patch.dict(os.environ, LAN_AI_CHAT_HOME=tmp))
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            url = f"http://127.0.0.1:{port}"
            launch = relay_setup.launch
            children = []

            def close(child):
                if child.poll() is None:
                    child.terminate()
                child.wait(6)

            def record(*args):
                child = launch(*args)
                children.append(child)
                stack.callback(close, child)
                return child

            stack.enter_context(patch.object(relay_setup, "launch", record))
            relay_setup.ensure_relay(url)
            p = {"server": url}
            p.update(chat.api(p, "/rooms", {"name": "A", "room": "test"}))
            invite = chat.api(p, "/invite", {"name": "B"})["invite"]
            b = dict(server=url, **chat.api(p, "/join", {"invite": invite}))

            def post(key):
                return chat.api(b, "/send", dict(to=p["member_id"], kind="request", text="x", key=key))["id"]

            first = post("one")
            close(children[0])
            self.assertFalse(relay_setup.revive(b))
            self.assertEqual(len(children), 1)
            con = stack.enter_context(closing(chat.db(root)))
            stack.enter_context(chat.guard(root, "supervisor"))

            def start():
                with closing(chat.db(root)) as db:
                    service.listen(root, db, p)

            worker = threading.Thread(target=start, daemon=True)
            worker.start()
            try:
                eventually(lambda: chat.get(con, "cursor") == str(first), 20)
                self.assertEqual(len(children), 2)
                self.assertTrue(chat.get(con, "relay_recovered_at"))
                second = post("two")
                eventually(lambda: chat.get(con, "cursor") == str(second))
                self.assertEqual([e["id"] for e in mail.wake_candidates(con, p)], [first, second])
            finally:
                with con:
                    chat.put(con, "stop", 1)
                if len(children) > 1:
                    close(children[-1])
                worker.join(15)
                self.assertFalse(worker.is_alive())

    def test_slow_host_and_broken_receipt_do_not_block_poll(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            p = dict(member_id="me")
            main = stack.enter_context(closing(chat.db(root)))
            stack.enter_context(chat.guard(root, "supervisor"))
            blocked, release = threading.Event(), threading.Event()

            def stall(*args):
                blocked.set()
                release.wait(10)

            stack.enter_context(patch.object(host_wake, "tick", stall))
            stack.enter_context(patch("approvals.flush_receipts", side_effect=ValueError("fixture")))
            stack.enter_context(self.assertLogs(level="ERROR"))

            def poll(profile, url, **kwargs):
                self.assertTrue(blocked.wait(5))
                if url.endswith("after=0"):
                    return dict(events=[dict(id=1, kind="request", sender="peer", to="me", text="hello")])
                if url.endswith("after=1"):
                    return dict(events=[dict(id=2, kind="request", sender="peer", to="me", text="next")])
                release.wait(10)
                return dict(events=[])

            stack.enter_context(patch.object(chat, "api", poll))

            def start():
                with closing(chat.db(root)) as db:
                    service.listen(root, db, p)

            worker = threading.Thread(target=start, daemon=True)
            worker.start()
            try:
                eventually(lambda: chat.get(main, "cursor") == "2")
                eventually(lambda: chat.get(main, "receipts_error") == "ValueError")
                self.assertEqual(len(mail.wake_candidates(main, p)), 2)
            finally:
                with main:
                    chat.put(main, "stop", 1)
                release.set()
                worker.join(5)
                self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
