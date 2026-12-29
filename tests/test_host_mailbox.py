from argparse import Namespace
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import host_mailbox as box
import chat


class Mailbox(unittest.TestCase):
    def test_indefinite_wait_exclusive_and_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            p = {"member_id": "be"}
            received = []
            def wait():
                with closing(chat.db(folder)) as db:
                    received.append(box.next_event(folder, db, p, -1))
            with closing(chat.db(folder)) as db:
                worker = threading.Thread(target=wait, daemon=True)
                worker.start()
                try:
                    deadline = time.monotonic() + 3
                    while not box.is_waiting(folder) and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(box.is_waiting(folder))
                    with self.assertRaises(BlockingIOError):
                        box.next_event(folder, db, p, 0)
                    box.receive(folder, db, p, dict(id=4, to="*", sender="qa", kind="note", text="notice"))
                    worker.join(.5)
                    self.assertTrue(worker.is_alive())
                    box.receive(folder, db, p, dict(id=5, to="be", sender="qa", kind="request", text="question"))
                    worker.join(3)
                    self.assertEqual(received[0]["events"][0]["id"], 5)
                    with db:
                        chat.put(db, "health", "membership revoked or unauthorized")
                    self.assertEqual(box.next_event(folder, db, p, -1), {"events": [], "status": "revoked"})
                finally:
                    with db:
                        chat.put(db, "stop", 1)
                    worker.join(3)
                self.assertEqual(box.next_event(folder, db, p, -1), {"events": [], "status": "stopped"})
                self.assertFalse(box.is_waiting(folder))

    def test_filter_retry_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            p = {"member_id": "be", "workspace": directory}
            with closing(chat.db(folder)) as db:
                def receive(i, to, kind, sender="qa"):
                    box.receive(folder, db, p, dict(id=i, to=to, kind=kind, sender=sender, text="question"))
                receive(1, "be", "note")
                receive(2, "fe", "request")
                receive(3, "*", "request", "be")
                self.assertEqual(box.next_event(folder, db, p, 0)["events"], [])
                receive(4, "*", "request")
                receive(4, "*", "request")
                self.assertEqual(box.next_event(folder, db, p, 0)["events"][0]["id"], 4)
                args = Namespace(id=4, action="answer", text="answer")
                with patch.object(chat, "api", side_effect=OSError()):
                    self.assertEqual(box.respond(folder, db, p, args)["status"], "host outbox")
                with patch.object(chat, "api", return_value={"id": 5}) as api:
                    self.assertEqual(box.respond(folder, db, p, args)["status"], "answer")
                    box.respond(folder, db, p, args)
                    self.assertEqual(api.call_count, 1)
                    self.assertEqual(api.call_args.args[2]["to"], "qa")
                with self.assertRaises(ValueError):
                    box.respond(folder, db, p, Namespace(id=4, action="silent"))
                receive(6, "be", "request")
                with patch.object(chat, "api", return_value={"id": 7}):
                    result = box.respond(folder, db, p, Namespace(id=6, action="write", path="demo", content="new"))
                self.assertIn("approval_id", result)
                self.assertFalse((folder / "demo").exists())
                self.assertEqual(box.next_event(folder, db, p, 0)["events"], [])
