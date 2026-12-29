"""Browser and Skill share a room without sharing a membership or inbox."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import room_server
import relay_setup
import lan_address


class WebRoom(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = patch.dict(os.environ, LAN_AI_CHAT_HOME=tmp.name)
        home.start()
        self.addCleanup(home.stop)
        self.relay = room_server.Relay(Path(tmp.name) / "rooms.sqlite3")
        self.addCleanup(self.relay.db.close)
        self.relay.lan_url = "http://192.168.50.10:8765"
        self.web = self.relay.request("/rooms", {"room":"web","name":"human"}, "")
        self.ticket = self.call("invite",name="AI")["invite"]
        self.ai = self.call("join",invite=self.ticket)

    def call(self, route, user=None, **data):
        return self.relay.request("/"+route,data,(user or self.web)["token"])

    def test_registration_and_heartbeat_are_distinct(self):
        snapshot = self.call("snapshot")
        self.assertEqual([True,False],[m["online"] for m in snapshot["members"]])
        self.assertEqual(snapshot["lan_url"],self.relay.lan_url)
        self.relay.poll(self.ai["token"], {"binding":["verified"],"timeout":["0"]})
        member = self.call("snapshot")["members"][1]
        self.assertEqual((True,"skill","verified"), (member["online"],member["client"],member["binding"]))
        with patch("room_server.time.time",return_value=member["last_seen"]+26):
            self.assertFalse(self.call("snapshot")["members"][1]["online"])
        self.relay.poll(self.ai["token"],{"timeout":["0"]})
        self.assertTrue(self.call("snapshot")["members"][1]["online"])

    def test_invite_pending_then_consumed(self):
        item = self.call("invite",name="B")
        pending = self.call("snapshot")["invites"]
        self.assertEqual([{"name":"B","expires":item["expires_at"]}],pending)
        self.assertFalse(self.call("snapshot",self.ai)["invites"])
        self.call("join",invite=item["invite"])
        self.assertFalse(self.call("snapshot")["invites"])
        with self.assertRaises(room_server.Problem):
            self.call("join",invite=item["invite"])

    def test_history_filter_and_reply(self):
        self.call("send",kind="note",text="before",key="a",to="*")
        other = self.call("join",invite=self.call("invite",name="B")["invite"])
        msg = self.call("send",kind="request",text="hello",key="b",to=self.ai["member_id"])
        self.call("send",self.ai,kind="note",text="answer",key="c",reply_to=msg["id"],to=self.web["member_id"])
        self.call("send",kind="note",text="public",key="d",to="*")
        events = self.call("snapshot")["events"]
        self.assertEqual(msg["id"], events[2]["reply_to"])
        self.assertEqual(["public"], [e["text"] for e in self.call("snapshot",other)["events"]])
        self.call("kick",member_id=other["member_id"])
        with self.assertRaises(room_server.Problem):
            self.call("snapshot",other)

    def test_pagination(self):
        for i in range(65):
            self.call("send",kind="note",text=str(i),key=str(i),to="*")
        last = self.call("snapshot")
        self.assertTrue(last["more"])
        earlier = self.call("snapshot",before=last["events"][0]["id"])
        self.assertFalse(earlier["more"])
        self.assertEqual(list(range(65)),[int(e["text"]) for e in earlier["events"]+last["events"]])

    def test_same_host_and_recovery(self):
        ticket=self.call("invite",name="local")["invite"]
        with patch.object(relay_setup,"local_ipv4",return_value="192.168.50.10"):
            self.assertTrue(relay_setup.local_invitation(self.relay.lan_url,ticket))
            self.assertFalse(relay_setup.local_invitation(self.relay.lan_url,self.ticket))
        with patch.object(relay_setup,"ensure_relay") as launch:
            identity=dict(self.ai,server=relay_setup.DEFAULT_SERVER)
            self.assertTrue(relay_setup.revive(identity))
            self.assertFalse(relay_setup.revive(dict(identity,token="invalid")))
            launch.assert_called_once_with(relay_setup.DEFAULT_SERVER)

    def test_lan_filter(self):
        self.assertTrue(lan_address.private("192.168.50.10"))
        for address in ["198.18.0.1","169.254.1.2","127.0.0.1","0.0.0.0","203.0.113.12"]:
            self.assertFalse(lan_address.private(address))
