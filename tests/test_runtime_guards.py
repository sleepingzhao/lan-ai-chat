from argparse import Namespace
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chat
import codex_queue
import host_mailbox as box
import host_wake
import service


class Guards(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.con = chat.db(self.folder)
        self.addCleanup(self.con.close)
        self.p = dict(room_id="c" * 24, member_id="backend", workspace=str(self.folder))
        self.session = str(uuid.uuid4())
        self.endpoint = "ws://127.0.0.1:12345"
        verifier = patch.object(host_wake, "verify_target")
        self.verify = verifier.start()
        self.addCleanup(verifier.stop)

    def receive(self, eid, **extra):
        record = dict(id=eid, to="backend", sender="tester", kind="request", text="test")
        box.receive(self.folder, self.con, self.p, {**record, **extra})

    def test_stale_ws_uses_same_local_thread(self):
        host_wake.configure(self.con, self.session, self.endpoint)
        self.receive(10)
        before = box.host_event(self.con, self.p, 10, "request")["events"][0]
        self.verify.side_effect = [ConnectionError(), None]
        with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())):
            self.assertTrue(host_wake.automatic(self.con, current=True, force=True))
        self.assertEqual(host_wake.binding(self.con), (self.session, codex_queue.LOCAL))
        self.assertEqual(self.verify.call_args.args, (codex_queue.LOCAL, self.session))
        self.assertEqual(box.event_state(self.con, self.p, 10)["status"], "leased")
        box.respond(
            self.folder, self.con, self.p, Namespace(id=10, action="silent", token=before["delivery_token"])
        )

    def test_active_target_unavailable_and_later_recovers(self):
        host_wake.configure(self.con, self.session, self.endpoint)
        self.verify.side_effect = ConnectionError()
        self.assertFalse(host_wake.automatic(self.con, force=True))
        link = host_wake.status(self.con)
        self.assertEqual(link["binding_state"], "degraded")
        self.assertFalse(link["verified"])
        self.assertEqual(link["session"], self.session)
        self.verify.side_effect = None
        self.assertTrue(host_wake.automatic(self.con, force=True))
        self.assertTrue(host_wake.status(self.con)["verified"])

    def test_foreground_cannot_steal_live_or_other_session(self):
        host_wake.configure(self.con, self.session, self.endpoint)
        self.assertTrue(host_wake.reconnect(self.con, self.session, None))
        self.verify.side_effect = ConnectionError()
        self.assertFalse(host_wake.reconnect(self.con, str(uuid.uuid4()), None))
        self.assertEqual(box.bound_session(self.con), self.session)
        self.assertFalse(host_wake.reconnect(self.con, self.session, None))
        self.assertFalse(box.bound_session(self.con))
        self.receive(3)
        self.assertTrue(box._take_request(self.con, self.p, 3, "watch"))
        self.verify.side_effect = None
        self.assertTrue(host_wake.automatic(self.con, force=True))
        self.assertEqual(box.host_event(self.con, self.p, 3, "request")["status"], "delivered")

    def test_no_endpoint_first_turn_is_not_persisted_yet(self):
        self.verify.side_effect = codex_queue.NotLoaded()
        with patch.dict(os.environ, CODEX_THREAD_ID=self.session, LAN_AI_CHAT_CODEX_ENDPOINT=""):
            self.assertFalse(host_wake.automatic(self.con, current=True))
        self.assertEqual(chat.get(self.con, "wake_candidate"), self.session)
        self.assertFalse(box.bound_session(self.con))
        self.verify.side_effect = None
        self.assertTrue(host_wake.automatic(self.con, force=True))
        self.assertEqual(box.bound_session(self.con), self.session)
        with self.con:
            chat.put(self.con, "stop", 1)
        self.assertFalse(host_wake.automatic(self.con, force=True))
        self.assertEqual(service.ensure(self.folder, self.con)["listener"], "stopped")

    def test_expiry_does_not_discard_slow_work_until_taken_over(self):
        host_wake.configure(self.con, self.session, self.endpoint)
        for eid in (11, 12):
            self.receive(eid)
            token = box.host_event(self.con, self.p, eid, "request")["events"][0]["delivery_token"]
            with self.con:
                self.con.execute("UPDATE request_claim SET expires=0 WHERE id=?", (eid,))
            with patch.object(host_wake, "submit") as submit:
                host_wake.tick(self.folder, self.con, self.p)
                host_wake.tick(self.folder, self.con, self.p)
                self.assertEqual(submit.call_count, 1)
            decision = Namespace(id=eid, action="silent", token=token)
            if eid == 12:
                now = box.host_event(self.con, self.p, eid, "request")["events"][0]
                with self.assertRaises(ValueError):
                    box.respond(self.folder, self.con, self.p, decision)
                decision.token = now["delivery_token"]
            self.assertEqual(box.respond(self.folder, self.con, self.p, decision)["status"], "silent")

    def test_stop_fences_a_consumer_still_in_flight(self):
        host_wake.configure(self.con, self.session, self.endpoint)
        self.receive(13)
        row = box.host_event(self.con, self.p, 13, "request")["events"][0]
        with self.con:
            chat.put(self.con, "stop", 1)
        with self.assertRaises(ValueError), patch.object(chat, "api", side_effect=AssertionError):
            box.respond(
                self.folder,
                self.con,
                self.p,
                Namespace(id=13, action="answer", text="test", token=row["delivery_token"]),
            )
        self.assertEqual(box.host_event(self.con, self.p, 13, "request")["status"], "stopped")

    def test_clarification_chain_returns_to_the_questioner(self):
        self.receive(4, reply_to=3, step=1)
        with patch.object(chat, "api", return_value={"id": 5}) as post:
            box.respond(self.folder, self.con, self.p, Namespace(id=4, action="answer", text="details"))
            self.assertEqual(post.call_args.args[2]["kind"], "request")
        self.receive(6, kind="note", reply_to=5, step=3)
        self.assertEqual(box.wake_candidates(self.con, self.p), [dict(id=6, kind="reply")])

    def test_watch_retries_expired_lower_id_without_reconnect(self):
        self.receive(7)
        self.receive(8)
        events = []

        def emit(item):
            if not item.get("events"):
                return
            events.append(item["events"][0]["id"])
            with self.con:
                if events == [7, 8]:
                    self.con.execute("UPDATE request_claim SET expires=0 WHERE id=7")
                if len(events) >= 3:
                    chat.put(self.con, "stop", 1)

        with patch.object(box.time, "sleep", side_effect=AssertionError("expired claim skipped")):
            box.watch(self.folder, self.con, self.p, emit)
        self.assertEqual(events, [7, 8, 7])

    def test_active_turn_suppresses_an_unclaimed_retry(self):
        key = codex_queue.message_key(self.session, "event")

        def call(method, **params):
            if method == "thread/read":
                return {"thread": {"id": self.session}}
            if method == "thread/queue/list":
                return {"data": []}
            if method == "thread/turns/list":
                return {
                    "data": [
                        {
                            "id": "running",
                            "status": "inProgress",
                            "items": [{"type": "userMessage", "clientId": key}],
                        }
                    ]
                }
            self.fail("active prompt was queued twice")

        with patch.object(codex_queue, "client") as rpc:
            rpc.return_value.__enter__.return_value = call
            receipt = codex_queue.enqueue(self.session, codex_queue.LOCAL, "text", "event", retry=True)
        self.assertEqual(receipt["result"], "in_progress")

    def test_stable_key_covers_member_kind_and_thread(self):
        self.assertEqual(
            codex_queue.message_key(self.session, "same"), codex_queue.message_key(self.session, "same")
        )
        self.assertEqual(
            len(
                {
                    codex_queue.message_key(session, f"room:{name}:{kind}:9")
                    for session in (self.session, str(uuid.uuid4()))
                    for name in ("one", "two")
                    for kind in ("request", "reply")
                }
            ),
            8,
        )


if __name__ == "__main__":
    unittest.main()
