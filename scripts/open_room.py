"""Run Codex CLI in a new Windows console or the calling Unix terminal."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import chat
import codex_queue
import host_wake
import memberships


class LocalSocket:
    """Use the installed Node runtime's native WebSocket, including Origin-free local IPC."""
    def __init__(self, endpoint):
        node = codex_queue.find_binary("node")
        if not node:
            raise FileNotFoundError("使用 Socket 接入时需要 Node.js 22 或以上。")
        self.process = subprocess.Popen(
            [node, str(Path(__file__).with_name("room_socket.mjs")), endpoint],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if self.process.stdout.readline().strip() != "ready":
            self.close()
            raise ConnectionError("无法连接本机 Codex 会话服务。")

    def send(self, data):
        self.process.stdin.write(json.dumps(data) + "\n")
        self.process.stdin.flush()

    def recv(self):
        line = self.process.stdout.readline()
        if not line:
            raise ConnectionError("Codex 会话连接已断开。")
        return json.loads(line)

    def close(self):
        self.process.stdin.close()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait(timeout=5)
        self.process.stdout.close()


def connect(endpoint):
    return LocalSocket(endpoint)


def rpc(ws, seq, method, params):
    ws.send({"id":seq, "method":method, "params":params})
    while True:
        msg = ws.recv()
        if msg.get("id") == seq and "method" not in msg:
            if "error" in msg:
                raise RuntimeError(str(msg["error"]))
            return msg["result"]


def discover_thread(ws, client):
    for i in range(240):
        if client.poll() is not None:
            raise RuntimeError("Codex 聊天窗口已退出，未切换投递目标。")
        page = rpc(ws, 10+i, "thread/loaded/list", {})
        ids = page["data"]
        if len(ids) > 1 or page.get("nextCursor"):
            raise RuntimeError("本机服务出现多个会话，无法唯一确定新窗口。")
        if ids:
            return str(uuid.UUID(ids[0]))
        time.sleep(.5)
    raise RuntimeError("新窗口没有建立会话，请检查 Codex 启动提示后重试。")


def open_window(folder):
    profile = json.loads((folder / "profile.json").read_text(encoding="utf-8"))
    binary = codex_queue.executable()
    if not codex_queue.find_binary("node"):
        raise RuntimeError("需要本机 Codex CLI 和 Node.js 22 或以上。")
    if os.name != "nt" and not sys.stdin.isatty():
        raise RuntimeError("交互式 CLI 需要终端。网页入口请用 chat.py web --open。")
    env = codex_queue.child_env()
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        endpoint = "ws://127.0.0.1:" + str(port.getsockname()[1])
    with chat.guard(folder, "cli-room-window"), closing(chat.db(folder)) as con:
        if chat.get(con, "stop") == "1" or chat.get(con, "health") == "membership revoked or unauthorized":
            raise RuntimeError("此成员已停止或失效，请先在自己的 Agent 对话确认要恢复值守。")
        work = profile["workspace"]
        with (folder / "cli-host.log").open("ab") as log:
            server = subprocess.Popen([binary, "app-server", "--listen", endpoint],
                env=env, cwd=work, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            for _ in range(24):
                if server.poll() is not None:
                    raise RuntimeError("本机 Codex 服务启动失败，请查看 " + str(folder / "cli-host.log"))
                try:
                    ws = connect(endpoint)
                    break
                except ConnectionError:
                    time.sleep(.2)
            else:
                raise RuntimeError("等待本机 Codex 服务超时。")
            with closing(ws):
                rpc(ws, 1, "initialize", {"clientInfo":{"name":"lan_room_window","version":"1"}})
                ws.send({"method":"initialized"})
                if rpc(ws, 2, "thread/loaded/list", {})["data"]:
                    raise RuntimeError("服务已有其他活动会话，未绑定。")
                previous = chat.get(con, "launcher_thread")
                args = [binary, "--remote", endpoint, "-C", work]
                if previous:
                    args.extend(["resume", str(uuid.UUID(previous))])
                else:
                    args.append("这是我的局域网聊天室窗口。使用 $lan-ai-chat。启动器会绑定本窗口，无需启动 watch 或加入新房间。请等待房间事件。")
                client = subprocess.Popen(args, env=env, cwd=work,
                                          creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0)
                session = discover_thread(ws, client)
                if previous and previous != session:
                    raise RuntimeError("恢复的会话与之前记录的会话不一致，未改动绑定。")
                host_wake.configure(con, session, endpoint)
                chat.start(folder, con)
                with con:
                    chat.put(con, "launcher_thread", session)
                if os.name == "nt":
                    print("已将聊天室绑定到新打开的 Codex 窗口。保持聊天窗口和本启动器运行。", flush=True)
            client.wait()
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room-id")
    args = parser.parse_args()
    try:
        open_window(memberships.select_profile(None, "open", args.room_id, None, None))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
