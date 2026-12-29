"""One-time cross-browser identity linking and owner room dissolution."""
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import room_server
import test_room_flow as fixtures


class Account(unittest.TestCase):
    def setUp(self):
        self.r=room_server.Relay(":memory:")
        self.addCleanup(self.r.db.close)
        self.owner=self.call(None,"rooms",room="Linked room",name="Owner",client="web")
        self.agent=self.bind(self.owner)
        self.old_code=self.call(self.owner,"login-code")["code"]
        second=self.call(None,"login",code=self.old_code)
        self.other=second
        self.agent_ticket=self.call(self.owner,"pair",name="Second")["invite"]
        self.second_agent=self.call(None,"join",invite=self.agent_ticket,client="skill")

    def call(self,actor,route,**data):
        return self.r.request("/"+route,data,actor["token"] if actor else "")

    def bind(self,web):
        ticket=self.call(web,"pair",name="Codex")["invite"]
        return self.call(None,"join",invite=ticket,client="skill")

    def send(self,actor,text,to="*"):
        return self.call(actor,"send",to=to,kind="note",key=text,text=text)

    def test_login_code_grants_same_identity_and_permissions_once(self):
        self.assertEqual(self.other["member_id"],self.owner["member_id"])
        self.assertNotEqual(self.other["token"],self.owner["token"])
        self.assertEqual(self.call(self.other,"snapshot")["members"][1]["parent_id"],self.owner["member_id"])
        self.assertFalse(self.call(self.owner,"snapshot")["login_expires"])
        with self.assertRaises(room_server.Problem): self.call(None,"login",code=self.old_code)
        self.assertEqual(len(self.call(self.other,"snapshot")["members"]),3)
        self.call(self.other,"invite",name="friend",client="web")
        with self.assertRaises(room_server.Problem): self.call(self.other,"dissolve",room_id=self.owner["room_id"],confirm_name="wrong")
        self.call(self.other,"dissolve",room_id=self.owner["room_id"],confirm_name="Linked room")

    def test_shared_browser_revoked_on_kick(self):
        invite=self.call(self.owner,"invite",name="B",client="web")["invite"]
        b=self.call(None,"join",invite=invite,client="web")
        b2=self.call(None,"login",code=self.call(b,"login-code")["code"])
        bad=self.call(b,"login-code")["code"]
        self.call(self.owner,"kick",member_id=b["member_id"])
        with self.assertRaises(room_server.Problem): self.call(b2,"snapshot")
        with self.assertRaises(room_server.Problem): self.call(None,"login",code=bad)

    def test_one_winner_for_simultaneous_logins(self):
        ticket = self.call(self.owner,"login-code")["code"]
        def redeem(_):
            try:
                return self.call(None,"login",code=ticket)["member_id"]
            except room_server.Problem as error:
                return error.status
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(redeem,range(4)))
        self.assertCountEqual(results,[self.owner["member_id"],403,403,403])

    def test_browser_membership_survives_restart_and_shows_only_its_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.sqlite"
            r=room_server.Relay(path)
            try:
                web=r.request("/rooms",dict(name="甲",room="同步",client="web"),"")
                code=r.request("/login-code",{},web["token"])["code"]
                synced=r.request("/login",{"code":code},"")
                r.request("/send",dict(text="同步消息",kind="note",to="*",key="test"),web["token"])
            finally:
                r.db.close()
            r=room_server.Relay(path)
            try:
                for session in (synced,web):
                    state=r.request("/snapshot",{},session["token"])
                    self.assertEqual([m["text"] for m in state["events"]],["同步消息"])
                    self.assertEqual(len(state["members"]),1)
                    self.assertTrue(state["members"][0]["owner"])
                with self.assertRaises(room_server.Problem):
                    r.request("/login",{"code":code},"")
            finally:
                r.db.close()

    def test_expiry_cancel_replacement_and_rate_limit(self):
        old=self.call(self.owner,"login-code")
        new=self.call(self.owner,"login-code")
        self.call(self.owner,"cancel-login",code_id=old["code_id"])
        with self.assertRaises(room_server.Problem): self.call(None,"login",code=old["code"])
        self.call(None,"login",code=new["code"].lower().replace("-"," "))
        canceled=self.call(self.owner,"login-code")
        self.call(self.owner,"cancel-login",code_id=canceled["code_id"])
        with self.assertRaises(room_server.Problem): self.call(None,"login",code=canceled["code"])
        expired=self.call(self.owner,"login-code")
        with patch("room_server.time.time",return_value=expired["expires_at"]+1):
            with self.assertRaises(room_server.Problem): self.call(None,"login",code=expired["code"])
        for i in range(10):
            with self.assertRaises(room_server.Problem) as result:
                self.r.request("/login",{"code":"2"*12},"","client2")
            self.assertEqual(result.exception.status,403)
        with self.assertRaises(room_server.Problem) as result:
            self.r.request("/login",{"code":"2"*12},"","client2")
        self.assertEqual(result.exception.status,429)
        self.call(None,"login",code=self.call(self.owner,"login-code")["code"])

    def test_only_own_web_can_sync_and_only_owner_can_dissolve(self):
        for agent in (self.agent,self.second_agent):
            with self.assertRaises(room_server.Problem): self.call(agent,"login-code")
            with self.assertRaises(room_server.Problem): self.call(agent,"dissolve",room_id=self.owner["room_id"],confirm_name="Linked room")
        b=self.call(None,"join",invite=self.call(self.owner,"invite",name="B",client="web")["invite"],client="web")
        bad=self.call(b,"login-code")
        self.call(self.owner,"cancel-login",code_id=bad["code_id"])
        self.call(None,"login",code=bad["code"])
        with self.assertRaises(room_server.Problem): self.call(b,"dissolve",room_id=self.owner["room_id"],confirm_name="Linked room")
        other=self.call(None,"rooms",room="Linked room",name="Elsewhere",client="web")
        with self.assertRaises(room_server.Problem): self.call(self.owner,"dissolve",room_id=other["room_id"],confirm_name="Linked room")
        self.call(self.owner,"dissolve",room_id=self.owner["room_id"],confirm_name="Linked room")
        self.assertEqual(self.call(other,"snapshot")["members"][0]["name"],"Elsewhere")

    def test_dissolve_removes_room_data_invites_logins_and_ai(self):
        self.send(self.agent,"history")
        code=self.call(self.owner,"login-code")["code"]
        invite=self.call(self.owner,"invite",name="pending")["invite"]
        self.call(self.owner,"dissolve",room_id=self.owner["room_id"],confirm_name="Linked room")
        for table in ("rooms","members","events","invites","login_codes","browser_sessions"):
            count=self.r.one("select count(*) from "+table)[0]
            self.assertEqual(0,count,table)
        self.assertFalse(self.r.presence)
        for action in (lambda:self.call(self.owner,"snapshot"),
                       lambda:self.call(self.agent,"send",to="*",kind="note",text="after",key="z"),
                       lambda:self.call(None,"login",code=code),
                       lambda:self.call(None,"join",invite=invite,client="web")):
            with self.assertRaises(room_server.Problem): action()


class DissolveCLI(unittest.TestCase):
    setUp=fixtures.Flow.setUp
    cli=fixtures.Flow.cli
    read=fixtures.Flow.read
    register=fixtures.Flow.register
    stop_listeners=fixtures.Flow.stop_listeners

    def test_online_agent_revoked_when_owner_dissolves(self):
        r=self.server.relay
        owner=r.request("/rooms",dict(name="Owner",room="gone",client="web"),"")
        ticket=r.request("/pair",dict(name="Codex"),owner["token"])["invite"]
        self.register("tester","join","--invite",ticket,"--server",self.url)
        code=r.request("/login-code",{},owner["token"])["code"]
        synced=r.request("/login",{"code":code},"")
        r.request("/dissolve",dict(room_id=owner["room_id"],confirm_name="gone"),synced["token"])
        status=fixtures.eventually(lambda:self.revoked())
        self.assertFalse(status["running"])
        self.assertEqual(status["health"],"membership revoked or unauthorized")
        self.assertEqual(self.cli("tester","rooms"),[])
        recovered=self.cli("tester","recover")
        self.assertEqual(recovered["listener"],"revoked")

    def revoked(self):
        s=self.cli("tester","status")
        return s if not s["listener_running"] and not s["supervisor_running"] else None
