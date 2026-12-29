"""Threaded LAN room relay. Runs on Python 3.8+ without third-party modules."""
import argparse
import hashlib
import json
import math
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HEALTH = {"service": "lan-ai-chat", "protocol": 1}
WEB = Path(__file__).resolve().parent.parent / "web"
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
ONLINE_SECONDS = 25
LOGIN_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
LOGIN_SECONDS = 300


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def field(data, key, limit):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Problem(400, f"Invalid {key}")
    return value


def digest(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class Relay:
    def __init__(self, path):
        self.changed = threading.Condition()
        self.lan_url = None
        self.presence = {}
        self.failed_logins = {}
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS rooms(id TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY, room TEXT, name TEXT,
                owner INTEGER, token TEXT UNIQUE, active INTEGER, joined_after INTEGER);
            CREATE UNIQUE INDEX IF NOT EXISTS member_name ON members(room,name) WHERE active=1;
            CREATE TABLE IF NOT EXISTS invites(ticket TEXT PRIMARY KEY, room TEXT, name TEXT, expires REAL);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, sender TEXT,
                recipient TEXT, text TEXT, kind TEXT, key TEXT, reply_to INTEGER, UNIQUE(sender,key));
            CREATE INDEX IF NOT EXISTS event_target ON events(room,recipient,id);
            CREATE TABLE IF NOT EXISTS login_codes(
                member TEXT PRIMARY KEY REFERENCES members(id) ON DELETE CASCADE,
                code_hash TEXT UNIQUE NOT NULL, expires REAL NOT NULL, generation TEXT);
            CREATE TABLE IF NOT EXISTS browser_sessions(
                token_hash TEXT PRIMARY KEY, member TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE);
            CREATE INDEX IF NOT EXISTS browser_member ON browser_sessions(member);
        """)
        if "generation" not in {r["name"] for r in self.db.execute("PRAGMA table_info(login_codes)")}:
            self.db.execute("ALTER TABLE login_codes ADD COLUMN generation TEXT")
        if "created" not in {r["name"] for r in self.db.execute("PRAGMA table_info(events)")}:
            self.db.execute("ALTER TABLE events ADD COLUMN created REAL")
        for table, columns in (("members", ("parent_id", "agent_name", "client_type")),
                               ("invites", ("parent_id", "agent_name", "client_type"))):
            existing = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for column in columns:
                if column not in existing:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        self.db.execute("CREATE INDEX IF NOT EXISTS member_parent ON members(room,parent_id)")
        if "left_after" not in {r["name"] for r in self.db.execute("PRAGMA table_info(members)")}:
            self.db.execute("ALTER TABLE members ADD COLUMN left_after INTEGER")
        self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_slot ON members(parent_id,agent_name)
                         WHERE active=1 AND parent_id IS NOT NULL""")

    def one(self, sql, *params):
        return self.db.execute(sql, params).fetchone()

    def member(self, token):
        key = digest(token)
        user = self.one("""SELECT * FROM members WHERE active=1 AND
                        (token=? OR id=(SELECT member FROM browser_sessions WHERE token_hash=?))""", key,key)
        if not user:
            raise Problem(401, "Membership has expired or is invalid")
        return user

    def issue_login(self, user):
        if user["client_type"] == "skill" or user["parent_id"]:
            raise Problem(403, "Only web members can share their identity")
        raw = "".join(secrets.choice(LOGIN_ALPHABET) for _ in range(12))
        now = time.time()
        self.db.execute("DELETE FROM login_codes WHERE member=? OR expires<=?", (user["id"], now))
        generation = secrets.token_hex(16)
        self.db.execute("INSERT INTO login_codes(member,code_hash,expires,generation) VALUES(?,?,?,?)",
                        (user["id"], digest(raw), now+LOGIN_SECONDS, generation))
        return dict(code="-".join(raw[i:i+4] for i in range(0,12,4)), expires_at=now+LOGIN_SECONDS,
                    code_id=generation, ttl=LOGIN_SECONDS, lan_url=self.lan_url)

    def login(self, data, source):
        now = time.time()
        self.failed_logins = {k:v for k,v in self.failed_logins.items() if v[0]>now}
        until, count = self.failed_logins.get(source, (now+60,0))
        if count >= 10:
            raise Problem(429, "Too many attempts")
        raw = field(data, "code", 64).replace("-", "").replace(" ", "").upper()
        if not raw.isascii():
            raise Problem(400, "Invalid login code")
        key = digest(raw)
        # Consume and issue a distinct browser credential in one transaction.
        self.db.execute("BEGIN IMMEDIATE")
        user = self.one("""SELECT m.id,m.room,m.name,r.name AS room_name FROM login_codes c
                        JOIN members m ON c.member=m.id JOIN rooms r ON r.id=m.room
                        WHERE c.code_hash=? AND c.expires>? AND m.active=1 AND m.parent_id IS NULL
                        AND coalesce(m.client_type,'web')='web'""",key,now)
        if not user:
            self.failed_logins[source] = (until,count+1)
            raise Problem(403, "Login code expired or invalid")
        self.db.execute("DELETE FROM login_codes WHERE code_hash=?", (key,))
        token = secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO browser_sessions VALUES(?,?)", (digest(token),user["id"]))
        self.failed_logins.pop(source,None)
        return dict(member_id=user["id"], room_id=user["room"], room_name=user["room_name"],
                    name=user["name"], token=token)

    def dissolve(self, user, data):
        room = user["room"]
        if not user["owner"] or user["client_type"] == "skill" or user["parent_id"]:
            raise Problem(403, "Only the web owner can dissolve a room")
        expected = self.one("SELECT name FROM rooms WHERE id=?",room)["name"]
        if data.get("room_id") != room or data.get("confirm_name") != expected:
            raise Problem(400, "Room confirmation mismatch")
        ids = [row[0] for row in self.db.execute("SELECT id FROM members WHERE room=?", (room,))]
        self.db.execute("DELETE FROM events WHERE room=?", (room,))
        self.db.execute("DELETE FROM invites WHERE room=?", (room,))
        self.db.execute("DELETE FROM members WHERE room=?", (room,))
        self.db.execute("DELETE FROM rooms WHERE id=?", (room,))
        for uid in ids:
            self.presence.pop(uid,None)
        self.changed.notify_all()
        return dict(ok=True, room_id=room)

    def enroll(self, room, name, owner, client=None, parent=None, agent=None):
        member_id, token = secrets.token_hex(12), secrets.token_urlsafe(32)
        watermark = self.one("SELECT coalesce(max(id),0) FROM events")[0]
        self.db.execute("""INSERT INTO members(id,room,name,owner,token,active,joined_after,client_type,parent_id,agent_name)
                        VALUES(?,?,?,?,?,1,?,?,?,?)""",
                        (member_id, room, name, owner, digest(token), watermark, client, parent, agent))
        return dict(member_id=member_id, token=token, room_id=room, name=name,
                    parent_id=parent, agent_name=agent,
                    room_name=self.one("SELECT name FROM rooms WHERE id=?", room)[0])

    def roster(self, room):
        result = []
        for row in self.db.execute("""SELECT id AS member_id,name,owner,parent_id,agent_name,client_type
                                    FROM members WHERE room=? AND active=1 ORDER BY rowid""", (room,)):
            seen, client, binding = self.presence.get(row["member_id"], (None, None, None))
            result.append(dict(row, last_seen=seen, client=row["client_type"] or client, binding=binding,
                               online=bool(seen and time.time()-seen < ONLINE_SECONDS)))
        return {"members": result, "lan_url": self.lan_url}

    def snapshot(self, user, data):
        before = data.get("before", 2**63-1)
        if type(before) != int or not 0 < before < 2**63:
            raise Problem(400, "Invalid cursor")
        uid, room = user["id"], user["room"]
        if user["client_type"] == "skill":
            raise Problem(403, "A web membership is required")
        self.presence[uid] = (time.time(), "web", None)
        # Only the web view expands to the user's agents. An agent's poll never
        # inherits the web user's or any sibling's private inbox.
        rows = self.db.execute("""
            SELECT e.id,e.sender,m.name AS sender_name,e.recipient AS "to",r.name AS recipient_name,
                   m.parent_id AS sender_parent,r.parent_id AS recipient_parent,
                   m.agent_name AS sender_agent,r.agent_name AS recipient_agent,
                   e.kind,e.text,e.created,e.reply_to
            FROM events e JOIN members m ON m.id=e.sender LEFT JOIN members r ON r.id=e.recipient
            WHERE e.room=? AND e.id>? AND e.id<? AND
                  ((?=0 AND (e.sender=? OR e.recipient IN ('*',?))) OR m.parent_id=? OR r.parent_id=?
                   OR (e.recipient='*' AND EXISTS (SELECT 1 FROM members a WHERE a.room=e.room
                       AND a.parent_id=? AND e.id>a.joined_after AND (a.active=1 OR e.id<=a.left_after))))
            ORDER BY e.id DESC LIMIT 61""", (room, user["joined_after"], before,
                int(data.get("view") == "agents"), uid, uid, uid, uid, uid)).fetchall()
        pending = []
        if user["owner"]:
            pending = [dict(row) for row in self.db.execute(
                "SELECT name,expires FROM invites WHERE room=? AND parent_id IS NULL AND expires>?", (room, time.time()))]
        pairing = [dict(row) for row in self.db.execute(
            "SELECT agent_name,expires FROM invites WHERE room=? AND parent_id=? AND expires>?", (room,uid,time.time()))]
        code = self.one("SELECT expires,generation FROM login_codes WHERE member=? AND expires>?",uid,time.time())
        return dict(**self.roster(room), events=[dict(row) for row in reversed(rows[:60])],
                    login_expires=code[0] if code else None,
                    login_id=code[1] if code else None,
                    more=len(rows)>60, invites=pending, pairing=pairing, now=time.time(), ttl=ONLINE_SECONDS)

    def issue(self, user, data, pair):
        room = user["room"]
        name = field(data, "name", 32 if pair else 80).strip()
        if any(c in name for c in "\r\n/@"):
            raise Problem(400, "Invalid name")
        parent = agent = None
        client = "web" if data.get("client") == "web" else None
        if pair:
            if user["client_type"] == "skill" or user["parent_id"]:
                raise Problem(403, "Only a web user can pair an agent")
            parent, agent, client = user["id"], name, "skill"
            name = user["name"] + "/" + agent
        if self.one("""SELECT 1 FROM members WHERE room=? AND active=1 AND
                     (name=? OR (parent_id=? AND agent_name=?))""", room, name, parent, agent):
            raise Problem(409, "Member name is already in use")
        self.db.execute("""DELETE FROM invites WHERE (room=? AND name=? AND parent_id IS ?)
                         OR expires<=?""", (room,name,parent,time.time()))
        ticket = ("b_" if pair else "i_") + secrets.token_urlsafe(32)
        expires = time.time() + (600 if pair else 1800)
        self.db.execute("""INSERT INTO invites(ticket,room,name,expires,client_type,parent_id,agent_name)
                        VALUES(?,?,?,?,?,?,?)""", (digest(ticket),room,name,expires,client,parent,agent))
        return dict(invite=ticket, expires_at=expires, lan_url=self.lan_url)

    def remove(self, user, target, unpair):
        room = user["room"]
        row = self.one("SELECT * FROM members WHERE room=? AND id=? AND active=1", room, target)
        if not row or row["owner"] or (unpair and row["parent_id"] != user["id"]):
            raise Problem(403, "Cannot remove this member")
        self.db.execute("""UPDATE members SET active=0,left_after=(SELECT coalesce(max(id),0) FROM events)
                        WHERE room=? AND active=1 AND (id=? OR parent_id=?)""",
                        (room,target,target))
        self.db.execute("DELETE FROM invites WHERE room=? AND parent_id=?", (room,target))
        self.db.execute("DELETE FROM login_codes WHERE member=?", (target,))
        self.db.execute("DELETE FROM browser_sessions WHERE member=?", (target,))
        self.changed.notify_all()
        return dict(ok=True)

    def request(self, path, data, token, source="local"):
        with self.changed, self.db:
            if path == "/login":
                return self.login(data, source)
            client = data.get("client") if data.get("client") in ("skill","web") else None
            if path == "/rooms":
                name = field(data, "name", 80).strip()
                if any(c in name for c in "\r\n/@"):
                    raise Problem(400, "Invalid name")
                room = secrets.token_hex(12)
                self.db.execute("INSERT INTO rooms VALUES(?,?)", (room, field(data, "room", 128)))
                return self.enroll(room, name, True, client)
            if path == "/join":
                ticket = digest(field(data, "invite", 200))
                invite = self.one("SELECT * FROM invites WHERE ticket=? AND expires>?", ticket, time.time())
                if not invite:
                    raise Problem(403, "Invitation is invalid, expired or already used")
                if invite["client_type"] and invite["client_type"] != client:
                    raise Problem(403, "This invitation is for another client type")
                if invite["parent_id"] and not self.one(
                        "SELECT 1 FROM members WHERE id=? AND room=? AND active=1 AND parent_id IS NULL",
                        invite["parent_id"], invite["room"]):
                    raise Problem(403, "Parent no longer active")
                if self.one("SELECT 1 FROM members WHERE room=? AND name=? AND active=1",
                            invite["room"], invite["name"]):
                    raise Problem(409, "Member name is already in use")
                self.db.execute("DELETE FROM invites WHERE ticket=?", (ticket,))
                return self.enroll(invite["room"], invite["name"], False, client,
                                   invite["parent_id"], invite["agent_name"])
            user = self.member(token)
            room = user["room"]
            if path == "/login-code":
                return self.issue_login(user)
            if path == "/cancel-login":
                self.db.execute("DELETE FROM login_codes WHERE member=? AND generation=?",
                                (user["id"],data.get("code_id")))
                return dict(ok=True)
            if path == "/dissolve":
                return self.dissolve(user, data)
            if path == "/members":
                return self.roster(room)
            if path == "/snapshot":
                return self.snapshot(user, data)
            if path == "/send":
                return self.send(user, data)
            if path == "/pair":
                return self.issue(user, data, True)
            if path == "/unpair":
                return self.remove(user, field(data,"member_id",128), True)
            if not user["owner"]:
                raise Problem(403, "Only the room owner can manage membership")
            if path == "/invite":
                return self.issue(user, data, False)
            if path == "/kick":
                return self.remove(user, field(data,"member_id",128), False)
            raise Problem(404, "Unknown endpoint")

    def send(self, user, data):
        sender, room = user["id"], user["room"]
        to, text = field(data, "to", 128), field(data, "text", 16384)
        key, kind = field(data, "key", 128), field(data, "kind", 20)
        reply = data.get("reply_to")
        if kind not in ("request", "note") or (reply is not None and type(reply) is not int):
            raise Problem(400, "Invalid kind or reply_to")
        old = self.one("SELECT * FROM events WHERE sender=? AND key=?", sender, key)
        if old:
            if (old["recipient"],old["text"],old["kind"],old["reply_to"]) != (to,text,kind,reply):
                raise Problem(409, "Key already used for another message")
            return dict(id=old["id"])
        if to != "*" and (to == sender or not self.one("SELECT 1 FROM members WHERE id=? AND room=? AND active=1", to,room)):
            raise Problem(400, "Expected another active room member or *")
        if reply is not None:
            parent = self.one("""SELECT * FROM events WHERE id=? AND room=? AND id>? AND
                    (recipient IN ('*',?) OR sender=?)""",reply,room,user["joined_after"],sender,sender)
            if not parent:
                raise Problem(400, "Unknown reply target")
            if kind == "request":
                if parent["kind"] != "request" or parent["sender"] != to or parent["recipient"] not in ("*", sender):
                    raise Problem(400, "Clarifications must address the request sender")
                if parent["reply_to"] is not None and self.one(
                    "SELECT 1 FROM events WHERE id=? AND reply_to IS NOT NULL", parent["reply_to"]
                ):
                    raise Problem(400, "Clarification chain reached its two-reply limit")
                if self.one("SELECT 1 FROM events WHERE reply_to=? AND sender=? AND kind='request'", reply, sender):
                    raise Problem(409, "Member already continued this request")
        result = self.db.execute("INSERT INTO events(room,sender,recipient,text,kind,key,reply_to,created) VALUES(?,?,?,?,?,?,?,?)",
                                 (room,sender,to,text,kind,key,reply,time.time()))
        self.changed.notify_all()
        return dict(id=result.lastrowid)

    def poll(self, token, query):
        try:
            after = int(query.get("after", ["0"])[0])
            timeout = float(query.get("timeout", ["25"])[0])
            if not 0 <= after < 2**63 or not math.isfinite(timeout) or timeout < 0:
                raise ValueError
        except ValueError:
            raise Problem(400, "Invalid after or timeout")
        deadline = time.monotonic() + min(timeout, 60.0)
        with self.changed:
            while True:
                user = self.member(token)
                binding = query.get("binding", [None])[0]
                if binding not in ("verified", "unbound", "verifying", "saved", "degraded"):
                    binding = None
                self.presence[user["id"]] = (time.time(), "skill", binding)
                rows = self.db.execute("""
                    SELECT e.id,e.sender,m.name AS sender_name,e.recipient AS "to",e.text,e.kind,e.reply_to,
                           CASE WHEN e.reply_to IS NULL THEN 0 WHEN p.reply_to IS NULL THEN 1 ELSE 2 END AS step
                    FROM events e JOIN members m ON m.id=e.sender
                    LEFT JOIN events p ON p.id=e.reply_to
                    WHERE e.room=? AND e.id>? AND e.sender!=? AND e.recipient IN ('*',?)
                    ORDER BY e.id LIMIT 64""",
                    (user["room"],max(after,user["joined_after"]),user["id"],user["id"]))
                events = [dict(row) for row in rows]
                remaining = deadline-time.monotonic()
                if events or remaining <= 0:
                    return dict(events=events)
                self.changed.wait(remaining)


