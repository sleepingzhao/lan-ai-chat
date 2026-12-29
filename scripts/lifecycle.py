"""Durable run records. Enter track only after obtaining the process's OS lock."""
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class Run:
    run_id: str
    reason: str = ""


def state(con, key):
    row = con.execute("SELECT v FROM state WHERE k=?", (key,)).fetchone()
    return row[0] if row else ""


@contextmanager
def track(con, kind):
    if kind not in ("listener", "watch", "next", "supervisor"):
        raise ValueError("unexpected process kind")
    slot = kind if kind in ("listener", "supervisor") else "host"
    run = Run(uuid.uuid4().hex)
    with con:
        con.execute("""CREATE TABLE IF NOT EXISTS process_runs(
            run_id TEXT PRIMARY KEY, slot TEXT NOT NULL, kind TEXT NOT NULL, pid INTEGER NOT NULL,
            started_at TEXT NOT NULL, ended_at TEXT, observed_at TEXT, outcome TEXT NOT NULL, reason TEXT)""")
        con.execute("""UPDATE process_runs SET outcome='unclean', reason='unknown', observed_at=?
                       WHERE slot=? AND outcome='running'""", (now(), slot))
        con.execute("""INSERT INTO process_runs(run_id,slot,kind,pid,started_at,outcome)
                       VALUES(?,?,?,?,?,'running')""", (run.run_id, slot, kind, os.getpid(), now()))
    try:
        yield run
    except BaseException as exc:
        why, outcome = type(exc).__name__, "error"
        raise
    else:
        why, outcome = run.reason, "exited"
        if not why:
            if state(con, "stop") == "1":
                why = "stopped"
            elif state(con, "health") == "membership revoked or unauthorized":
                why = "revoked"
            else:
                why = "completed"
    finally:
        with con:
            con.execute("UPDATE process_runs SET ended_at=?,outcome=?,reason=? WHERE run_id=?",
                        (now(), outcome, why, run.run_id))


def records(con, slot=None, limit=20):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='process_runs'").fetchone():
        return []
    sql = "SELECT * FROM process_runs"
    params = []
    if slot is not None:
        sql += " WHERE slot=?"
        params.append(slot)
    sql += " ORDER BY rowid DESC LIMIT ?"
    rows = con.execute(sql, [*params, max(0, min(1000, limit))])
    columns = [v[0] for v in rows.description]
    return [dict(zip(columns, row)) for row in rows]


def history(con, limit=20):
    return records(con, limit=limit)


def snapshot(con, listener_running, host_waiting, supervisor_running=None):
    result = {"stop_requested": state(con, "stop") == "1"}
    slots = {"listener": listener_running, "host": host_waiting}
    if supervisor_running is not None:
        slots["supervisor"] = supervisor_running
    for slot, locked in slots.items():
        latest = records(con, slot, 1)
        item = latest[0] if latest else None
        if item and item["outcome"] == "running" and not locked:
            item.update(outcome="unclean", reason="unknown", observed_at=now())
        result[slot] = item
    return result
