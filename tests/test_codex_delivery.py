"""Real Codex protocol integration, with an isolated local model and two room members."""
import json
import os
import queue
import re
import sqlite3
import shutil
import socket
import subprocess
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import test_room_flow as fixtures

try:
    import websocket
except ImportError:
    websocket = None


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(size))
        seq = self.server.seq
        self.server.seq += 1
        if seq == 0:
            self.server.first_started.set()
            assert self.server.allow_finish.wait(20), "initial response gate timed out"
            text = "Waiting period ended"
        elif seq % 2:
            matches = re.findall(r"host-event (\d+) --kind (request|reply)", json.dumps(body["input"]))
            if not matches:
                raise AssertionError("Expected a fixed local wake message")
            eid, kind = matches[-1]
            item = {"type":"function_call","name":"room_mail","call_id":"room"+str(seq),
                    "arguments": json.dumps({"id":int(eid),"kind":kind})}
            text = None
        else:
            text = self.server.last_text
            # Confirm that Codex sent the real tool result back on the wire.
            if json.dumps(text,ensure_ascii=False)[1:-1] not in json.dumps(body["input"], ensure_ascii=False):
                raise AssertionError("Missing room tool response in model input")
        if text is not None:
            item = {"type":"message","id":"msg"+str(seq),"role":"assistant",
                    "content":[{"type":"output_text","text":text}]}
        rid = "resp"+str(seq)
        stream = [("response.created",{"response":{"id":rid,"output":[]}}),
                  ("response.output_item.done",{"item":item}),
                  ("response.completed",{"response":{"id":rid,"status":"completed","output":[]}})]
        payload = "".join("event: "+name+"\ndata: "+json.dumps({"type":name,**details})+"\n\n"
                          for name,details in stream).encode()
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self,*args):
        pass


@unittest.skipUnless(websocket and shutil.which("codex.exe" if os.name=="nt" else "codex"),
                     "Requires Codex app-server and websocket-client")
