"""Durable local-user sends. The relay deduplicates retries by sender and key."""

import json
import time
import urllib.error
import uuid

import chat
import host_mailbox


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS outgoing(
        key TEXT PRIMARY KEY, payload TEXT NOT NULL, due REAL NOT NULL,
        failures INTEGER NOT NULL, error TEXT, sent_id INTEGER, rejected INTEGER DEFAULT 0)""")
    con.execute("CREATE INDEX IF NOT EXISTS outgoing_sent ON outgoing(sent_id)")


def recipient(con, profile, name):
    if name == "*":
        return "*"
    try:
        members = chat.api(profile, "/members")["members"]
    except urllib.error.HTTPError:
        raise
    except OSError:
        # Retry only the known member ID. Never map a name to a new user on reconnect.
        members = json.loads(chat.get(con, "member_cache", "[]"))
        if not members:
            raise ValueError("当前离线，尚无该房间的成员记录，消息未发送。") from None
    else:
        with con:
            chat.put(con, "member_cache", json.dumps(members))
    matches = [m["member_id"] for m in members if name in (m["name"], m["member_id"])]
    if len(matches) != 1 or matches[0] == profile["member_id"]:
        raise ValueError("请指定房间中的另一位成员或全体。")
    return matches[0]


def send(con, profile, name, kind, text, key=None):
    if host_mailbox._paused(con):
        raise ValueError("值守已停止或成员身份失效，消息未发送。")
    schema(con)
    key = key or uuid.uuid4().hex
    if not text.strip() or len(text) > 16384 or len(key) > 128 or not key.strip():
        raise ValueError("发言内容或消息键无效。")
    payload = dict(to=recipient(con, profile, name), kind=kind, text=text, key=key)
    with con:
        con.execute(
            "INSERT OR IGNORE INTO outgoing(key,payload,due,failures) VALUES(?,?,?,0)",
            (key, json.dumps(payload), time.time() + 15),
        )
        saved, sent, error = con.execute(
            "SELECT payload,sent_id,rejected FROM outgoing WHERE key=?", (key,)
        ).fetchone()
        if json.loads(saved) != payload:
            raise ValueError("消息键已用于其他内容。")
        if sent is not None:
            return {"id": sent}
        if error:
            raise ValueError("服务器已拒绝该消息。")
    return dispatch(con, profile, payload, 0)


def dispatch(con, profile, payload, failures):
    key = payload["key"]
    if host_mailbox._paused(con):
        return {"key": key, "status": "paused"}
    try:
        sent = chat.api(profile, "/send", payload, timeout=8)
    except (OSError, ValueError) as exc:
        code = getattr(exc, "code", 0)
        rejected = code in (400, 401, 403, 404, 409, 410, 422)
        with con:
            con.execute(
                """UPDATE outgoing SET due=?,failures=failures+1,error=?,rejected=?
                           WHERE key=? AND sent_id IS NULL""",
                (
                    time.time() + min(30, 2 ** min(failures, 5)),
                    str(code or type(exc).__name__),
                    rejected,
                    key,
                ),
            )
        if rejected:
            raise ValueError(f"服务器拒绝该消息，HTTP {code}。") from None
        return {"status": "pending", "key": key}
    with con:
        con.execute("UPDATE outgoing SET sent_id=?,error=NULL WHERE key=?", (sent["id"], key))
        chat.remember(
            con,
            sent["id"],
            payload["to"],
            profile["member_id"],
            payload["to"],
            payload["kind"],
            payload["text"],
        )
        if payload["kind"] == "request":
            con.execute("INSERT OR IGNORE INTO sent_requests VALUES(?,?)", (sent["id"], payload["to"]))
    return sent


def flush(con, profile):
    schema(con)
    rows = con.execute(
        """SELECT payload,failures FROM outgoing WHERE sent_id IS NULL AND rejected=0
                          AND due<=? ORDER BY rowid LIMIT 16""",
        (time.time(),),
    ).fetchall()
    for raw, failures in rows:
        try:
            if dispatch(con, profile, json.loads(raw), failures).get("status"):
                return
        except ValueError:
            continue


def summary(con):
    schema(con)
    pending, rejected = con.execute("""SELECT count(*) FILTER (WHERE rejected=0),
             count(*) FILTER (WHERE rejected=1) FROM outgoing WHERE sent_id IS NULL""").fetchone()
    return {"pending_sends": pending, "rejected_sends": rejected}