class Handler(BaseHTTPRequestHandler):
    def asset(self, path):
        filename, mime = ASSETS[path]
        content = (WEB / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def setup(self):
        super().setup()
        self.connection.settimeout(20)

    def handle_api(self, method):
        try:
            url = urlsplit(self.path)
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            if method == "GET" and url.path in ASSETS:
                return self.asset(url.path)
            if method == "GET" and url.path == "/health":
                result = HEALTH
            elif method == "GET" and url.path == "/poll":
                result = self.server.relay.poll(token, parse_qs(url.query))
            elif method == "GET" and url.path == "/members":
                result = self.server.relay.request(url.path, {}, token)
            elif method == "POST" and url.path in ("/rooms","/join","/invite","/kick","/send","/snapshot",
                                                   "/pair","/unpair","/login-code","/login","/cancel-login","/dissolve"):
                if self.headers.get_content_type() != "application/json":
                    raise Problem(415, "Expected application/json")
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 256*1024:
                    raise Problem(413, "Invalid request size")
                body = json.loads(self.rfile.read(size).decode("utf-8"))
                if not isinstance(body, dict):
                    raise Problem(400, "Expected JSON object")
                if url.path == "/login":
                    result = self.server.relay.request(url.path, body, token, self.client_address[0])
                else:
                    result = self.server.relay.request(url.path, body, token)
            else:
                raise Problem(404, "Unknown endpoint")
            status = 200
        except Problem as exc:
            status, result = exc.status, dict(error=str(exc))
        except (ValueError, UnicodeError, RecursionError):
            status, result = 400, dict(error="Invalid input")
        except sqlite3.Error:
            status, result = 503, dict(error="Storage unavailable")
        payload = json.dumps(result, ensure_ascii=True).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            pass

    def do_GET(self):
        self.handle_api("GET")

    def do_POST(self):
        self.handle_api("POST")

    def log_message(self, fmt, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--lan", action="store_true")
    parser.add_argument("--db", type=Path, default=Path.home()/".lan-ai-chat"/"rooms.sqlite3")
    args = parser.parse_args()
    args.db.parent.mkdir(exist_ok=True, parents=True)
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.relay = Relay(str(args.db))
        if args.lan and args.bind == "127.0.0.1":
            from lan_address import maintain
            threading.Thread(target=maintain, args=(server,), daemon=True).start()
        print(f"Listening on http://{args.bind}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
