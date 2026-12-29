"""Durable delivery between the LAN listener and the user's active Agent session."""
import json
from contextlib import ExitStack, contextmanager
import uuid
import time
import urllib.error

import actions
import decisions
import approvals
import chat
import lifecycle


DISPLAY_LEASE = 90


def bound_session(con):
    """A saved endpoint from an older client is not proof of a successful handover."""
    if chat.get(con, "wake_generation"):
        return chat.get(con, "wake_session")
    return ""


def _delivery_schema(con):
    con.execute("CREATE TABLE IF NOT EXISTS request_claim(id INTEGER PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL)")
    con.execute("CREATE INDEX IF NOT EXISTS inbox_pending_request ON inbox(id) WHERE detail='host pending'")
    con.execute("""CREATE TABLE IF NOT EXISTS reply_display(
        id INTEGER PRIMARY KEY, token TEXT NOT NULL, expires REAL NOT NULL, shown INTEGER DEFAULT 0)""")
    con.execute("""CREATE INDEX IF NOT EXISTS inbox_reply_parent ON inbox(json_extract(event,'$.reply_to'))
        WHERE json_extract(event,'$.kind')='note'""")

    if chat.get(con,"claim_schema_version") != "3":
        with con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS request_token(id INTEGER PRIMARY KEY, token TEXT NOT NULL)")
            cols={r[1] for r in con.execute("PRAGMA table_info(request_claim)")}
            if "token" in cols:
                con.execute("INSERT OR REPLACE INTO request_token SELECT id,token FROM request_claim")
                con.execute("ALTER TABLE request_claim DROP COLUMN token")
            if "owner" not in cols:
                con.execute("ALTER TABLE request_claim ADD COLUMN owner TEXT NOT NULL DEFAULT 'legacy'")
            cols={r[1] for r in con.execute("PRAGMA table_info(reply_display)")}
            if "owner" not in cols:
                con.execute("ALTER TABLE reply_display ADD COLUMN owner TEXT NOT NULL DEFAULT 'legacy'")
            # A pre-upgrade watch may have passed its generation check before bind
            # committed. Its legacy SQL must fail before it can emit that event.
            for table in ("request_claim", "reply_display"):
                con.execute(f"""CREATE TRIGGER IF NOT EXISTS bound_only_{table}
                    BEFORE INSERT ON {table}
                    WHEN EXISTS (SELECT 1 FROM state WHERE k='wake_generation' AND v!='')
                    AND NEW.owner != 'wake:' || (SELECT v FROM state WHERE k='wake_session')
                    BEGIN SELECT RAISE(ABORT, 'watch handed off to socket'); END""")
            chat.put(con,"claim_schema_version",3)
    if chat.get(con, "display_queue_version") == "1":
        return
    # Both insert orders are possible: the remote member can answer before send returns.
    with con:
        con.execute("BEGIN IMMEDIATE")
        if chat.get(con, "display_queue_version") == "1":
            return
        con.execute("""CREATE TABLE IF NOT EXISTS display_queue(
            id INTEGER PRIMARY KEY, me TEXT NOT NULL, parent INTEGER NOT NULL, due REAL NOT NULL)""")
        con.execute("CREATE INDEX IF NOT EXISTS display_due ON display_queue(me,due,id)")
        con.execute("CREATE INDEX IF NOT EXISTS display_parent ON display_queue(me,parent,due,id)")
        match = """SELECT i.id,json_extract(i.event,'$.to'),q.id,0
                   FROM sent_requests q JOIN inbox i ON json_extract(i.event,'$.reply_to')=q.id
                   WHERE json_extract(i.event,'$.kind')='note' AND json_type(i.event,'$.reply_to')='integer'
                   AND i.id>q.id AND json_extract(i.event,'$.to')!='*'
                   AND json_extract(i.event,'$.sender')!=json_extract(i.event,'$.to')
                   AND (q.recipient='*' OR q.recipient=json_extract(i.event,'$.sender'))"""
        for table, key in (("inbox","i.id"), ("sent_requests","q.id")):
            con.execute(f"""CREATE TRIGGER IF NOT EXISTS queue_on_{table} AFTER INSERT ON {table}
                        BEGIN INSERT OR IGNORE INTO display_queue {match} AND {key}=NEW.id; END""")
        con.execute("INSERT OR IGNORE INTO display_queue " + match)
        con.execute("""UPDATE display_queue SET due=(SELECT expires FROM reply_display d WHERE d.id=display_queue.id)
                       WHERE id IN (SELECT id FROM reply_display WHERE shown=0)""")
        con.execute("DELETE FROM display_queue WHERE id IN (SELECT id FROM reply_display WHERE shown=1)")
        chat.put(con,"display_queue_version",1)


