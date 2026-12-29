"""Multi-user privacy, pairing, revocation and the supported Skill path."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import memberships
import room_server
import test_room_flow as fixtures


class Linked(unittest.TestCase):
    def setUp(self):
        self.r = room_server.Relay(":memory:")
        self.addCleanup(self.r.db.close)
        self.a = self.call(None, "rooms", room="room", name="A", client="web")
        self.b = self.join("B")
        self.c = self.join("C")
        self.x = self.bind(self.a)
        self.y = self.bind(self.b)

    def call(self, actor, route, **data):
        return self.r.request("/"+route, data, actor["token"] if actor else "")

    def join(self, name):
        inv = self.call(self.a, "invite", name=name, client="web")
        return self.call(None, "join", invite=inv["invite"], client="web")

    def bind(self, actor, name="Codex"):
        ticket = self.call(actor,"pair", name=name)["invite"]
        return self.call(None, "join", invite=ticket, client="skill")

    def history(self, actor, view="all"):
        return [m["text"] for m in self.call(actor,"snapshot",view=view)["events"]]

    def send(self, sender, target, text):
        return self.call(sender, "send", to=target["member_id"] if target else "*",
                         kind="note",key=text,text=text)

    def test_pair_is_personal_single_use_and_typed(self):
        old = self.call(self.b,"pair",name="Other")["invite"]
        new = self.call(self.b,"pair",name="Other",parent_id=self.a["member_id"])["invite"]
        self.assertFalse(self.call(self.a,"snapshot")["pairing"])
        self.assertFalse(self.call(self.a,"snapshot")["invites"])
        self.assertEqual(len(self.call(self.b,"snapshot")["pairing"]),1)
        with self.assertRaises(room_server.Problem):
            self.call(None,"join",invite=old,client="skill")
        with self.assertRaises(room_server.Problem):
            self.call(None,"join",invite=new,client="web")
        agent = self.call(None,"join",invite=new,client="skill")
        self.assertEqual(agent["parent_id"],self.b["member_id"])
        self.assertEqual(agent["name"],"B/Other")
        with self.assertRaises(room_server.Problem):
            self.call(None,"join",invite=new,client="skill")
        with self.assertRaises(room_server.Problem):
            self.call(self.y,"pair",name="sibling")
        with self.assertRaises(room_server.Problem):
            self.call(self.b,"pair",name="Other")

    def test_alice_pair_name_and_invite(self):
        web = self.call(None, "rooms", room="demo", name="Alice", client="web")
        invite = self.call(web, "pair", name="Codex")["invite"]
        phrase = f"请使用 $lan-ai-chat 绑定我的 Skill。服务地址 http://127.0.0.1:8765，绑定码 {invite}"
        self.assertEqual(memberships.invitation(phrase), (invite, "http://127.0.0.1:8765", None))
        ai = self.call(None, "join", invite=invite, client="skill")
        self.assertEqual(ai["name"], "Alice/Codex")
        self.assertEqual(ai["parent_id"], web["member_id"])

    def test_expiry_and_wrong_client(self):
        item = self.call(self.c,"pair",name="local")
        with patch("room_server.time.time",return_value=item["expires_at"]+1):
            with self.assertRaises(room_server.Problem):
                self.call(None,"join",invite=item["invite"],client="skill")
        join = self.call(self.a,"invite",name="D",client="web")
        with self.assertRaises(room_server.Problem):
            self.call(None,"join",invite=join["invite"],client="skill")
        self.call(None,"join",invite=join["invite"],client="web")

    def test_private_history_and_sibling_isolation(self):
        z=self.bind(self.b,"Claude")
        self.send(self.c,self.y,"private to AI")
        self.send(self.y,self.c,"private from AI")
        self.send(self.a,self.b,"personal")
        self.send(self.x,self.y,"agent to agent")
        self.send(z,None,"public")
        self.assertEqual(self.history(self.a),["personal","agent to agent","public"])
        self.assertEqual(self.history(self.b),["private to AI","private from AI","personal","agent to agent","public"])
        self.assertEqual(self.history(self.b,"agents"),["private to AI","private from AI","agent to agent","public"])
        self.assertEqual(self.history(self.c),["private to AI","private from AI","public"])
        self.assertEqual(self.history(self.c,"agents"),[])
        self.assertEqual(self.r.poll(z["token"],{"timeout":["0"]})["events"],[])
        with self.assertRaises(room_server.Problem):
            self.call(self.y,"snapshot")
        events=self.r.poll(self.y["token"],{"timeout":["0"]})["events"]
        self.assertEqual([e["text"] for e in events],["private to AI","agent to agent","public"])

    def test_unlink_and_rebind_do_not_replay_old_events(self):
        self.send(self.y,self.c,"kept")
        with self.assertRaises(room_server.Problem):
            self.call(self.c,"unpair",member_id=self.y["member_id"])
        self.call(self.b,"unpair",member_id=self.y["member_id"])
        with self.assertRaises(room_server.Problem):
            self.send(self.y,self.c,"rejected")
        self.send(self.c,None,"gap")
        fresh = self.bind(self.b)
        self.assertNotEqual(self.y["member_id"],fresh["member_id"])
        self.assertEqual(self.r.poll(fresh["token"],{"timeout":["0"]})["events"],[])
        self.assertEqual(self.history(self.b,"agents"),["kept"])

    def test_kick_revokes_children_and_pending_bindings(self):
        ticket=self.call(self.b,"pair",name="Other")["invite"]
        self.call(self.a,"kick",member_id=self.b["member_id"])
        with self.assertRaises(room_server.Problem):
            self.r.poll(self.y["token"],{"timeout":["0"]})
        with self.assertRaises(room_server.Problem):
            self.call(None,"join",invite=ticket,client="skill")
        self.assertEqual(self.history(self.join("B")),[])


class LinkedCLI(unittest.TestCase):
    setUp=fixtures.Flow.setUp
    cli=fixtures.Flow.cli
    read=fixtures.Flow.read
    register=fixtures.Flow.register
    stop_listeners=fixtures.Flow.stop_listeners

    def test_binding_from_real_cli_and_automatic_reply(self):
        relay=self.server.relay
        web=relay.request("/rooms",dict(room="联调",name="Alice",client="web"),"")
        invite=relay.request("/pair",dict(name="Codex"),web["token"])["invite"]
        phrase=f"请使用 $lan-ai-chat 绑定我的 Skill。服务地址 {self.url}，绑定码 {invite}"
        self.assertEqual(memberships.invitation(phrase),(invite,self.url,None))
        result=self.register("tester","join","--invite",phrase)
        repeated=self.cli("tester","join","--invite",phrase)
        self.assertEqual(result["member_id"],repeated["member_id"])
        member=relay.request("/members",{},web["token"])["members"][1]
        self.assertEqual(member["parent_id"],web["member_id"])
        self.assertEqual(member["name"],"Alice/Codex")
        msg=relay.request("/send",dict(to=member["member_id"],kind="request",key="qa",text="你好"),web["token"])
        event=self.cli("tester","next","--wait","5")["events"][0]
        self.cli("tester","respond",str(event["id"]),"--action","answer","--text","收到")
        reply=fixtures.eventually(lambda: next((e for e in relay.request("/snapshot",{"view":"agents"},web["token"])["events"]
                                               if e["reply_to"]==msg["id"]),None))
        self.assertEqual(reply["text"],"收到")
