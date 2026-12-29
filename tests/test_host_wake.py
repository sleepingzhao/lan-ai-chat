import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import chat
import host_mailbox
import host_wake


class HostWake(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.con = chat.db(self.folder)
        self.addCleanup(self.con.close)
        verifier = patch.object(host_wake,"verify_target")
        self.verify = verifier.start()
        self.addCleanup(verifier.stop)
        self.session = str(uuid.uuid4())
        self.p = dict(room_id="a"*24,member_id="owner")
        self.bind = lambda:host_wake.configure(self.con,self.session,"ws://127.0.0.1:8766")
        self.tick = lambda:host_wake.tick(self.folder,self.con,self.p)

    def receive(self, kind):
        host_mailbox.receive(self.folder,self.con,self.p,
                             dict(id=4,text="never forward me",sender="peer",to="owner",kind=kind))

    def test_unbound_and_notification(self):
        self.receive("note")
        with patch.object(host_wake,"submit") as send:
            self.tick()
            self.bind()
            self.tick()
            send.assert_not_called()
        with self.assertRaises(ValueError):
            host_wake.configure(self.con,self.session,"ws://192.168.1.1:9000")

    def test_one_reminder_for_request(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit") as send:
            self.tick()
            self.tick()
            send.assert_called_once_with(self.session,"ws://127.0.0.1:8766","a"*24,4,"request","owner")
        self.assertEqual(host_wake.status(self.con)["last_delivery"]["stage"],"queued")

    def test_recovery_is_bounded(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit",side_effect=FileNotFoundError()) as send:
            for _ in range(5):
                self.tick()
                self.tick()
                with self.con:
                    self.con.execute("UPDATE wake_jobs SET due=0")
                    chat.put(self.con,"wake_retry_after",0)
            self.assertEqual(send.call_count,5)

    def test_queued_but_unclaimed_retried_and_claim_suppresses(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit") as send, patch.object(host_mailbox,"is_waiting",return_value=True):
            self.tick()
            self.con.execute("UPDATE wake_jobs SET due=0")
            self.con.commit()
            self.tick()
            self.assertEqual(send.call_count,2)
            host_mailbox.host_event(self.con,self.p,4,"request")
            self.con.execute("UPDATE wake_jobs SET due=0")
            self.con.commit()
            self.tick()
            self.assertEqual(send.call_count,2)

    def test_backlog_can_wake_the_33rd_item(self):
        self.bind()
        for eid in range(1,35):
            host_mailbox.receive(self.folder,self.con,self.p,
                dict(id=eid,text="ignored",sender="peer",to="owner",kind="request"))
        with patch.object(host_wake,"submit") as send:
            for _ in range(34):
                self.tick()
        self.assertEqual([c.args[3] for c in send.call_args_list],list(range(1,35)))

    def test_failed_handoff_preserves_binding(self):
        self.bind()
        old = chat.get(self.con,"watch_generation")
        self.verify.side_effect = ValueError("thread not loaded")
        with self.assertRaises(ValueError):
            host_wake.configure(self.con,str(uuid.uuid4()),"ws://127.0.0.1:8767")
        self.assertEqual(chat.get(self.con,"watch_generation"),old)
        self.assertEqual(chat.get(self.con,"wake_session"),self.session)

    def test_binding_probe_is_session_scoped_and_single_use(self):
        import os
        import json
        endpoint = "ws://127.0.0.1:8766"
        with patch.dict(os.environ, CODEX_THREAD_ID=self.session), patch.object(host_wake, "queue_message") as queue:
            host_wake.request_probe(self.con, self.session, endpoint, self.p)
            nonce = json.loads(chat.get(self.con, "wake_probe"))["nonce"]
            self.assertIn(nonce, queue.call_args.args[2])
            self.assertFalse(host_wake.status(self.con)["verified"])
            with self.assertRaises(ValueError):
                host_wake.confirm_probe(self.con, "wrong")
            with patch.dict(os.environ, CODEX_THREAD_ID=str(uuid.uuid4())), self.assertRaises(ValueError):
                host_wake.confirm_probe(self.con, nonce)
            host_wake.confirm_probe(self.con, nonce)
            self.assertTrue(host_wake.status(self.con)["verified"])
            with self.assertRaises(ValueError):
                host_wake.confirm_probe(self.con, nonce)

    def test_stop_and_short_lease(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit") as send:
            self.tick()
            current = host_wake.event_status(self.con,4,"request")
            self.assertLessEqual(current["next_attempt_at"]-host_wake.time.time(),host_wake.REMINDER_LEASE)
            with self.con:
                self.con.execute("UPDATE wake_jobs SET due=0")
                chat.put(self.con,"stop",1)
            self.tick()
            self.assertEqual(send.call_count,1)

    def test_old_sql_writer_survives_migration(self):
        self.bind()
        self.receive("request")
        with self.con:
            chat.put(self.con,"wake_schema","1")
            self.con.execute("INSERT OR REPLACE INTO wake_jobs VALUES(?,?,?,?,?,?)",
                             (self.session,4,"request",5,"queued",host_wake.time.time()+21600))
        self.tick()
        self.assertLessEqual(host_wake.event_status(self.con,4,"request")["next_attempt_at"],
                             host_wake.time.time()+host_wake.REMINDER_LEASE)
        with self.con:
            self.con.execute("INSERT OR REPLACE INTO wake_jobs VALUES(?,?,?,?,?,?)",
                             (self.session,4,"request",6,"queued",0))

    def test_handoff_preserves_claim_and_retries_on_expiry(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit") as send:
            self.tick()
            host_mailbox.host_event(self.con,self.p,4,"request")
            old = chat.get(self.con,"watch_generation")
            self.bind()
            self.assertNotEqual(chat.get(self.con,"watch_generation"),old)
            self.tick()
            self.assertEqual(send.call_count,1)
            with self.con:
                self.con.execute("UPDATE request_claim SET expires=?", (host_wake.time.time()-.01,))
            self.tick()
            self.tick()
            self.assertEqual(send.call_count,2)

    def test_stale_submit_cannot_write_new_binding(self):
        self.bind()
        self.receive("request")
        new=str(uuid.uuid4())
        def rebind(*args):
            host_wake.configure(self.con,new,"ws://127.0.0.1:8767")
        with patch.object(host_wake,"submit",side_effect=rebind):
            self.tick()
        self.assertEqual(host_wake.status(self.con)["session"],new)
        self.assertEqual(host_wake.event_status(self.con,4,"request")["stage"],"unsubmitted")

    def test_legacy_listener_long_queue_updates_are_capped(self):
        self.bind()
        self.receive("request")
        with patch.object(host_wake,"submit"):
            self.tick()
        host_mailbox.host_event(self.con,self.p,4,"request")
        for delay in (1800,21600):
            now=host_wake.time.time()
            with self.con:
                self.con.execute("UPDATE wake_jobs SET stage='queued',due=? WHERE event=4",(now+delay,))
            due=self.con.execute("SELECT due FROM wake_jobs WHERE event=4").fetchone()[0]
            self.assertAlmostEqual(due-now,host_wake.REMINDER_LEASE,delta=.1)
        with self.con:
            self.con.execute("UPDATE wake_jobs SET stage='failed',due=? WHERE event=4",(now+900,))
        self.assertEqual(self.con.execute("SELECT due FROM wake_jobs WHERE event=4").fetchone()[0],now+900)

    def test_saved_unverified_preserves_watch_until_success(self):
        self.bind()
        with self.con:
            chat.put(self.con,"wake_generation","")
            chat.put(self.con,"wake_schema","3")
            chat.put(self.con,"watch_generation","existing-watch")
        self.receive("request")
        host_wake.event_status(self.con,4,"request")
        self.verify.reset_mock()
        self.verify.side_effect=ValueError("missing")
        self.tick()
        self.tick()
        self.assertEqual(self.verify.call_count,1)
        self.assertEqual(chat.get(self.con,"watch_generation"),"existing-watch")
        self.assertEqual(host_wake.status(self.con)["binding_state"],"saved")
        self.assertTrue(host_wake.status(self.con)["verify_error"])
        with self.con:
            chat.put(self.con,"wake_verify_after",0)
        self.verify.side_effect=None
        self.assertTrue(host_wake.upgrade_binding(self.con))
        self.assertNotEqual(chat.get(self.con,"watch_generation"),"existing-watch")
        self.assertTrue(host_wake.status(self.con)["verified"])

    def test_validation_race_preserves_concurrent_target(self):
        self.bind()
        with self.con:
            chat.put(self.con,"wake_generation","")
        other=str(uuid.uuid4())
        def changed(*args):
            with self.con:
                chat.put(self.con,"wake_session",other)
        self.verify.side_effect=changed
        self.assertFalse(host_wake.upgrade_binding(self.con))
        self.assertEqual(chat.get(self.con,"wake_session"),other)
        self.assertFalse(chat.get(self.con,"wake_generation"))