# The join also covers historical inboxes and replies received before send registration commits.
_REPLIES = """ FROM sent_requests q JOIN inbox i ON json_extract(i.event,'$.reply_to')=q.id
    LEFT JOIN reply_display d ON d.id=i.id
    WHERE json_extract(i.event,'$.kind')='note' AND json_type(i.event,'$.reply_to')='integer'
    AND i.id>q.id AND json_extract(i.event,'$.to')=:me AND json_extract(i.event,'$.sender')!=:me
    AND (q.recipient='*' OR q.recipient=json_extract(i.event,'$.sender')) """
_READY = " AND (d.id IS NULL OR (d.shown=0 AND d.expires<=:now)) "


def _claim(con, p, parent=None, limit=128, event_id=None, socket=False, session=None, owner="replies"):
    query = """SELECT i.id,i.event FROM display_queue k JOIN inbox i ON i.id=k.id
               WHERE k.me=:me AND k.due<=:now"""
    if parent is not None:
        query += " AND k.parent=:parent "
    if event_id is not None:
        query += " AND k.id=:event_id"
    query += " ORDER BY k.due,k.id LIMIT :limit"
    args = dict(me=p["member_id"], parent=parent, event_id=event_id, limit=limit, now=time.time())
    if not con.execute(query, args).fetchone():
        return []
    replies = []
    with con:
        con.execute("BEGIN IMMEDIATE")
        bound=bound_session(con)
        if _paused(con) or (socket and (not bound or session is not None and session!=bound)) or (bound and not socket):
            return []
        for eid, raw in con.execute(query, args).fetchall():
            token = uuid.uuid4().hex
            con.execute("INSERT OR REPLACE INTO reply_display(id,token,expires,owner) VALUES(?,?,?,?)",
                        (eid, token, args["now"] + DISPLAY_LEASE,"wake:"+bound if socket else owner))
            con.execute("UPDATE display_queue SET due=? WHERE id=?", (args["now"] + DISPLAY_LEASE,eid))
            event = json.loads(raw)
            question = con.execute("SELECT text FROM dialogue WHERE id=?",
                                   (event["reply_to"],)).fetchone()
            if not question and con.execute("SELECT 1 FROM sqlite_master WHERE name='outgoing'").fetchone():
                question = con.execute("SELECT substr(json_extract(payload,'$.text'),1,480) "
                                       "FROM outgoing WHERE sent_id=?", (event["reply_to"],)).fetchone()
            replies.append(dict(event, delivery_token=token, question=question[0] if question else None))
    return replies


def fence_transport(con):
    """Called inside the binding transaction after writing wake_session; never commit here."""
    session=bound_session(con)
    if not session:
        return
    chat.put(con,"watch_generation",uuid.uuid4().hex)
    con.execute("""DELETE FROM request_claim WHERE owner!=?
                   AND id IN (SELECT id FROM inbox WHERE detail='host pending')""", ("wake:"+session,))


def _paused(con):
    return chat.get(con,"stop")=="1" or chat.get(con,"health")=="membership revoked or unauthorized"


def wake_candidates(con, p, limit=32):
    _delivery_schema(con)
    if chat.get(con,"stop") == "1" or chat.get(con,"health") == "membership revoked or unauthorized":
        return []
    n = min(256,max(1,limit))
    now = time.time()
    rows = con.execute("""SELECT i.id FROM inbox i LEFT JOIN request_claim c ON c.id=i.id
        WHERE i.detail='host pending' AND (c.id IS NULL OR c.expires<=?)
        ORDER BY i.id LIMIT ?""",(now,n))
    result = [{"id":i,"kind":"request"} for i, in rows]
    rows = con.execute("SELECT id FROM display_queue WHERE me=? AND due<=? ORDER BY due,id LIMIT ?",
                       (p["member_id"],now,n))
    result.extend({"id":i,"kind":"reply"} for i, in rows)
    return sorted(result,key=lambda item:item["id"])[:n]


