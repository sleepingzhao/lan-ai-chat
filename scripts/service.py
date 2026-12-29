"""Profile-scoped supervision and mutually independent receive/delivery/retry loops."""

from contextlib import closing, contextmanager, ExitStack
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error

import chat
import host_mailbox as mail
import lifecycle

REVOKED = "membership revoked or unauthorized"
VERSION = "3"


def spawn(folder, command):
    options = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    args = [sys.executable, "-B", str(Path(chat.__file__).resolve()), "--profile", str(folder), command]
    with (folder / "listener.log").open("ab") as log:
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=folder, **options)


@contextmanager
def launch_lock(folder):
    # A second user action during startup must not fail a non-blocking lock.
    with ExitStack() as held:
        deadline = time.monotonic() + 22
        while True:
            try:
                held.enter_context(chat.guard(folder, "launch"))
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield


def ensure(folder, con, *, resume=False):
    """A stop always wins over an ordinary send, reconnect or upgrade."""
    with launch_lock(folder):
        if chat.get(con, "health") == REVOKED:
            return {"listener": "revoked"}
        stopping = chat.get(con, "stop") == "1"
        replacing = chat.get(con, "replacing") == "1"
        if stopping and not replacing and not resume:
            return {"listener": "stopped", "stop_requested": True}
        if stopping and resume and not replacing:
            # An immediate start must not inherit a half-drained listener whose
            # dispatcher already observed the stop. Finish its shutdown first.
            deadline = time.monotonic() + 20
            while chat.running(folder) or chat.running(folder, "supervisor"):
                if time.monotonic() >= deadline:
                    raise RuntimeError("旧收件进程尚未退出，仍处于停止状态。")
                time.sleep(0.05)
            if chat.get(con, "health") == REVOKED:
                return {"listener": "revoked"}
            with con:
                chat.put(con, "stop", 0)
        # Pre-supervisor releases check only 'stop'. Drain their poll cleanly;
        # an explicit stop clears 'replacing' in the same transaction.
        if chat.running(folder) and chat.get(con, "runtime_version") != VERSION:
            with con:
                chat.put(con, "replacing", 1)
                chat.put(con, "stop", 1)
            replacing = True
        child = None
        if not chat.running(folder, "supervisor"):
            child = spawn(folder, "supervise")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if chat.running(folder, "supervisor"):
                if replacing and chat.get(con, "replacing") == "1":
                    return {"listener": "upgrading"}
                if chat.running(folder):
                    rows = lifecycle.records(con, "listener", 1)
                    if rows and rows[0]["outcome"] == "running":
                        return {"listener": "running", "pid": rows[0]["pid"]}
            if child is not None and child.poll() is not None:
                break
            time.sleep(0.05)
        if chat.get(con, "health") == REVOKED:
            return {"listener": "revoked"}
        raise RuntimeError("房间身份已保存，后台启动超时，请检查 listener.log。")


def supervise(folder, con):
    """Hold the singleton lock for this membership, never for the entire room."""
    with chat.guard(folder, "supervisor"), lifecycle.track(con, "supervisor"):
        child = None
        failures = 0
        started = None
        while True:
            if chat.get(con, "replacing") == "1":
                if chat.running(folder):
                    time.sleep(0.25)
                    continue
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    if chat.get(con, "replacing") == "1":
                        chat.put(con, "replacing", 0)
                        chat.put(con, "stop", 0)
            if mail._paused(con):
                if child is not None and child.poll() is None:
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                return
            if child is not None:
                code = child.poll()
                if code is None:
                    time.sleep(0.4)
                    continue
                child = None
                if mail._paused(con):
                    return
                failures = failures + 1 if time.monotonic() - started < 5 else 0
                with con:
                    chat.put(con, "last_listener_exit_code", code)
                    chat.put(con, "last_listener_exit_observed", lifecycle.now())
                    chat.put(con, "listener_restarts", int(chat.get(con, "listener_restarts", "0")) + 1)
                if failures:
                    time.sleep(min(10, 0.25 * 2 ** min(failures, 6)))
                    continue
            if not chat.running(folder):
                started = time.monotonic()
                try:
                    child = spawn(folder, "listen")
                except OSError as exc:
                    logging.error("listener launch: %s", type(exc).__name__)
                    time.sleep(2)
            else:
                time.sleep(0.5)


def run_worker(folder, name, task, signal, finish):
    """One SQLite connection per thread. Failure of any sink never gates /poll."""
    delay = 1
    while not finish.is_set():
        try:
            with closing(chat.db(folder)) as con:
                last_beat = 0
                while not finish.is_set() and not mail._paused(con):
                    signal.clear()
                    task(con)
                    if time.monotonic() - last_beat >= 5 or chat.get(con, name + "_error"):
                        with con:
                            chat.put(con, name + "_beat", time.time())
                            chat.put(con, name + "_error", "")
                        last_beat = time.monotonic()
                    delay = 1
                    signal.wait(1)
                return
        except Exception as exc:
            logging.error("%s: %s", name, type(exc).__name__)
            try:
                with closing(chat.db(folder)) as report, report:
                    chat.put(report, name + "_error", type(exc).__name__)
            except sqlite3.Error:
                pass
            finish.wait(delay)
            delay = min(15, delay * 2)


