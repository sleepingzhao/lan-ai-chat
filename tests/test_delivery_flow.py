"""Delivery tests with two CLI clients and an explicit substitute for the host UI."""
import json
import os
import queue
import signal
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, urlencode

import test_room_flow as fixtures


class Proxy(BaseHTTPRequestHandler):
    # Short polls let the test break only A's connection and leave B online.
    def forward(self):
        path = self.path
        if path.startswith("/poll?"):
            if self.server.offline.is_set():
                self.send_error(503)
                return
            args = parse_qs(urlsplit(path).query)
            args["timeout"] = [".2"]
            path = "/poll?" + urlencode(args, doseq=True)
        if path == "/send" and self.server.fail_send.is_set():
            self.send_error(503)
            return
        size = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(size) if size else None
        req = urllib.request.Request(self.server.upstream + path, data=data,
            headers={h:self.headers[h] for h in ("Authorization","Content-Type") if h in self.headers})
        try:
            res = self.server.opener.open(req, timeout=4)
        except urllib.error.HTTPError as exc:
            res = exc
        with res:
            body = res.read()
            if path == "/send" and self.server.drop_result.is_set():
                self.server.drop_result.clear()
                self.send_error(503)
                return
            self.send_response(res.code)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    do_GET = do_POST = forward
    def log_message(self, *args):
        pass


