"""Public Codex app-server queue, shared with the owner of a persisted thread.

No access to Codex's private files or transport. A short lived stdio client
only reads the target and stages reminders; the existing owner runs the turn.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid

LOCAL = "stdio://"
TIMEOUT = 10


class NotLoaded(ValueError):
    pass


def child_env():
    env = {k:v for k,v in os.environ.items()
           if not k.startswith(("CODEX_THREAD_", "CODEX_SESSION_", "CODEX_TOOL_CALL_"))}
    if sys.platform == "darwin":
        # npm's codex launcher can itself require node by name in a GUI session.
        paths = env.get("PATH",os.defpath).split(os.pathsep)
        paths.extend(["/opt/homebrew/bin","/usr/local/bin",str(Path.home()/".local/bin")])
        env["PATH"] = os.pathsep.join(dict.fromkeys(paths))
    return env


def find_binary(name):
    binary = shutil.which(name)
    if not binary and sys.platform == "darwin":
        dirs = [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path.home()/".local/bin"]
        if name == "codex":
            dirs += [root/"Codex.app/Contents/Resources" for root in
                     (Path("/Applications"), Path.home()/"Applications")]
        binary = next((str(d/name) for d in dirs if (d/name).is_file() and os.access(d/name,os.X_OK)),None)
    return binary


def executable():
    path = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH")
    if path and Path(path).is_absolute() and Path(path).is_file():
        return path
    path = find_binary("codex.exe" if os.name == "nt" else "codex")
    if not path:
        raise FileNotFoundError("未找到本机 Codex CLI。")
    return path


class Stdio:
    def __init__(self):
        env = child_env()
        self.child = subprocess.Popen(
            [executable(), "--disable", "plugins", "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        self.incoming = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.deadline = time.monotonic() + TIMEOUT

    def _read(self):
        try:
            for line in self.child.stdout:
                data = json.loads(line)
                if "id" in data:
                    self.incoming.put(data)
        except (OSError, ValueError):
            pass
        finally:
            self.incoming.put(None)

    def send(self, request):
        self.child.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
        self.child.stdin.flush()

    def recv(self):
        try:
            item = self.incoming.get(timeout=max(0, self.deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("Codex app-server 响应超时。") from None
        if item is None:
            raise ConnectionError("Codex app-server 已关闭。")
        return item

    def close(self):
        try:
            self.child.stdin.close()
        except OSError:
            pass
        try:
            self.child.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            self.child.kill()
            self.child.wait(timeout=3)
        self.reader.join(1)
        self.child.stdout.close()


@contextmanager
def client(endpoint):
    from open_room import connect, rpc

    channel = Stdio() if endpoint == LOCAL else connect(endpoint)
    seq = 0

    def call(method, **params):
        nonlocal seq
        seq += 1
        return rpc(channel, seq, method, params)

    try:
        call(
            "initialize",
            clientInfo={"name": "lan_room_queue", "version": "2"},
            capabilities={"experimentalApi": True},
        )
        channel.send({"method": "initialized"})
        yield call
    finally:
        channel.close()


def pages(call, method, **params):
    for _ in range(100):
        result = call(method, **params)
        yield from result["data"]
        if not result.get("nextCursor"):
            return
        params["cursor"] = result["nextCursor"]
    raise RuntimeError("Codex 列表未读完，保留事件待重试。")


def check_target(call, endpoint, session):
    if endpoint == LOCAL:
        # notLoaded is normal: this separate process is never the thread owner.
        thread = call("thread/read", threadId=session, includeTurns=False)["thread"]
        if thread.get("id") != session or thread.get("ephemeral"):
            raise NotLoaded("找不到可持久化的目标会话。")
    elif session not in pages(call, "thread/loaded/list"):
        raise NotLoaded("服务中未加载目标会话。")


def verify(endpoint, session):
    with client(endpoint) as call:
        check_target(call, endpoint, session)
        call("thread/queue/list", threadId=session, limit=1)


def message_key(session, identity):
    return str(uuid.uuid5(uuid.UUID(session), "lan-ai-chat/" + identity))


def enqueue(session, endpoint, message, identity, *, probe=False, retry=False):
    key = message_key(session, identity)
    with client(endpoint) as call:
        if not probe:
            check_target(call, endpoint, session)
        # clientUserMessageId is a correlation ID, not a uniqueness constraint.
        for row in pages(call, "thread/queue/list", threadId=session):
            if row.get("clientUserMessageId") == key:
                return {"result": "already_queued", "id": row["id"], "key": key}
        if retry:
            # The owner may have dequeued the prompt but still be working on
            # the turn. Check its client ID before staging a second prompt.
            try:
                turns = call("thread/turns/list", threadId=session, sortDirection="desc", limit=2)["data"]
            except RuntimeError:
                turns = []
            for turn in turns:
                if turn.get("status") == "inProgress" and any(
                    item.get("type") == "userMessage" and item.get("clientId") == key
                    for item in turn.get("items", [])
                ):
                    return {"result": "in_progress", "id": turn["id"], "key": key}
        result = call(
            "thread/queue/add",
            threadId=session,
            clientUserMessageId=key,
            input=[{"type": "text", "text": message}],
        )
        entry = result["queuedSubmission"]
        if not entry.get("id") or entry.get("clientUserMessageId") != key:
            raise RuntimeError("未收到可核对的入队结果。")
        return {"result": "added", "id": entry["id"], "key": key}


def history(endpoint, session, marker=None):
    """Read recent turns first; public thread/read may omit older turns."""
    with client(endpoint) as call:
        if marker:
            try:
                for turn in pages(
                    call, "thread/turns/list", threadId=session, sortDirection="desc", limit=20
                ):
                    if turn.get("status") == "completed" and any(
                        item.get("type") == "agentMessage"
                        and not item.get("moderation")
                        and marker in item.get("text", "").splitlines()
                        for item in turn.get("items", [])
                    ):
                        return {"id": session, "turns": [turn]}
                return {"id": session, "turns": []}
            except RuntimeError:
                pass  # Old app-servers may have only thread/read.
        return call("thread/read", threadId=session, includeTurns=True)["thread"]