def listen(folder, con, p):
    import approvals
    import host_wake
    import relay_setup
    import outbox

    def deliver(c):
        host_wake.automatic(c)
        host_wake.tick(folder, c, p)

    def send_pending(c):
        outbox.flush(c, p)
        mail.flush(folder, c, p)

    with chat.guard(folder, "listener"), lifecycle.track(con, "listener"):
        if mail._paused(con):
            return
        with con:
            chat.put(con, "runtime_version", VERSION)
            chat.put(con, "health", "connecting")
            chat.put(con, "listener_started_at", time.time())
        mail._delivery_schema(con)
        finish = threading.Event()
        notifier = threading.Event()
        workers = []
        for name, task, signal in (
            ("dispatcher", deliver, notifier),
            ("sender", send_pending, threading.Event()),
            ("receipts", lambda c: approvals.flush_receipts(folder, p), threading.Event()),
        ):
            worker = threading.Thread(
                target=run_worker, args=(folder, name, task, signal, finish), daemon=True
            )
            worker.start()
            workers.append((worker, signal))
        try:
            retry = 1
            while not mail._paused(con):
                if not chat.running(folder, "supervisor"):
                    # Let an existing launch finish before attempting to replace its guard.
                    try:
                        with chat.guard(folder, "launch"):
                            if not chat.running(folder, "supervisor") and not mail._paused(con):
                                spawn(folder, "supervise")
                    except (BlockingIOError, OSError):
                        pass
                try:
                    binding = host_wake.status(con)["binding_state"]
                    result = chat.api(p, "/poll?timeout=8&binding=" + binding + "&after=" + chat.get(con, "cursor", "0"), timeout=14)
                    if mail._paused(con):
                        return
                    with con:
                        chat.put(con, "health", "connected")
                        chat.put(con, "last_poll_at", lifecycle.now())
                        chat.put(con, "last_poll_time", time.time())
                    for event in result["events"]:
                        if mail._paused(con):
                            return
                        mail.receive(folder, con, p, event)
                        notifier.set()
                    retry = 1
                except Exception as exc:
                    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
                        with con:
                            chat.put(con, "health", REVOKED)
                        return
                    with con:
                        chat.put(con, "last_retry_at", lifecycle.now())
                        chat.put(
                            con,
                            "health",
                            ("retrying: " + type(exc).__name__ + " " + str(getattr(exc, "code", ""))).strip(),
                        )
                    if (
                        isinstance(exc, OSError)
                        and not isinstance(exc, urllib.error.HTTPError)
                        and not mail._paused(con)
                    ):
                        try:
                            if relay_setup.revive(p):
                                with con:
                                    chat.put(con, "relay_recovered_at", lifecycle.now())
                                retry = 1
                        except (OSError, ValueError, RuntimeError, sqlite3.Error) as failure:
                            logging.error("relay: %s", type(failure).__name__)
                    for _ in range(retry * 4):
                        if mail._paused(con):
                            return
                        time.sleep(0.25)
                    retry = min(15, retry * 2)
        finally:
            finish.set()
            for worker, signal in workers:
                signal.set()
            for worker, signal in workers:
                worker.join(0.4)


def status(folder, con, listener, waiter):
    supervisor = chat.running(folder, "supervisor")
    now = time.time()
    health = chat.get(con, "health")
    if health != REVOKED:
        if chat.get(con, "replacing") == "1":
            health = "upgrading"
        elif chat.get(con, "stop") == "1":
            health = "stopping" if listener else "stopped"
        elif not listener:
            health = "restarting" if supervisor else "offline"
        elif health == "connected" and now - float(chat.get(con, "last_poll_time", "0")) > 35:
            health = "stale"
    workers = {}
    for key in ("dispatcher", "sender", "receipts"):
        beat = float(chat.get(con, key + "_beat", "0"))
        error = chat.get(con, key + "_error") or None
        workers[key] = dict(
            last_ok_at=beat or None,
            error=error,
            healthy=bool(
                listener
                and not mail._paused(con)
                and not error
                and beat >= float(chat.get(con, "listener_started_at", "0"))
                and now - beat < 40
            ),
        )
    return dict(
        health=health,
        supervisor_running=supervisor,
        workers=workers,
        lifecycle=lifecycle.snapshot(con, listener, waiter, supervisor),
        listener_restarts=int(chat.get(con, "listener_restarts", "0")),
        last_listener_exit_code=chat.get(con, "last_listener_exit_code") or None,
        last_listener_exit_observed=chat.get(con, "last_listener_exit_observed") or None,
        relay_recovered_at=chat.get(con, "relay_recovered_at") or None,
    )
