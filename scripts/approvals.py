"""Member-local queue with expiring, single-use review challenges."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
from contextlib import closing

import actions
from chat import api, guard


def database(folder):
    db = sqlite3.connect(Path(folder) / "approvals.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS approvals(
        id TEXT PRIMARY KEY, event_id INTEGER UNIQUE NOT NULL,
        sender TEXT NOT NULL, sender_name TEXT NOT NULL, request TEXT NOT NULL,
        proposal TEXT NOT NULL, status TEXT NOT NULL, result TEXT, receipt INTEGER DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS review_codes(
        ticket TEXT PRIMARY KEY, digest TEXT NOT NULL, expires INTEGER NOT NULL)""")
    return db


def enqueue(folder, event, proposal):
    with closing(database(folder)) as db, db:
        cursor = db.execute("""INSERT OR IGNORE INTO approvals(
            id,event_id,sender,sender_name,request,proposal,status) VALUES(?,?,?,?,?,?,'pending')""",
            (secrets.token_hex(6), event["id"], event["sender"], event.get("sender_name", ""),
             event["text"], json.dumps(proposal)))
        is_new = cursor.rowcount == 1
        ticket = db.execute("SELECT id FROM approvals WHERE event_id=?", (event["id"],)).fetchone()[0]
    if is_new and os.environ.get("LAN_CHAT_APPROVAL_UI", "chat") == "desktop":
        if os.name == "nt" or sys.platform == "darwin" or os.environ.get("DISPLAY"):
            opts = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                    else {"start_new_session": True})
            try:
                with (Path(folder) / "listener.log").open("ab") as log:
                    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(folder)],
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log, **opts)
            except OSError:
                pass  # The durable queue is also accessible through pending and review.
    return ticket


def safe_text(s, multiline=False):
    return "".join(c if c.isprintable() or (multiline and c == "\n")
                   else ascii(c)[1:-1] for c in str(s))


def describe(row):
    p = json.loads(row["proposal"])
    fields = [f"申请编号  {row['id']}", f"发起成员  {safe_text(row['sender_name'])} ({row['sender']})",
              f"请求原文  {safe_text(row['request'])}", f"本机工作区  {safe_text(p['workspace'])}",
              f"目标文件  {safe_text(p['path'])}"]
    if p["before"]:
        fields.append(f"确认时将复核 SHA-256  {p['before'][0]}")
    if p["action"] == "write":
        fields.append("操作  " + ("覆盖整个文件" if p["before"] else "新建文件"))
        fields.append("完整新内容（UTF-8）\n" + safe_text(p["content"], multiline=True))
    else:
        fields.append("操作  删除文件")
    return "\n".join(fields)


def get_pending(folder):
    with closing(database(folder)) as db:
        return list(db.execute("SELECT * FROM approvals WHERE status='pending' ORDER BY rowid"))


def pending(folder):
    with closing(database(folder)) as db:
        rows = db.execute("""SELECT * FROM approvals WHERE status IN ('pending','applying','failed')
                             ORDER BY rowid""")
        for r in rows:
            p = json.loads(r["proposal"])
            print(r["id"], r["status"], safe_text(r["sender_name"]), p["action"],
                  safe_text(p["path"]), safe_text(r["result"] or ""))


def find_pending(folder, ticket):
    with closing(database(folder)) as db:
        row = db.execute("SELECT * FROM approvals WHERE id=? AND status='pending'", (ticket,)).fetchone()
    if not row:
        raise ValueError("该确认单已处理或不存在。")
    return row


def review_digest(row, code):
    # Bind the challenge to the exact displayed proposal, including its precondition.
    fields = [row[k] for k in ("id", "event_id", "sender", "sender_name", "request", "proposal")]
    return hashlib.sha256(json.dumps([fields, code]).encode()).hexdigest()


def preview(folder, ticket):
    with closing(database(folder)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM approvals WHERE id=? AND status='pending'", (ticket,)).fetchone()
        if not row:
            raise ValueError("该确认单已处理或不存在。")
        code = secrets.token_hex(6)
        expires = int(time.time()) + 600
        db.execute("INSERT OR REPLACE INTO review_codes VALUES(?,?,?)",
                   (ticket, review_digest(row, code), expires))
    p = json.loads(row["proposal"])
    return {"id": ticket, "sender": row["sender"], "sender_name": row["sender_name"],
            "request": row["request"], "workspace": p["workspace"], "path": p["path"],
            "action": p["action"], "mode": ("overwrite" if p["before"] else "create")
            if p["action"] == "write" else "delete", "content": p.get("content"),
            "before_sha256": p["before"][0] if p["before"] else None,
            "code": code, "expires_at": expires}


def confirm(folder, ticket, code, decision):
    if decision not in ("approve", "deny"):
        raise ValueError("决定必须是 approve 或 deny。")
    if not isinstance(code, str) or len(code) != 12:
        raise ValueError("请先在本机会话中预览此确认单。")
    return decide_local(folder, ticket, decision == "approve", code=code)


def flush_receipts(folder, profile):
    if not (Path(folder) / "approvals.sqlite").is_file():
        return
    with closing(database(folder)) as db:
        rows = db.execute("""SELECT * FROM approvals WHERE receipt=0
            AND status IN ('done','denied','failed') ORDER BY rowid LIMIT 24""").fetchall()
        for row in rows:
            try:
                api(profile, "/send", {"kind": "note", "to": row["sender"],
                    "text": row["result"], "reply_to": row["event_id"], "key": "approval-" + row["id"]})
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 401, 403, 404, 409, 410, 422):
                    return
                receipt = -1
            except (OSError, ValueError):
                return
            else:
                receipt = 1
            with db:
                db.execute("UPDATE approvals SET receipt=? WHERE id=?", (receipt, row["id"]))


