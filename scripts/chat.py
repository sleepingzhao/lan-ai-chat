"""LAN room member commands. Python 3.10+; no third party dependencies."""
import argparse
import contextlib
import lifecycle
import getpass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid


def dump(value):
    # Escape characters only if this terminal's code page cannot display them.
    encoding = sys.stdout.encoding or "utf-8"
    rendered = json.dumps(value, ensure_ascii=False, indent=2)
    if not sys.stdout.isatty() and hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write((rendered + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        return
    print(rendered.encode(encoding, errors="backslashreplace").decode(encoding), flush=True)


def emit_event(value):
    """One flushed JSON record per event, including over redirected Windows pipes."""
    line = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    print(line, flush=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(profile, route, data=None, timeout=12):
    headers = {"Content-Type": "application/json"}
    if "token" in profile:
        headers["Authorization"] = "Bearer " + profile["token"]
    req = urllib.request.Request(profile["server"].rstrip("/") + route, headers=headers,
                                 data=json.dumps(data).encode() if data is not None else None)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        return json.load(resp)


def db(folder):
    con = sqlite3.connect(folder / "client.sqlite", timeout=10)
    con.execute("CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY,v TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY,event TEXT,reply TEXT,detail TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS sent_requests(id INTEGER PRIMARY KEY, recipient TEXT NOT NULL)")
    con.execute("""CREATE TABLE IF NOT EXISTS dialogue(
        id INTEGER PRIMARY KEY, peer TEXT, sender TEXT, recipient TEXT, kind TEXT, text TEXT)""")
    con.execute("CREATE INDEX IF NOT EXISTS dialogue_peer_id ON dialogue(peer,id)")
    return con


def get(con, k, default=""):
    row = con.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
    return row[0] if row else default


def put(con, k, v):
    con.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (k, str(v)))


@contextlib.contextmanager
def guard(folder, name):
    with (folder / (name + ".lock")).open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BlockingIOError(name + " already active") from exc
        yield


def running(folder, lock="listener"):
    try:
        with guard(folder, lock):
            return False
    except BlockingIOError:
        return True


def save_profile(folder, profile):
    temp = folder / (".profile-" + uuid.uuid4().hex)
    with temp.open("x", encoding="utf-8") as f:
        json.dump(profile, f)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(folder / "profile.json")


def start(folder, con, *, resume=False):
    import service
    return service.ensure(folder, con, resume=resume)


def remember(con, eid, peer, sender, recipient, kind, text):
    if peer == "*" or len(text) > 480 or text.startswith("/propose "):
        return
    con.execute("INSERT OR IGNORE INTO dialogue VALUES(?,?,?,?,?,?)",
                (eid, peer, sender, recipient, kind, text))


def history(con, event):
    if event["to"] == "*" or event.get("reply_to"):
        return []
    rows = con.execute("""SELECT sender,recipient,kind,text FROM dialogue
        WHERE peer=? AND id<? ORDER BY id DESC LIMIT 4""", (event["sender"], event["id"]))
    return [dict(sender=s, to=r, kind=k, text=t) for s, r, k, t in reversed(rows.fetchall())]


def person(p, name):
    matches = [m for m in api(p, "/members")["members"]
               if name in (m["name"], m["member_id"])]
    if len(matches) != 1:
        raise ValueError("Member name or ID must match one active member")
    return matches[0]["member_id"]


def main():
    if os.name != "nt":
        os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--room-id")
    parser.add_argument("--member-id", help="Local identity for a reminder in a shared room")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("web").add_argument("--open", action="store_true")
    for cmd, specific in (("create", "room"), ("join", "invite")):
        s = sub.add_parser(cmd)
        s.add_argument("--" + specific, required=True)
        for flag in ("server", "name", "role", "workspace"):
            s.add_argument("--" + flag)
    sub.add_parser("invite").add_argument("--name", required=True)
    sub.add_parser("kick").add_argument("--member", required=True)
    s = sub.add_parser("send")
    for flag in ("to", "text"):
        s.add_argument("--" + flag, required=True)
    s.add_argument("--kind", choices=["note", "request"], default="request")
    s.add_argument("--key", default=None)
    sub.add_parser("inbox").add_argument("--limit", type=int, default=50)
    sub.add_parser("next").add_argument("--wait", type=int, default=-1)
    s = sub.add_parser("watch", help="Continuously stream addressed requests as NDJSON until stopped")
    s.add_argument("--reconnect", action="store_true", help="Reattach from the same local Agent chat")
    s.add_argument("--session", default=os.environ.get("CODEX_THREAD_ID"))
    s = sub.add_parser("respond")
    s.add_argument("id", type=int)
    s.add_argument("--action", choices=["silent", "answer", "clarify", "write", "delete"], required=True)
    s.add_argument("--token", help="Delivery token returned with this request")
    for flag in ("text", "path", "content"):
        s.add_argument("--" + flag)
    s = sub.add_parser("replies")
    s.add_argument("event_id", type=int)
    s.add_argument("--wait", type=int, default=30)
    s.add_argument("--count", type=int, default=1)
    s = sub.add_parser("ack")
    s.add_argument("id", type=int)
    s.add_argument("--token", required=True)
    s = sub.add_parser("host-bind", help="Bind to the app-server that owns this local Codex chat")
    s.add_argument("--endpoint", help="Local host endpoint, defaults to the supplied or saved endpoint")
    s.add_argument("--session", default=os.environ.get("CODEX_THREAD_ID"))
    s = sub.add_parser("host-event", help="Consume a pending local wake-up by event ID")
    s.add_argument("id", type=int)
    s.add_argument("--kind", choices=["request", "reply"], required=True)
    s.add_argument("--session", default=os.environ.get("CODEX_THREAD_ID"),
                   help="Local Codex thread consuming this reminder")
    sub.add_parser("status").add_argument("--event", type=int, help="Inspect one local delivery by ID")
    sub.add_parser("host-confirm", help="Confirm a binding probe delivered to this thread").add_argument("proof")
    sub.add_parser("history").add_argument("--limit", type=int, default=20)
    sub.add_parser("review").add_argument("approval_id")
    sub.add_parser("preview").add_argument("approval_id")
    s = sub.add_parser("confirm")
    s.add_argument("approval_id")
    s.add_argument("--code", required=True)
    s.add_argument("--decision", choices=["approve", "deny"], required=True)
    for flag in ("start", "recover", "stop", "listen", "supervise", "pending", "members", "rooms"):
        sub.add_parser(flag)
    a = parser.parse_args()
    import memberships
    import host_mailbox
    invited_room = None
    if a.cmd == "web":
        import relay_setup
        url = relay_setup.ensure_relay()
        listeners = []
        if url == relay_setup.DEFAULT_SERVER:
            for entry in memberships.rooms():
                if entry["server"] != url:
                    continue
                local = Path(entry["profile"])
                with contextlib.closing(db(local)) as con:
                    # Resume only previous local receivers. Never rebind or undo a stop.
                    listeners.append({"room": entry["room"], **start(local, con)})
        if a.open:
            import webbrowser
            webbrowser.open(url)
        dump({"url": url, "listeners": listeners})
        return
    if a.cmd == "join":
        from relay_setup import DEFAULT_SERVER, local_invitation
        a.invite, invite_server, invited_room = memberships.invitation(a.invite)
        if a.server and invite_server and a.server.rstrip("/") != invite_server.rstrip("/"):
            raise ValueError("服务地址与邀请不一致。")
        a.server = a.server or invite_server
        if local_invitation(a.server, a.invite):
            a.server = DEFAULT_SERVER
    if a.cmd == "rooms":
        dump([{**r, "listener_running": running(Path(r["profile"])),
               "host_waiting": host_mailbox.is_waiting(Path(r["profile"]))} for r in memberships.rooms()])
        return
    folder = memberships.select_profile(a.profile, a.cmd, a.room if a.cmd == "create" else a.room_id,
                                        getattr(a, "invite", None), getattr(a, "server", None), a.member_id)
    config = folder / "profile.json"
    if a.cmd in ("create", "join"):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with guard(folder, "registration"):
            if config.exists():
                existing = json.loads(config.read_text(encoding="utf-8"))
                if (a.cmd != "join" or existing.get("invite_hash") != hashlib.sha256(a.invite.encode()).hexdigest()
                        or (a.server and a.server.rstrip("/") != existing["server"].rstrip("/")
                            and a.server != existing.get("invited_via"))):
                    raise ValueError("此目录已关联其他成员。")
                with contextlib.closing(db(folder)) as con:
                    dump({"room_id": existing["room_id"], "member_id": existing["member_id"],
                          "reused": True, **activate(folder, con)})
                return
            root = Path(a.workspace or Path.cwd()).expanduser().resolve(strict=True)
            if not root.is_dir():
                raise ValueError("Workspace must be an existing directory")
            from relay_setup import ensure_relay
            server = ensure_relay(a.server)
            p = dict(server=server, workspace=str(root))
            if a.cmd == "join":
                p["invite_hash"] = hashlib.sha256(a.invite.encode()).hexdigest()
                p["invited_via"] = invite_server
            identity = (api(p, "/rooms", {"room": a.room, "name": a.name or getpass.getuser(), "client":"skill"}) if a.cmd == "create"
                        else api(p, "/join", {"invite": a.invite, "client":"skill"}))
            if identity.get("parent_id"):
                p["parent_id"] = identity["parent_id"]
                p["agent_name"] = identity["agent_name"]
            p.update({k: identity[k] for k in ("token", "room_id", "member_id")})
            p["name"] = identity.get("name") or a.name or getpass.getuser()
            p["role"] = a.role or p["name"]
            p["room"] = identity.get("room_name") or getattr(a, "room", None) or invited_room or p["room_id"]
            save_profile(folder, p)
        with contextlib.closing(db(folder)) as con:
            dump({"room_id": p["room_id"], "member_id": p["member_id"], **activate(folder, con)})
        return
    p = json.loads(config.read_text(encoding="utf-8"))
    if a.cmd in ("pending", "review", "preview", "confirm"):
        import approvals
        if a.cmd == "pending":
            approvals.pending(folder)
        elif a.cmd == "preview":
            dump(approvals.preview(folder, a.approval_id))
        elif a.cmd == "confirm":
            with contextlib.closing(db(folder)) as con:
                activate(folder,con)
            dump(approvals.confirm(folder, a.approval_id, a.code, a.decision))
        else:
            approvals.review(folder, a.approval_id)
        return
    with contextlib.closing(db(folder)) as con:
        run_member_command(a, folder, con, p)


def activate(folder, con, *, resume=False):
    """Start receiving even if this host cannot bind its current thread."""
    import host_wake
    if get(con, "stop") != "1" and get(con,"health") != "membership revoked or unauthorized":
        host_wake.automatic(con, current=True, force=not running(folder))
    result = start(folder, con, resume=resume)
    if result["listener"] == "running" and not get(con,"wake_session") and not get(con,"wake_candidate"):
        host_wake.automatic(con, current=True)
    result["host_wake"] = host_wake.status(con)
    return result


def run_member_command(a, folder, con, p):
    import host_mailbox
    import host_wake
    import service
    import outbox
    if a.cmd in ("invite","members","kick","send"):
        activate(folder,con)
    elif a.cmd in ("watch","next","respond","ack","host-event") and not running(folder):
        start(folder,con)
    if a.cmd == "watch":
        endpoint = os.environ.get("LAN_AI_CHAT_CODEX_ENDPOINT")
        if a.reconnect:
            host_wake.reconnect(con,a.session,endpoint)
        elif not host_mailbox.bound_session(con) and get(con, "wake_session"):
            host_wake.upgrade_binding(con)
        host_mailbox.watch(folder, con, p, emit_event, reconnect=a.reconnect, session=a.session)
    elif a.cmd in ("next", "respond"):
        if a.cmd == "next":
            dump(host_mailbox.next_event(folder, con, p, a.wait))
        else:
            if a.action == "write" and a.content is None:
                raise ValueError("写入提案需要完整的目标内容。")
            dump(host_mailbox.respond(folder, con, p, a))
    elif a.cmd == "listen":
        service.listen(folder, con, p)
    elif a.cmd == "supervise":
        service.supervise(folder, con)
    elif a.cmd in ("start", "recover"):
        dump(activate(folder, con, resume=a.cmd == "start"))
    elif a.cmd == "stop":
        with service.launch_lock(folder), con:
            put(con, "replacing", 0)
            put(con, "stop", 1)
        dump({"listener": "stopping" if running(folder) else "stopped", "host_waiting": host_mailbox.is_waiting(folder)})
    elif a.cmd == "status":
        if a.event is not None:
            event = host_mailbox.event_state(con, p, a.event)
            kind = event.get("kind")
            event["delivery"] = host_wake.event_status(con, a.event, kind) if kind else None
            dump(event)
            return
        listener, waiter = running(folder), host_mailbox.is_waiting(folder)
        process = service.status(folder,con,listener,waiter)
        stats = {**host_mailbox.delivery_stats(con,p), **outbox.summary(con)}
        link = host_wake.status(con)
        if link["configured"]:
            with con:
                host_wake.migrate(con)
        dump({"running": listener, "listener_running": listener, "host_waiting": waiter,
              "stop_requested": get(con,"stop")=="1" and get(con,"replacing")!="1",
              **process, "delivery":stats, "host_wake":link,
              "agent_state":host_wake.consumer_state(con,process,link,stats,waiter),
              "last_poll_at": get(con, "last_poll_at") or None, "last_retry_at": get(con, "last_retry_at") or None,
              "cursor": get(con, "cursor", "0"),
              "room_id": p["room_id"], "member_id": p["member_id"]})
    elif a.cmd == "replies":
        dump(host_mailbox.collect_replies(con, p, a.event_id, a.wait, a.count))
    elif a.cmd == "ack":
        dump(host_mailbox.ack_reply(con, p, a.id, a.token))
    elif a.cmd == "host-bind":
        import codex_queue
        endpoint = a.endpoint or os.environ.get("LAN_AI_CHAT_CODEX_ENDPOINT") or codex_queue.LOCAL
        if not a.session:
            raise ValueError("宿主未提供本机会话标识，无法绑定原对话。")
        try:
            host_wake.configure(con, a.session, endpoint)
        except host_wake.TargetNotLoaded:
            if endpoint == codex_queue.LOCAL:
                raise
            host_wake.request_probe(con, a.session, endpoint, p)
            dump({"binding_state": "awaiting_callback"})
            return
        dump({**host_wake.status(con), **start(folder, con)})
    elif a.cmd == "host-confirm":
        host_wake.confirm_probe(con, a.proof)
        dump({**host_wake.status(con), **start(folder, con)})
    elif a.cmd == "host-event":
        if not a.session:
            raise ValueError("当前宿主未提供 CODEX_THREAD_ID，请传入提醒中的 --session。")
        local_session = os.environ.get("CODEX_THREAD_ID")
        if local_session and local_session != a.session:
            dump({"events": [], "replies": [], "status": "session_mismatch"})
            return
        if a.session == get(con, "wake_session") and not host_mailbox.bound_session(con):
            host_wake.upgrade_binding(con)
        result = host_mailbox.host_event(con, p, a.id, a.kind, session=a.session)
        if result["replies"]:
            import host_display
            reply = result["replies"][0]
            display = host_display.reconcile(con, p, reply, a.session)
            if display["already_shown"]:
                host_mailbox.ack_reply(con, p, a.id, reply["delivery_token"])
                result.update(status="completed", replies=[], recovered_display=True)
            else:
                reply["display_marker"] = display["display_marker"]
        elif result["status"] == "leased":
            result["delivery"] = host_wake.event_status(con, a.id, a.kind)
        dump(result)
    elif a.cmd == "history":
        dump(lifecycle.history(con, a.limit))
    elif a.cmd == "inbox":
        rows = con.execute("SELECT event,detail FROM (SELECT id,event,detail FROM inbox ORDER BY id DESC LIMIT ?) ORDER BY id",
                           (max(1, min(1000, a.limit)),))
        dump([{**json.loads(ev), "local_status": detail} for ev, detail in rows])
    elif a.cmd == "invite":
        invitation = api(p, "/invite", {"name": a.name})
        room = p.get("room") or p["room_id"]
        server = invitation.get("lan_url") or p["server"]
        join_text = f"请使用局域网 AI 聊天室，作为「{a.name}」加入「{room}」。服务地址 {server}，邀请码 {invitation['invite']}"
        dump({"server": server, "name": a.name, **invitation, "join_text": join_text})
    elif a.cmd == "members":
        dump(api(p, "/members"))
    elif a.cmd == "kick":
        dump(api(p, "/kick", {"member_id": person(p, a.member)}))
    elif a.cmd == "send":
        sent = outbox.send(con,p,a.to,a.kind,a.text,a.key)
        dump({**sent, "host_wake":host_wake.status(con)})


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError, sqlite3.Error) as exc:
        sys.exit(str(exc))