def _take_request(con,p,eid,owner,session=None):
    with con:
        con.execute("BEGIN IMMEDIATE")
        bound=bound_session(con)
        if _paused(con) or (owner=="wake" and (not bound or session is not None and session!=bound)) or (bound and owner!="wake"):
            return []
        row=con.execute("""SELECT i.event FROM inbox i LEFT JOIN request_claim c ON c.id=i.id
            WHERE i.id=? AND i.detail='host pending' AND (c.id IS NULL OR c.expires<=?)""",
            (eid,time.time())).fetchone()
        if not row:
            return []
        event=json.loads(row[0])
        if event.get("kind")!="request" or not visible(p,event):
            return []
        token=uuid.uuid4().hex
        con.execute("INSERT OR REPLACE INTO request_claim(id,owner,expires) VALUES(?,?,?)",(eid,("wake:"+bound if owner=="wake" else owner),time.time()+DISPLAY_LEASE))
        con.execute("INSERT OR REPLACE INTO request_token VALUES(?,?)",(eid,token))
        return [dict(event,context=chat.history(con,event),delivery_token=token,event_key=_event_key(p,eid,"request"))]


def _event_key(p,eid,kind):
    return f"{p.get('room_id','')}:{p['member_id']}:{kind}:{eid}"


def event_state(con,p,event_id):
    _delivery_schema(con)
    pending = con.execute("SELECT event,detail FROM inbox WHERE id=?",(event_id,)).fetchone()
    if not pending or not visible(p,json.loads(pending[0])):
        return {"id":event_id,"status":"nonexistent"}
    event=json.loads(pending[0])
    kind="request" if event["kind"]=="request" else "reply"
    info = dict(id=event_id, kind=kind, event_key=_event_key(p,event_id,kind),
                detail=pending[1], owner=None, lease_expires_at=None)
    if kind=="request":
        complete=pending[1]!="host pending"
        lease=con.execute("SELECT expires,owner FROM request_claim WHERE id=?",(event_id,)).fetchone()
    else:
        display=con.execute("SELECT d.shown,d.expires,d.owner "+_REPLIES+" AND i.id=:id",dict(me=p["member_id"],id=event_id)).fetchone()
        if not display:
            return {"id":event_id,"status":"nonexistent"}
        complete=bool(display[0])
        info["shown"]=complete
        lease=(display[1],display[2]) if display[1] is not None else None
    if lease:
        info.update(owner=lease[1],lease_expires_at=lease[0])
    if complete:
        return dict(info,status="completed")
    if lease and lease[0]>time.time():
        return dict(info,status="leased",expires_at=lease[0])
    return dict(info,status="available")


def host_event(con,p,event_id,kind,session=None):
    _delivery_schema(con)
    result={"events":[],"replies":[]}
    if chat.get(con,"stop") == "1" or chat.get(con,"health") == "membership revoked or unauthorized":
        return dict(result,status="stopped")
    if not bound_session(con):
        return dict(result,status="unbound")
    if session is not None and session!=bound_session(con):
        return dict(result,status="session_mismatch")
    if kind not in ("request","reply"):
        raise ValueError("Expected request or reply")
    state=event_state(con,p,event_id)
    if state.get("kind",kind)!=kind:
        return dict(result,status="wrong_kind")
    if state["status"]!="available":
        return dict(result,**state)
    if kind=="request":
        result["events"]=_take_request(con,p,event_id,"wake",session=session)
    else:
        result["replies"]=_claim(con,p,event_id=event_id,limit=1,socket=True,session=session)
    delivered=result["events"] or result["replies"]
    if not delivered:
        if session is not None and session!=bound_session(con):
            return dict(result,status="session_mismatch")
        if _paused(con) or not bound_session(con):
            return dict(result,status="stopped" if _paused(con) else "unbound")
        return dict(result,**event_state(con,p,event_id))
    _delivered(con,delivered[0],kind)
    delivered[0]["event_key"]=state["event_key"]
    return dict(result,status="delivered",event_key=state["event_key"])


def _remember_displayed_reply(con, member_id, event_id):
    """Complete a remembered direct question only after its reply was shown."""
    row = con.execute("""
        SELECT i.event FROM inbox i
        JOIN dialogue q ON q.id = json_extract(i.event, '$.reply_to')
        WHERE i.id = ? AND q.kind = 'request' AND q.sender = ?
          AND q.peer = q.recipient AND q.recipient != '*'
          AND q.recipient = json_extract(i.event, '$.sender')
          AND json_extract(i.event, '$.to') = ?
          AND json_extract(i.event, '$.kind') = 'note'""",
        (event_id, member_id, member_id)).fetchone()
    if row:
        event = json.loads(row[0])
        text = event.get("text")
        if isinstance(text, str):
            chat.remember(con, event_id, event["sender"], event["sender"], member_id, "note", text)