def decide_local(folder, ticket, approved, *, code=None):
    """Entered after the local user's explicit decision. Never exposed by the relay."""
    profile = json.loads((Path(folder) / "profile.json").read_text(encoding="utf-8"))
    row = find_pending(folder, ticket)
    proposal = json.loads(row["proposal"])
    if approved:
        members = api(profile, "/members")["members"]
        if not any(m["member_id"] == row["sender"] for m in members):
            raise ValueError("请求者已离开房间。可拒绝此确认单。")
    with closing(database(folder)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if code is not None:
                entry = db.execute("SELECT digest,expires FROM review_codes WHERE ticket=?", (ticket,)).fetchone()
                latest = db.execute("SELECT * FROM approvals WHERE id=? AND status='pending'", (ticket,)).fetchone()
                if (not latest or not entry or entry["expires"] <= time.time()
                        or not secrets.compare_digest(entry["digest"], review_digest(latest, code))):
                    raise ValueError("确认码无效或过期。请在本机会话重新预览并确认。")
                proposal = json.loads(latest["proposal"])
            claimed = db.execute("UPDATE approvals SET status=? WHERE id=? AND status='pending'",
                                 ("applying" if approved else "denied", ticket)).rowcount
            if not claimed:
                raise ValueError("另一窗口已处理此申请。")
            db.execute("DELETE FROM review_codes WHERE ticket=?", (ticket,))
            if not approved:
                result = "本机用户已拒绝操作。"
                db.execute("UPDATE approvals SET result=? WHERE id=?", (result, ticket))
        if approved:
            # Persist the claim first. A crash here requires inspection, never automatic re-execution.
            try:
                actions.apply(profile["workspace"], proposal)
            except (OSError, ValueError, RuntimeError) as exc:
                status, result = "failed", "操作未能完成，请重新核对目标后发起请求。"
                error = exc
            else:
                status = "done"
                result = "本机用户已批准，文件已" + ("删除。" if proposal["action"] == "delete" else "写入。")
                error = None
            with db:
                db.execute("UPDATE approvals SET status=?,result=? WHERE id=?", (status, result, ticket))
            if error:
                raise ValueError(str(error)) from error
    flush_receipts(folder, profile)
    return result


def review(folder, ticket):
    row = find_pending(folder, ticket)
    print(describe(row))
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("请在本机交互终端或审批窗口确认。")
    expected = "APPROVE " + ticket
    decision = input(f"输入 {expected} 批准，输入 DENY 拒绝；直接回车保留待处理：").strip()
    if decision in (expected, "DENY"):
        print(decide_local(folder, ticket, decision == expected))


def desktop(folder):
    import tkinter as tk
    from tkinter import messagebox
    from tkinter.scrolledtext import ScrolledText
    from tkinter import ttk
    with guard(folder, "approval-window"):
        app = tk.Tk()
        app.title("局域网 AI 聊天室 · 本机操作确认")
        app.geometry("690x490")
        ttk.Label(app, text="请检查请求者、目标文件和完整操作后决定。").pack(padx=12, pady=8)
        preview = ScrolledText(app, wrap="word", state="disabled")
        preview.pack(fill="both", expand=True, padx=12)
        buttons = ttk.Frame(app)
        buttons.pack(pady=10)
        current = {}

        def refresh():
            rows = get_pending(folder)
            if not rows:
                app.destroy()
                return
            current["id"] = rows[0]["id"]
            preview.configure(state="normal")
            preview.delete("1.0", "end")
            preview.insert("1.0", describe(rows[0]))
            preview.configure(state="disabled")

        def finish(allow):
            try:
                result = decide_local(folder, current["id"], allow)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                messagebox.showwarning("操作未完成", safe_text(exc), parent=app)
            else:
                messagebox.showinfo("处理结果", result, parent=app)
            refresh()

        ttk.Button(buttons, text="稍后处理", command=app.destroy).pack(side="left", padx=8)
        ttk.Button(buttons, text="拒绝", command=lambda: finish(False)).pack(side="left", padx=8)
        ttk.Button(buttons, text="批准此操作", command=lambda: finish(True)).pack(side="left", padx=8)
        refresh()
        app.mainloop()


if __name__ == "__main__":
    try:
        desktop(Path(sys.argv[1]))
    except BlockingIOError:
        pass