class CodexDelivery(unittest.TestCase):
    setUp = fixtures.Flow.setUp
    cli = fixtures.Flow.cli
    read = fixtures.Flow.read
    stop_listeners = fixtures.Flow.stop_listeners
    register = fixtures.Flow.register
    await_event = fixtures.Flow.await_event
    respond = fixtures.Flow.respond
    send = fixtures.Flow.send

    def test_post_turn_delivery(self):
        home = self.root / "isolated-codex"
        home.mkdir()
        llm = ThreadingHTTPServer(("127.0.0.1",0),Responses)
        llm.seq = 0
        llm.first_started=threading.Event()
        llm.allow_finish=threading.Event()
        threading.Thread(target=llm.serve_forever,daemon=True).start()
        self.addCleanup(llm.server_close)
        self.addCleanup(llm.shutdown)
        (home/"config.toml").write_text('model="fake"\nmodel_provider="fixture"\n[model_providers.fixture]\n'
            f'name="fixture"\nbase_url="http://127.0.0.1:{llm.server_port}/v1"\nwire_api="responses"\n')
        env={k:v for k,v in os.environ.items() if not k.startswith(("CODEX_","OPENAI_"))}
        env["CODEX_HOME"]=str(home)
        # A pristine Codex home can start a marketplace Git fetch. Keep the
        # fixture offline and avoid a checkout process outliving its server.
        env["GIT_ALLOW_PROTOCOL"]="file"
        env["GIT_TERMINAL_PROMPT"]="0"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1",0))
            endpoint="ws://127.0.0.1:"+str(probe.getsockname()[1])
        binary=shutil.which("codex.exe" if os.name=="nt" else "codex")
        proc=subprocess.Popen([binary,"--disable","plugins","app-server","--listen",endpoint],env=env,cwd=home,
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        def cleanup():
            proc.terminate()
            proc.wait(8)
        self.addCleanup(cleanup)

        original=websocket._handshake._get_handshake_headers
        def headers(*args):
            fields,key=original(*args)
            return [f for f in fields if not f.startswith("Origin:")],key
        def connect():
            with patch.object(websocket._handshake,"_get_handshake_headers",headers):
                try: return websocket.create_connection(endpoint,timeout=1,suppress_origin=True)
                except OSError: return None
        ws=fixtures.eventually(connect)
        self.addCleanup(ws.close)
        count=0
        self.completed=[]
        self.messages=[]
        pending_ack={}
        missed={}
        recovered=[]
        def pump():
            msg=json.loads(ws.recv())
            method=msg.get("method")
            args=msg.get("params",{})
            if method=="turn/completed":
                self.completed.append(args["turn"])
            if method=="item/completed" and args["item"]["type"]=="agentMessage":
                text=args["item"]["text"]
                self.messages.append(text)
                if text in pending_ack:
                    reply=pending_ack.pop(text)
                    if reply["text"].startswith("late-"):
                        missed.update(reply)
                    else:
                        self.cli("tester","ack",str(reply["id"]),"--token",reply["delivery_token"])
            if method=="item/tool/call":
                action=args["arguments"]
                event=self.cli("tester","host-event",str(action["id"]),"--kind",action["kind"],"--session",tid)
                if event.get("recovered_display"):
                    self.assertEqual(event["status"],"completed")
                    self.assertEqual(event["replies"],[])
                    recovered.append(action["id"])
                if not event.get("events") and not event.get("replies"):
                    llm.last_text="No pending room event."
                elif action["kind"]=="reply":
                    row=event["replies"][0]
                    llm.last_text=row["text"]+"\n"+row["display_marker"]
                    pending_ack[llm.last_text]=row
                else:
                    row=event["events"][0]
                    llm.last_text="response to "+row["text"]
                    retry=self.cli("tester","host-event",str(row["id"]),"--kind","request","--session",tid)
                    self.assertEqual((retry["status"],retry["events"]),("leased",[]))
                    self.assertEqual(retry["delivery"]["next_attempt_at"],retry["lease_expires_at"])
                    self.respond("tester",row["id"],"answer","--text",llm.last_text,"--token",row["delivery_token"])
                ws.send(json.dumps({"id":msg["id"],"result":{"contentItems":[{"type":"inputText",
                                   "text":llm.last_text}],"success":True}}))
            return msg
        def request(method,params):
            nonlocal count
            count+=1
            ws.send(json.dumps({"id":count,"method":method,"params":params}))
            while True:
                response=pump()
                if response.get("id")==count and "method" not in response:
                    self.assertNotIn("error",response)
                    return response["result"]
        def wait_turn(n, timeout=28):
            deadline=time.monotonic()+timeout
            while len(self.completed)<n and time.monotonic()<deadline:
                ws.settimeout(max(.1,deadline-time.monotonic()))
                pump()
            self.assertEqual(self.completed[-1]["status"],"completed")

        ws.settimeout(10)
        request("initialize",{"clientInfo":{"name":"room_test","version":"1"},"capabilities":{"experimentalApi":True}})
        ws.send(json.dumps({"method":"initialized"}))
        tid=request("thread/start",{"cwd":str(home),"sandbox":"read-only","approvalPolicy":"never",
             "dynamicTools":[{"type":"function","name":"room_mail","description":"Read the specific local room item",
             "inputSchema":{"type":"object","properties":{"id":{"type":"integer"},"kind":{"type":"string"}},
                            "required":["id","kind"]}}]})["thread"]["id"]
        owner=self.register("tester","create","--room","probe","--name","A")
        invite=self.cli("tester","invite","--name","B")["join_text"]
        self.register("backend","join","--invite",invite)
        parent=self.send("B","Delayed question")
        self.assertFalse(self.cli("tester","replies",str(parent),"--wait","1")["complete"])
        request("turn/start",{"threadId":tid,"input":[{"type":"text","text":"The initial wait ended."}]})
        self.assertTrue(llm.first_started.wait(5))
        watch=self.cli("tester","watch",wait=False)
        lines=queue.Queue()
        reader=threading.Thread(target=lambda: [lines.put(json.loads(v)) for v in watch.stdout],daemon=True)
        reader.start()
        def close_watch():
            if watch.poll() is None:
                watch.kill()
            watch.wait(5)
            reader.join(2)
            watch.stdout.close()
            watch.stderr.close()
        self.addCleanup(close_watch)
        fixtures.eventually(lambda: self.cli("tester","status")["host_waiting"])
        held=self.cli("backend","send","--to","A","--text","before handover")["id"]
        self.assertEqual(lines.get(timeout=5)["events"][0]["id"],held)
        self.await_event("backend",parent)
        self.respond("backend",parent,"answer","--text","unshown before bind")
        old_reply=lines.get(timeout=5)["replies"][0]
        self.assertEqual(old_reply["reply_to"],parent)
        # This first handover exercises the real 90-second lease, without changing either clock.
        self.cli("tester","host-bind","--session",tid,"--endpoint",endpoint)
        self.assertFalse(self.completed)
        llm.allow_finish.set()
        self.assertEqual(watch.wait(6),0)
        wait_turn(3, timeout=115)
        self.assertEqual(sum(t.splitlines()[0]=="unshown before bind" for t in self.messages),1)
        self.assertEqual(self.messages.count("response to before handover"),1)
        parent=self.send("B","Delayed question after bind")
        self.await_event("backend",parent)
        unique="late-"+uuid.uuid4().hex[:12]
        self.respond("backend",parent,"answer","--text",unique)
        wait_turn(4)
        self.assertEqual(sum(t.splitlines()[0]==unique for t in self.messages),1)
        self.assertEqual(missed["id"],6)
        with sqlite3.connect(self.profiles["tester"] / "client.sqlite") as db:
            self.assertEqual(db.execute("SELECT shown FROM reply_display WHERE id=6").fetchone()[0],0)
            expiry=time.time()+2
            db.execute("UPDATE reply_display SET expires=? WHERE id=6",(expiry,))
            db.execute("UPDATE display_queue SET due=? WHERE id=6",(expiry,))
        db.close()
        wait_turn(5)
        self.assertEqual(recovered,[6])
        with sqlite3.connect(self.profiles["tester"] / "client.sqlite") as db:
            self.assertEqual(db.execute("SELECT shown FROM reply_display WHERE id=6").fetchone()[0],1)
        db.close()
        for index in range(2):
            text="request-"+str(index)
            eid=self.cli("backend","send","--to","A","--text",text)["id"]
            wait_turn(6+index)
            self.assertEqual(self.cli("backend","replies",str(eid),"--wait","3")["replies"][0]["text"],
                             "response to "+text)
        for event_id in (held,7,9):
            notes=[m for m in self.cli("backend","inbox") if m["kind"]=="note" and m.get("reply_to")==event_id]
            self.assertEqual(len(notes),1)
            again=self.cli("tester","host-event",str(event_id),"--kind","request","--session",tid)
            self.assertEqual((again["status"],again["events"]),("completed",[]))
        import host_wake
        profile=self.cli("tester","status")
        host_wake.submit(tid,endpoint,profile["room_id"],old_reply["id"],"reply")
        wait_turn(8)
        self.assertEqual(sum(t.splitlines()[0]=="unshown before bind" for t in self.messages),1)
        turns=request("thread/read",{"threadId":tid,"includeTurns":True})["thread"]["turns"]
        visible=[item["text"] for turn in turns for item in turn["items"] if item["type"]=="agentMessage"]
        self.assertEqual(visible,self.messages)
        self.assertEqual(sum(t.splitlines()[0]==unique for t in visible),1)
        with sqlite3.connect(self.profiles["tester"] / "client.sqlite") as db:
            self.assertEqual(db.execute("SELECT shown FROM reply_display WHERE id=?",(old_reply["id"],)).fetchone()[0],1)
        db.close()
        self.assertEqual(self.cli("tester","status")["lifecycle"]["listener"]["pid"],owner["pid"])
        print("listener",owner["pid"],self.cli("tester","status")["lifecycle"])
        print("verified",tid,held,old_reply["id"],parent,eid,visible)


if __name__=="__main__":
    unittest.main()
