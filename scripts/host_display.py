"""Recover display receipts from a previously paired local Codex thread."""
import secrets

import chat
import codex_queue


def read_history(endpoint, session, marker=None):
    return codex_queue.history(endpoint, session, marker)


def contains(thread, session, marker):
    if thread.get("id") != session:
        return False
    for turn in thread.get("turns", []):
        if turn.get("status") != "completed":
            continue
        for item in turn.get("items", []):
            if (item.get("type") == "agentMessage" and not item.get("moderation")
                    and marker in item.get("text", "").splitlines()):
                return True
    return False


def reconcile(con, p, reply, session):
    endpoint = chat.get(con,"wake_endpoint")
    if session != chat.get(con,"wake_session") or not endpoint:
        return {"already_shown":False,"display_marker":None}
    key = (p["room_id"],p["member_id"],reply["id"],session)
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("""CREATE TABLE IF NOT EXISTS display_markers(room TEXT,member TEXT,event INTEGER,
            session TEXT,endpoint TEXT,marker TEXT,last_token TEXT,PRIMARY KEY(room,member,event,session,endpoint))""")
        existing = con.execute("""SELECT marker,last_token FROM display_markers
            WHERE room=? AND member=? AND event=? AND session=? ORDER BY rowid DESC LIMIT 1""",key).fetchone()
        marker = existing[0] if existing else "聊天室回执 " + secrets.token_hex(16)
        token = reply["delivery_token"]
        con.execute("INSERT OR REPLACE INTO display_markers VALUES(?,?,?,?,?,?,?)", (*key,endpoint,marker,token))
    shown = False
    if existing and existing[1] != token:
        try:
            shown = contains(read_history(endpoint,session,marker),session,marker)
        except (OSError,RuntimeError,ValueError,KeyError,TypeError,AttributeError):
            pass
    return {"already_shown":shown, "display_marker":marker}