class Delivery(unittest.TestCase):
    setUp = fixtures.Flow.setUp
    cli = fixtures.Flow.cli
    read = fixtures.Flow.read
    stop_listeners = fixtures.Flow.stop_listeners
    register = fixtures.Flow.register
    send = fixtures.Flow.send
    respond = fixtures.Flow.respond
    await_event = fixtures.Flow.await_event

    def pair(self):
        upstream = self.url
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        proxy.upstream = upstream
        proxy.offline = threading.Event()
        proxy.fail_send = threading.Event()
        proxy.drop_result = threading.Event()
        proxy.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.addCleanup(proxy.server_close)
        self.addCleanup(proxy.shutdown)
        self.url = f"http://127.0.0.1:{proxy.server_port}"
        first = self.register("tester", "create", "--room", "late replies", "--name", "A")
        inv = self.cli("tester", "invite", "--name", "B")["invite"]
        self.url = upstream
        self.register("backend", "join", "--invite", inv)
        return first, proxy

    def watcher(self):
        proc = self.cli("tester", "watch", wait=False)
        lines = queue.Queue()
        def read_lines():
            for line in proc.stdout:
                lines.put(json.loads(line))
        thread = threading.Thread(target=read_lines, daemon=True)
        thread.start()
        def close():
            if proc.poll() is None:
                proc.kill()
            proc.wait(5)
            thread.join(3)
            proc.stdout.close()
            proc.stderr.close()
        self.addCleanup(close)
        fixtures.eventually(lambda: self.cli("tester", "status")["host_waiting"])
        return proc, lines

    def test_delayed_replies_and_transport_recovery(self):
        _, proxy = self.pair()
        eid = self.send("B", "What did you find?")
        self.assertEqual(self.cli("tester", "replies", str(eid), "--wait", "0")["replies"], [])
        self.await_event("backend", eid)
        proxy.offline.set()
        fixtures.eventually(lambda: "retry" in self.cli("tester", "status")["health"].lower())
        self.respond("backend", eid, "answer", "--text", "late B")
        self.assertFalse(any(e.get("reply_to")==eid for e in self.cli("tester","inbox")))
        proxy.offline.clear()
        fixtures.eventually(lambda: any(e.get("reply_to")==eid for e in self.cli("tester","inbox")))
        stats = self.cli("tester","status")["delivery"]
        self.assertEqual(stats["displayed_replies"],0)
        self.assertEqual(stats["pending_replies"],1)
        _, lines = self.watcher()
        item = lines.get(timeout=6)["replies"][0]
        self.assertEqual(item["text"], "late B")
        self.assertEqual(item["reply_to"],eid)
        self.cli("tester","ack",str(item["id"]),"--token",item["delivery_token"])
        self.assertEqual(self.cli("tester","replies",str(eid),"--wait","0")["replies"],[])
        self.assertEqual(self.cli("tester","status")["delivery"]["displayed_replies"],1)
        requests = [self.cli("backend","send","--to","A","--text",s)["id"] for s in ("first","second")]
        for rid in requests:
            self.assertEqual(lines.get(timeout=6)["events"][0]["id"],rid)
            self.respond("tester",rid,"answer","--text",str(rid))
            self.assertEqual(self.cli("backend","replies",str(rid),"--wait","4")["replies"][0]["text"],str(rid))
        with self.assertRaises(queue.Empty):
            lines.get(timeout=.4)

    def test_outgoing_retry_and_early_reply(self):
        _, proxy = self.pair()
        proxy.fail_send.set()
        pending = self.cli("tester","send","--to","B","--text","buffer","--key","fixed")
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(self.cli("tester","status")["delivery"]["pending_sends"],1)
        proxy.fail_send.clear()
        self.await_event("backend",1)
        repeated=self.cli("tester","send","--to","B","--text","buffer","--key","fixed")
        self.assertEqual(repeated["id"],1)
        self.respond("backend",1,"silent")
        # Server committed the message, but the client lost its HTTP response.
        proxy.drop_result.set()
        pending = self.cli("tester","send","--to","B","--text","ambiguous delivery")
        self.assertEqual(pending["status"],"pending")
        proxy.fail_send.set()
        self.await_event("backend",2)
        self.respond("backend",2,"answer","--text","fast response")
        fixtures.eventually(lambda: self.cli("tester","status")["cursor"]=="3")
        proxy.fail_send.clear()
        _, lines=self.watcher()
        reply=lines.get(timeout=10)["replies"][0]
        self.assertEqual((reply["id"],reply["reply_to"]),(3,2))
        self.cli("tester","ack","3","--token",reply["delivery_token"])
        self.assertEqual(self.cli("tester","status")["delivery"]["pending_sends"],0)
        self.assertEqual(len(self.cli("backend","inbox")),2)

    def test_both_processes_lost_restart_resumes_cursor(self):
        first,proxy = self.pair()
        initial=self.cli("backend","send","--to","A","--text","before")["id"]
        self.await_event("tester",initial)
        self.respond("tester",initial,"silent")
        state=self.cli("tester","status")
        self.assertEqual(state["cursor"],str(initial))
        os.kill(state["lifecycle"]["supervisor"]["pid"],signal.SIGTERM)
        os.kill(first["pid"],signal.SIGTERM)
        fixtures.eventually(lambda: not self.cli("tester","status")["running"])
        self.assertEqual(self.cli("tester","status")["health"],"offline")
        second=self.cli("backend","send","--to","A","--text","while offline")["id"]
        # Any ordinary room command repairs the pair, no explicit restart is required.
        self.cli("tester","send","--to","B","--text","back online","--kind","note")
        self.await_event("tester",second)
        self.respond("tester",second,"silent")
        state=self.cli("tester","status")
        self.assertEqual(state["cursor"],str(second))
        self.assertTrue(state["supervisor_running"])
        self.assertEqual([x["id"] for x in self.cli("tester","inbox")],[initial,second])
        old=next(r for r in self.cli("tester","history") if r["pid"]==first["pid"])
        self.assertEqual((old["outcome"],old["reason"]),("unclean","unknown"))

    def test_crash_then_recover_and_sticky_stop(self):
        first,_ = self.pair()
        proc, _ = self.watcher()
        proc.kill()
        proc.wait(5)
        os.kill(first["pid"], signal.SIGTERM)
        rid=self.cli("backend","send","--to","A","--text","pending during crash")["id"]
        def restarted():
            state=self.cli("tester","status")
            return (state["running"] and state["supervisor_running"] and state["listener_restarts"]>0
                    and state["lifecycle"]["listener"]["pid"] != first["pid"])
        fixtures.eventually(restarted)
        _, lines = self.watcher()
        self.assertEqual(lines.get(timeout=8)["events"][0]["id"],rid)
        self.respond("tester",rid,"answer","--text","restored")
        self.cli("tester","stop")
        fixtures.eventually(lambda: not self.cli("tester","status")["running"])
        p = self.cli("tester","recover",wait=False)
        p.communicate(timeout=4)
        state=self.cli("tester","status")
        self.assertTrue(state["stop_requested"])
        self.assertFalse(state["running"])


if __name__ == "__main__":
    unittest.main()