def ack_reply(con, p, event_id, delivery_token):
    _delivery_schema(con)
    with con:
        con.execute("BEGIN IMMEDIATE")
        entry = con.execute("SELECT d.token,d.shown,d.owner " + _REPLIES + " AND i.id=:id",
                            dict(me=p["member_id"], id=event_id)).fetchone()
        if not entry or not delivery_token or entry[0] != delivery_token:
            raise ValueError("回执尚未领取或已由另一个领取凭证接管。")
        if entry[2].startswith("wake:") and entry[2]!="wake:"+bound_session(con) and not entry[1]:
            raise ValueError("此回执属于另一个桌面会话。")
        if not entry[1]:
            _remember_displayed_reply(con, p["member_id"], event_id)
            chat.put(con,"last_ack_id",event_id)
            chat.put(con,"last_ack_at",time.time())
        con.execute("UPDATE reply_display SET shown=1 WHERE id=?", (event_id,))
        con.execute("DELETE FROM display_queue WHERE id=?", (event_id,))
    return {"id": event_id, "displayed": True}


def delivery_stats(con, p):
    _delivery_schema(con)
    rows = con.execute("""SELECT CASE WHEN d.shown=1 THEN 'displayed_replies'
        WHEN d.expires>:now THEN 'claimed_replies' ELSE 'pending_replies' END,COUNT(*)"""
        + _REPLIES + " GROUP BY 1", dict(me=p["member_id"], now=time.time()))
    result = dict(pending_replies=0, claimed_replies=0, displayed_replies=0)
    result.update(rows)
    result["pending_requests"], result["outbox"] = con.execute("""SELECT
        COUNT(CASE WHEN detail='host pending' THEN 1 END),
        COUNT(CASE WHEN detail='host outbox' THEN 1 END) FROM inbox""").fetchone()
    result["claimed_requests"] = con.execute("""SELECT count(*) FROM request_claim c JOIN inbox i
        ON c.id=i.id WHERE i.detail='host pending' AND c.expires>?""",(time.time(),)).fetchone()[0]
    for key in ("last_host_event_id","last_host_event_kind","last_host_event_at",
                "last_completed_request_id","last_completed_request_at","last_ack_id","last_ack_at"):
        result[key] = chat.get(con,key) or None
    return result


def _delivered(con, event, kind):
    with con:
        chat.put(con,"last_host_event_id",event["id"])
        chat.put(con,"last_host_event_kind",kind)
        chat.put(con,"last_host_event_at",time.time())


def collect_replies(con, p, event_id, wait, count):
    if wait < 0 or count < 1:
        raise ValueError("等待秒数须非负，人数须大于零。")
    if not con.execute("SELECT 1 FROM sent_requests WHERE id=?", (event_id,)).fetchone():
        raise ValueError("未找到此成员发出的对应问题。")
    _delivery_schema(con)
    end = time.monotonic() + wait
    while True:
        if bound_session(con):
            return {"event_id":event_id,"complete":False,"replies":[],"status":"handoff"}
        complete = con.execute("SELECT COUNT(DISTINCT json_extract(i.event,'$.sender')) " +
            _REPLIES + " AND q.id=:id", dict(me=p["member_id"], id=event_id)).fetchone()[0] >= count
        if complete or time.monotonic() >= end or chat.get(con, "stop") == "1":
            return {"event_id": event_id, "complete": complete, "replies": _claim(con, p, event_id)}
        time.sleep(min(.25, max(0, end - time.monotonic())))


def visible(p, event):
    return (event.get("to") in ("*", p["member_id"]) and event.get("sender")
            and event["sender"] != p["member_id"] and event.get("kind") in ("request", "note"))


def receive(folder, con, p, event):
    eid = event["id"]
    with con:
        if visible(p, event):
            status = "host pending" if event["kind"] == "request" else "received"
            con.execute("INSERT OR IGNORE INTO inbox VALUES(?,?,NULL,?)", (eid, json.dumps(event), status))
        chat.put(con, "cursor", max(eid, int(chat.get(con, "cursor", "0"))))


