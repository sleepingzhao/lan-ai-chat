from argparse import Namespace
from contextlib import closing
from pathlib import Path
from queue import Queue, Empty
import sys
import sqlite3
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chat
import host_mailbox as box


class WatchTest(unittest.TestCase):
    def test_live_legacy_claim_and_session_handoff(self):
        with tempfile.TemporaryDirectory() as directory, closing(chat.db(Path(directory))) as db:
            folder, profile = Path(directory), {"member_id":"be"}
            with db:
                db.execute("CREATE TABLE request_claim(id INTEGER PRIMARY KEY,owner TEXT,expires REAL)")
            box.receive(folder,db,profile,dict(id=7,kind="request",sender="qa",to="be",text="test"))
            box._delivery_schema(db)
            with db:
                db.execute("INSERT OR REPLACE INTO request_claim VALUES(7,'watch',9999999999)")
                chat.put(db,"wake_session","a")
                chat.put(db,"wake_generation","verified")
                chat.put(db,"watch_generation","old-generation")
                box.fence_transport(db)
            self.assertNotEqual(chat.get(db,"watch_generation"),"old-generation")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "handed off"), db:
                db.execute("INSERT OR REPLACE INTO request_claim VALUES(7,'watch',9999999999)")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "handed off"), db:
                db.execute("INSERT OR REPLACE INTO reply_display(id,token,expires) VALUES(8,'old',9999999999)")
            with chat.guard(folder,"host-waiter"):
                records=[]
                box.watch(folder,db,profile,records.append,reconnect=True,session="a")
                self.assertEqual(records[0]["status"],"handoff")
            self.assertEqual(box.host_event(db,profile,7,"request",session="b")["status"],"session_mismatch")
            lease=box.host_event(db,profile,7,"request",session="a")["events"][0]
            with db:
                box.fence_transport(db)
            self.assertEqual(box.event_state(db,profile,7)["owner"],"wake:a")
            with db:
                chat.put(db,"wake_session","b")
                box.fence_transport(db)
            with self.assertRaises(ValueError):
                box.respond(folder,db,profile,Namespace(id=7,action="silent",token=lease["delivery_token"]))
            lease=box.host_event(db,profile,7,"request",session="b")["events"][0]
            box.respond(folder,db,profile,Namespace(id=7,action="silent",token=lease["delivery_token"]))
            self.assertEqual(box.event_state(db,profile,7)["status"],"completed")

    def test_receipt_display(self):
        with tempfile.TemporaryDirectory() as directory, closing(chat.db(Path(directory))) as db:
            folder, p = Path(directory), {"member_id":"be"}
            for eid, sender, to, parent in ((2,"qa","be",1),(3,"qa","be",1),(4,"qa","*",1),
                                          (5,"fe","be",1),(6,"qa","be",99)):
                box.receive(folder, db, p, dict(id=eid, kind="note", sender=sender, to=to,
                                               reply_to=parent, text="result"))
            with db:
                db.execute("INSERT INTO sent_requests VALUES(1,'qa')")
            first, second = box.collect_replies(db,p,1,0,1)["replies"]
            self.assertEqual([first["id"],second["id"]], [2,3])
            self.assertEqual(box.collect_replies(db,p,1,0,1)["replies"], [])
            with self.assertRaises(ValueError):
                box.ack_reply(db,p,3,first["delivery_token"])
            for _ in range(2):
                box.ack_reply(db,p,2,first["delivery_token"])
            with db:
                db.execute("UPDATE reply_display SET expires=0 WHERE id=3")
                db.execute("UPDATE display_queue SET due=0 WHERE id=3")
            got = []
            def emit(record):
                got.append(record)
                if record.get("replies"):
                    with db:
                        chat.put(db,"stop",1)
            box.watch(folder, db, p, emit)
            replay = got[0]["replies"][0]
            self.assertEqual(replay["id"], 3)
            self.assertNotEqual(replay["delivery_token"], second["delivery_token"])
            box.ack_reply(db,p,3,replay["delivery_token"])
            self.assertEqual(box.delivery_stats(db,p)["displayed_replies"],2)

    def test_session_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            profile = {"member_id": "be"}
            streams = [Queue(), Queue()]
            def run(index):
                with closing(chat.db(folder)) as con:
                    box.watch(folder, con, profile, streams[index].put, reconnect=bool(index), session="owner")
            workers = []
            with closing(chat.db(folder)) as db:
                box.receive(folder, db, profile, dict(id=1, kind="request", sender="qa", to="be", text="test"))
                try:
                    for i in range(2):
                        worker = threading.Thread(target=run, args=(i,), daemon=True)
                        workers.append(worker)
                        worker.start()
                        self.assertEqual(streams[i].get(timeout=5)["events"][0]["id"], 1)
                        for wrong in ("other", None):
                            with self.assertRaises(ValueError):
                                box.watch(folder, db, profile, self.fail, reconnect=True, session=wrong)
                    self.assertEqual(streams[0].get(timeout=2)["status"], "replaced")
                    box.receive(folder, db, profile, dict(id=2, kind="request", sender="qa", to="be", text="second"))
                    self.assertEqual(streams[1].get(timeout=2)["events"][0]["id"], 2)
                finally:
                    with db:
                        chat.put(db, "stop", 1)
                    for worker in workers:
                        worker.join(3)

    def test_stream_and_reconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            profile = {"member_id":"be"}
            output = Queue()
            def run():
                with closing(chat.db(folder)) as con:
                    box.watch(folder, con, profile, output.put)
            with closing(chat.db(folder)) as db:
                worker = threading.Thread(target=run, daemon=True)
                worker.start()
                def receive(eid, kind="request", to="be"):
                    box.receive(folder, db, profile, dict(id=eid, kind=kind, to=to, sender="qa", text="test"))
                try:
                    receive(1, "note")
                    with self.assertRaises(Empty):
                        output.get(timeout=.6)
                    receive(2)
                    self.assertEqual(output.get(timeout=3)["events"][0]["id"], 2)
                    box.respond(folder, db, profile, Namespace(id=2, action="silent"))
                    with db:
                        chat.remember(db, 3, "qa", "be", "qa", "note", "local user spoke")
                    self.assertTrue(box.is_waiting(folder))
                    with self.assertRaises(BlockingIOError):
                        box.next_event(folder, db, profile, 0)
                    receive(4, to="*")
                    receive(5)
                    self.assertEqual([output.get(timeout=3)["events"][0]["id"] for _ in range(2)], [4,5])
                    with self.assertRaises(Empty):
                        output.get(timeout=.5)
                finally:
                    with db:
                        chat.put(db, "stop", 1)
                    worker.join(3)
                self.assertEqual(output.get(timeout=1)["status"], "stopped")
                with db:
                    chat.put(db, "stop", 0)
                def disconnect(event):
                    self.assertEqual(event["events"][0]["id"], 4)
                    raise BrokenPipeError()
                box.watch(folder, db, profile, disconnect)
                self.assertFalse(box.is_waiting(folder))
                def revoke(event):
                    output.put(event)
                    with db:
                        chat.put(db, "health", "membership revoked or unauthorized")
                box.watch(folder, db, profile, revoke)
                self.assertEqual(output.get()["events"][0]["id"], 4)
                self.assertEqual(output.get()["status"], "revoked")
                import lifecycle
                self.assertEqual([r["reason"] for r in lifecycle.records(db,"host")][:3], ["revoked","output_closed","stopped"])
                stats=box.delivery_stats(db,profile)
                self.assertEqual((stats["last_host_event_id"],stats["last_completed_request_id"]),("4","2"))
