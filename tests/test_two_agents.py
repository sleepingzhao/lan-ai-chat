"""Two isolated, real Codex app-servers. Only model decisions are deterministic.

The fixture never feeds an inbox to an Agent. Only the app-server's new turn
and tool request can cause host-event, respond or ack to be called.
"""

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import unittest
import uuid

import test_room_flow as fixtures

BINARY = shutil.which("codex.exe" if os.name == "nt" else "codex")


class Model(BaseHTTPRequestHandler):
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        agent = self.server.agent
        data = req["input"]
        last = data[-1]
        if last.get("type") == "function_call_output":
            text = agent.result
            assert json.dumps(text, ensure_ascii=False)[1:-1] in json.dumps(data, ensure_ascii=False)
            tool = None
        else:
            recent = json.dumps(last)
            match = re.search(r"host-event (\d+) --kind (request|reply)", recent)
            tool = None
            text = "User turn finished"
            if match:
                tool = dict(action="mail", event=int(match[1]), kind=match[2])
            elif "POST_QUESTION" in recent:
                tool = dict(action="send")
            elif "BUSY_TURN" in recent:
                agent.busy.set()
                assert agent.finish.wait(65)
        rid = uuid.uuid4().hex
        item = (
            dict(type="function_call", name="room_mail", call_id="room" + rid, arguments=json.dumps(tool))
            if tool
            else dict(
                type="message",
                id="msg" + rid,
                role="assistant",
                content=[dict(type="output_text", text=text)],
            )
        )
        events = [
            ("response.created", {"response": {"id": rid, "output": []}}),
            ("response.output_item.done", {"item": item}),
            ("response.completed", {"response": {"id": rid, "status": "completed", "output": []}}),
        ]
        body = "".join(
            "event: " + name + "\ndata: " + json.dumps({"type": name, **details}) + "\n\n"
            for name, details in events
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Agent:
    def __init__(self, test, who, name, stack):
        self.test, self.who, self.name = test, who, name
        self.home = test.root / who
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(("CODEX_", "OPENAI_", "LAN_AI_CHAT_"))
        }
        state = self.home / ".codex"
        state.mkdir()
        self.env.update(
            CODEX_HOME=str(state),
            HOME=str(self.home),
            USERPROFILE=str(self.home),
            GIT_ALLOW_PROTOCOL="file",
            GIT_TERMINAL_PROMPT="0",
            PYTHONUTF8="1",
        )
        llm = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        llm.agent = self
        threading.Thread(target=llm.serve_forever, daemon=True).start()
        stack.callback(llm.server_close)
        stack.callback(llm.shutdown)
        (state / "config.toml").write_text(
            'model="fake"\nmodel_provider="fixture"\n[model_providers.fixture]\n'
            f'name="fixture"\nbase_url="http://127.0.0.1:{llm.server_port}/v1"\nwire_api="responses"\n'
        )
        self.replies = queue.Queue()
        self.messages, self.handled, self.completed, self.shown, self.sent = [], [], [], [], []
        self.finish, self.busy, self.ready = threading.Event(), threading.Event(), threading.Event()
        self.answer_gate = threading.Event()
        self.answer_gate.set()
        self.error, self.ack, self.ticket = None, None, None
        self.seq = 0
        self.open_host()
        stack.callback(self.close)
        self.tid = self.call(
            "thread/start",
            cwd=str(self.home / "workspace"),
            sandbox="read-only",
            approvalPolicy="never",
            dynamicTools=[
                {
                    "type": "function",
                    "name": "room_mail",
                    "description": "Room test actions",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string"},
                            "event": {"type": "integer"},
                            "kind": {"type": "string"},
                        },
                        "required": ["action"],
                    },
                }
            ],
        )["thread"]["id"]
        self.turn("First user turn")
        self.wait(lambda: len(self.completed) == 1)

    def open_host(self):
        self.proc = subprocess.Popen(
            [BINARY, "--disable", "plugins", "app-server", "--stdio"],
            env=self.env,
            cwd=self.home / "workspace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.pump = threading.Thread(target=self.read, daemon=True)
        self.pump.start()
        self.call(
            "initialize",
            clientInfo={"name": "room_fixture", "version": "1"},
            capabilities={"experimentalApi": True},
        )
        self.write({"method": "initialized"})

    def close(self):
        self.finish.set()
        self.answer_gate.set()
        if self.proc.stdin.closed:
            return
        self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(5)
        self.pump.join(5)
        self.proc.stdout.close()

    def write(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def call(self, method, **params):
        self.seq += 1
        self.write(dict(id=self.seq, method=method, params=params))
        msg = self.replies.get(timeout=15)
        if self.error:
            raise self.error
        self.test.assertEqual(msg.get("id"), self.seq)
        self.test.assertNotIn("error", msg)
        return msg["result"]

    def turn(self, text):
        self.call("turn/start", threadId=self.tid, input=[dict(type="text", text=text)])

    def cli(self, *args):
        return self.test.cli(self.who, *args)

    def read(self):
        try:
            for line in self.proc.stdout:
                msg = json.loads(line)
                method = msg.get("method")
                p = msg.get("params", {})
                if method == "turn/completed":
                    self.test.assertEqual(p["turn"]["status"], "completed", p["turn"])
                    self.completed.append(p["turn"]["id"])
                elif method == "item/completed" and p["item"]["type"] == "agentMessage":
                    value = p["item"]["text"]
                    self.messages.append(value)
                    if self.ack and self.ack["display_marker"] in value.splitlines():
                        reply = self.ack
                        self.ack = None
                        self.cli("ack", str(reply["id"]), "--token", reply["delivery_token"])
                        self.shown.append((reply["id"], reply["reply_to"], reply["text"]))
                elif method == "item/tool/call":
                    self.result = self.tool(p["arguments"])
                    self.write(
                        {
                            "id": msg["id"],
                            "result": {
                                "contentItems": [{"type": "inputText", "text": self.result}],
                                "success": True,
                            },
                        }
                    )
                elif "id" in msg and not method:
                    self.replies.put(msg)
        except Exception as exc:
            self.error = exc
            self.replies.put({})

    def tool(self, action):
        if action["action"] == "send":
            self.sent.append(
                self.cli("send", "--to", "B" if self.name == "A" else "A", "--text", "late question")["id"]
            )
            return "Sent from the user's own turn."
        eid = action["event"]
        kind = action["kind"]
        self.ready.set()
        if not self.answer_gate.wait(45):
            raise AssertionError("Test gate timed out")
        result = self.cli("host-event", str(eid), "--kind", kind)
        if result["status"] != "delivered":
            return "duplicate " + result["status"]
        if kind == "reply":
            self.ack = result["replies"][0]
            return self.ack["text"] + "\n" + self.ack["display_marker"]
        row = result["events"][0]
        extra = (
            ["delete", "--path", "demo.txt"]
            if row["text"] == "delete demo.txt"
            else ["answer", "--text", self.name + " handled " + row["text"]]
        )
        handled = self.cli("respond", str(eid), "--token", row["delivery_token"], "--action", *extra)
        self.ticket = handled.get("approval_id", self.ticket)
        self.handled.append(eid)
        return "handled " + str(eid)

    def wait(self, condition, timeout=45):
        def checked():
            for peer in self.test.agents.values():
                if peer.error:
                    raise peer.error
            if self.error:
                raise self.error
            return condition()

        return fixtures.eventually(checked, timeout)

    def history(self):
        turns = self.call("thread/read", threadId=self.tid, includeTurns=True)["thread"]["turns"]
        return [i["text"] for turn in turns for i in turn["items"] if i["type"] == "agentMessage"]


@unittest.skipUnless(BINARY, "Requires a local Codex app-server")
class TwoAgents(unittest.TestCase):
    setUp = fixtures.Flow.setUp
    register = fixtures.Flow.register
    cli = fixtures.Flow.cli
    stop_listeners = fixtures.Flow.stop_listeners
    read = fixtures.Flow.read

    def client_env(self, who, env):
        agent = self.agents[who]
        env = {k: v for k, v in env.items() if not k.startswith(("CODEX_", "OPENAI_"))}
        env.update(agent.env, CODEX_THREAD_ID=agent.tid)
        return env

    def test_create_join_and_repeated_wakes(self):
        self.agents = {}
        stack = ExitStack()
        self.addCleanup(stack.close)
        a = self.agents["tester"] = Agent(self, "tester", "A", stack)
        b = self.agents["backend"] = Agent(self, "backend", "B", stack)
        owner = self.register("tester", "create", "--room", "post turn", "--name", "A")
        invite = a.cli("invite", "--name", "B")["join_text"]
        member = self.register("backend", "join", "--invite", invite)
        for result, peer in ((owner, a), (member, b)):
            self.assertEqual(result["host_wake"]["session"], peer.tid)
            self.assertTrue(result["host_wake"]["verified"])
            self.assertEqual(result["host_wake"]["transport"], "local_queue")

        b.answer_gate.clear()
        a.turn("POST_QUESTION")
        a.wait(lambda: len(a.completed) == 2)
        parent = a.sent[0]
        # The first turn ended. No (re)bind, user action or inbox query wakes either host.
        self.assertFalse(b.answer_gate.wait(2))
        b.wait(b.ready.is_set)
        b.answer_gate.set()
        a.wait(lambda: len(a.shown) == 1)
        self.assertEqual(a.shown, [(parent + 1, parent, "B handled late question")])
        self.assertEqual(b.handled, [parent])
        self.assertEqual(sum(t.startswith("B handled late question") for t in a.history()), 1)

        a.turn("BUSY_TURN")
        self.assertTrue(a.busy.wait(10))
        one = b.cli("send", "--to", "A", "--text", "during user turn")["id"]
        a.wait(lambda: a.call("thread/queue/list", threadId=a.tid)["data"])
        # Hold the foreground user past a whole reminder lease. The same
        # submission must not become two model turns.
        a.wait(lambda: a.cli("status", "--event", str(one))["delivery"]["attempts"] >= 2, 45)
        queued = a.call("thread/queue/list", threadId=a.tid)["data"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(a.cli("status")["agent_state"], "waiting_for_host")
        a.finish.set()
        b.wait(lambda: len(b.shown) == 1)
        self.assertEqual(a.handled, [one])
        os.kill(owner["pid"], signal.SIGTERM)
        two = b.cli("send", "--to", "*", "--text", "after crash")["id"]
        b.wait(lambda: len(b.shown) == 2)
        self.assertEqual(a.handled, [one, two])
        self.assertEqual(a.cli("status")["listener_restarts"], 1)
        self.assertEqual(b.cli("host-event", str(parent), "--kind", "request")["status"], "completed")
        note = a.cli("send", "--to", "B", "--kind", "note", "--text", "no response")["id"]
        file = b.home / "workspace" / "demo.txt"
        file.write_text("protected")
        delete = a.cli("send", "--to", "B", "--text", "delete demo.txt")["id"]
        a.wait(lambda: len(a.shown) == 2)
        self.assertTrue(file.exists())
        self.assertTrue(b.ticket)
        more = a.cli("send", "--to", "B", "--text", "another question")["id"]
        a.wait(lambda: len(a.shown) == 3)
        self.assertTrue(file.exists())
        self.assertEqual(b.handled, [parent, delete, more])
        self.assertEqual(a.handled, [one, two])
        self.assertEqual([r[1] for r in a.shown], [parent, delete, more])
        self.assertEqual([r[1] for r in b.shown], [one, two])
        self.assertEqual(a.cli("status")["delivery"]["pending_requests"], 0)
        self.assertEqual(b.cli("status")["delivery"]["pending_replies"], 0)
        self.assertEqual(a.history(), a.messages)
        self.assertEqual(b.history(), b.messages)
        print(
            "two independent Codex clients",
            a.tid,
            b.tid,
            "\nA",
            a.handled,
            a.shown,
            "\nB",
            b.handled,
            b.shown,
            "\nnote",
            note,
            "pending approval",
            bool(b.ticket),
            flush=True,
        )
        # No active writer remains. Observe staging, then simulate reopening
        # the same Codex conversation with no new user turn.
        a.close()
        unloaded = b.cli("send", "--to", "A", "--text", "while unloaded")["id"]
        a.wait(lambda: (a.cli("status", "--event", str(unloaded)).get("delivery") or {}).get("stage") == "queued")
        a.open_host()
        self.assertEqual(len(a.call("thread/queue/list", threadId=a.tid)["data"]), 1)
        self.assertNotIn(unloaded, a.handled)
        a.call("thread/resume", threadId=a.tid, excludeTurns=True)
        b.wait(lambda: len(b.shown) == 3)
        self.assertEqual(a.handled, [one, two, unloaded])
        print("reopened, no new input", unloaded, b.shown[-1], flush=True)
        a.cli("stop")
        after = b.cli("send", "--to", "A", "--text", "after stop")["id"]
        a.wait(lambda: not a.cli("status")["listener_running"])
        self.assertEqual(a.cli("recover")["listener"], "stopped")
        self.assertNotIn(after, a.handled)
        a.wait(lambda: not a.cli("status")["supervisor_running"])