def flush(folder, con, p):
    rows = con.execute("SELECT id,event,reply FROM inbox WHERE detail='host outbox' ORDER BY id LIMIT 16").fetchall()
    for eid, raw_event, raw_job in rows:
        if _paused(con):
            return
        job = json.loads(raw_job)
        event = json.loads(raw_event)
        try:
            sent = chat.api(p, "/send", job["send"])
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 401, 403, 404, 409, 410, 422):
                return
            status = "delivery rejected HTTP " + str(exc.code)
        except (OSError, ValueError):
            return
        else:
            status = job["detail"]
            if job["send"]["kind"] == "request":
                # Replies to clarification steps are also addressed to a question we sent.
                with con:
                    con.execute("INSERT OR IGNORE INTO sent_requests VALUES(?,?)",
                                (sent["id"], job["send"]["to"]))
            if status == "answer" and event["to"] != "*" and not event.get("reply_to"):
                with con:
                    chat.remember(con, eid, event["sender"], event["sender"], event["to"], "request", event["text"])
                    chat.remember(con, sent["id"], event["sender"], p["member_id"], event["sender"], "note", job["send"]["text"])
        with con:
            con.execute("UPDATE inbox SET detail=? WHERE id=? AND detail='host outbox'", (status, eid))


def is_waiting(folder):
    try:
        with chat.guard(folder, "host-waiter"):
            return False
    except BlockingIOError:
        return True


@contextmanager
def watch_owner(folder, con, session, reconnect):
    generation = uuid.uuid4().hex
    with ExitStack() as locks:
        with chat.guard(folder, "host-registration"):
            try:
                locks.enter_context(chat.guard(folder, "host-waiter"))
            except BlockingIOError:
                if not reconnect or not session or chat.get(con, "watch_session") != session:
                    raise ValueError("已有值守。请在原对话中使用相同的本机会话标识重连。") from None
                # Signal the existing owner before waiting for its OS lock.
                with con:
                    chat.put(con, "watch_generation", generation)
                deadline = time.monotonic() + 4
                while True:
                    try:
                        locks.enter_context(chat.guard(folder, "host-waiter"))
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise ValueError("上个值守仍在释放连接，请稍后重连。") from None
                        time.sleep(.05)
            with con:
                chat.put(con, "watch_session", session or "")
                chat.put(con, "watch_generation", generation)
        try:
            yield generation
        finally:
            with con:
                chat.put(con, "watch_session", "")


def watch(folder, con, p, emit, *, reconnect=False, session=None):
    """A lease defines the retry window, even if newer IDs have been seen."""
    _delivery_schema(con)
    if bound_session(con):
        emit({"events":[],"status":"handoff"})
        return
    with watch_owner(folder, con, session, reconnect) as generation, lifecycle.track(con,"watch") as run:
        with con:
            if not bound_session(con):
                con.execute("DELETE FROM request_claim WHERE owner='watch'")
        try:
            while True:
                if bound_session(con):
                    run.reason="handoff"
                    emit({"events":[],"status":"handoff"})
                    return
                if chat.get(con, "watch_generation") != generation:
                    run.reason = "replaced"
                    emit({"events": [], "status": "replaced"})
                    return
                if chat.get(con, "stop") == "1":
                    run.reason = "stopped"
                    emit({"events": [], "status": "stopped"})
                    return
                if chat.get(con, "health") == "membership revoked or unauthorized":
                    run.reason = "revoked"
                    emit({"events": [], "status": "revoked"})
                    return
                row = con.execute("""SELECT i.id FROM inbox i LEFT JOIN request_claim c ON c.id=i.id
                    WHERE i.detail='host pending' AND (c.id IS NULL OR c.expires<=?)
                    ORDER BY i.id LIMIT 1""",(time.time(),)).fetchone()
                if row is None:
                    claimed = _claim(con, p, limit=1, owner="watch")
                    if claimed:
                        emit({"events": [], "replies": claimed})
                        _delivered(con,claimed[0],"reply")
                        continue
                    time.sleep(.3)
                    continue
                eid = row[0]
                events = _take_request(con,p,eid,"watch")
                if events:
                    emit({"events":events})
                    _delivered(con,events[0],"request")
        except (BrokenPipeError, ConnectionResetError):
            run.reason = "output_closed"
            return
        finally:
            with con:
                if not bound_session(con):
                    con.execute("DELETE FROM request_claim WHERE owner='watch'")


def next_event(folder, con, p, wait):
    if wait < -1:
        raise ValueError("wait must be -1 or non-negative")
    end = None if wait == -1 else time.monotonic() + wait
    _delivery_schema(con)
    if bound_session(con):
        return {"events": [], "status": "handoff"}
    with chat.guard(folder, "host-waiter"), lifecycle.track(con,"next") as run:
        first = True
        while True:
            if bound_session(con):
                run.reason="handoff"
                return {"events":[],"status":"handoff"}
            if chat.get(con, "stop") == "1":
                run.reason = "stopped"
                return {"events": [], "status": "stopped"}
            if chat.get(con, "health") == "membership revoked or unauthorized":
                run.reason = "revoked"
                return {"events": [], "status": "revoked"}
            if first:
                flush(folder, con, p)
                first = False
                continue
            row = con.execute("""SELECT i.id FROM inbox i LEFT JOIN request_claim c ON c.id=i.id
                WHERE i.detail='host pending' AND (c.id IS NULL OR c.expires<=?)
                ORDER BY i.id LIMIT 1""",(time.time(),)).fetchone()
            if row:
                events=_take_request(con,p,row[0],"next")
                if events:
                    run.reason="delivered"
                    _delivered(con,events[0],"request")
                    return {"events":events}
            if end is not None and time.monotonic() >= end:
                run.reason = "timeout"
                return {"events": []}
            time.sleep(.3 if end is None else min(.3, max(0, end - time.monotonic())))


def respond(folder, con, p, a):
    fields = {"silent": (), "answer": ("text",), "clarify": ("text",),
              "write": ("path", "content"), "delete": ("path",)}
    if a.action not in fields:
        raise ValueError("Unknown response action")
    _delivery_schema(con)
    decision = decisions.validate({"action": a.action, **{k: getattr(a, k) for k in fields[a.action]}})
    # A single winning decision per event. The same decision is safe to replay.
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT event,detail,reply FROM inbox WHERE id=?", (a.id,)).fetchone()
        if not row:
            raise ValueError("Unknown message")
        event, detail, raw_job = json.loads(row[0]), row[1], row[2]
        if not visible(p, event) or event["kind"] != "request":
            raise ValueError("Only addressed requests can receive a response")
        if _paused(con) and detail == "host pending":
            raise ValueError("成员已停用，请求未办理。")
        token=getattr(a,"token",None)
        session=bound_session(con)
        # An expired lease can be taken over. Until takeover, the current token still
        # owns the single atomic decision, including a slow read-only investigation.
        if session or token:
            _lease=con.execute("SELECT c.owner,t.token,c.expires FROM request_claim c JOIN request_token t ON t.id=c.id WHERE c.id=?",(a.id,)).fetchone()
            if (not _lease or not token or token!=_lease[1]
                    or (session and _lease[0]!="wake:"+session)):
                raise ValueError("请求领取凭证已失效，请由当前桌面会话重新领取。")
        if detail != "host pending":
            if not raw_job or json.loads(raw_job).get("decision") != decision:
                raise ValueError("This message has already been handled")
            job = json.loads(raw_job)
        else:
            chat.put(con,"last_completed_request_id",a.id)
            chat.put(con,"last_completed_request_at",time.time())
            job = {"decision": decision, "detail": a.action}
            kind = "note"
            text = decision.get("text")
            step = event.get("step", 2 if event.get("reply_to") else 0)
            if a.action == "clarify" and step == 0:
                kind = "request"
                text = "原问题\n" + event["text"][:1500] + "\n请补充\n" + text[:1500]
            elif a.action == "answer" and step == 1:
                kind = "request"
                text = event["text"][:1800] + "\n提问方补充\n" + text[:1800]
            elif a.action == "clarify":
                text = "需要用户补充：" + text
            elif a.action in ("write", "delete"):
                try:
                    proposal = actions.prepare(p["workspace"], decision)
                except (OSError, ValueError, RuntimeError):
                    text = "无法创建操作提案，文件未更改。"
                    job["detail"] = "proposal rejected"
                else:
                    ticket = approvals.enqueue(folder, event, proposal)
                    text = "此操作正在等待接收方用户在本机确认。"
                    job.update(detail="pending approval " + ticket, approval_id=ticket)
            if text:
                job["send"] = {"to": event["sender"], "kind": kind, "text": text,
                               "key": "reply-" + str(a.id), "reply_to": a.id}
            con.execute("UPDATE inbox SET reply=?,detail=? WHERE id=?", (json.dumps(job),
                        "host outbox" if text else job["detail"], a.id))
    flush(folder, con, p)
    status = con.execute("SELECT detail FROM inbox WHERE id=?", (a.id,)).fetchone()[0]
    result = {"id": a.id, "status": status}
    if "approval_id" in job:
        result["approval_id"] = job["approval_id"]
    return result
