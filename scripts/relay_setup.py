"""Locate the configured room relay; start it only when its IPv4 belongs to this host."""
import ipaddress
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from room_server import HEALTH, digest
from contextlib import closing

DEFAULT_SERVER = "http://127.0.0.1:8765"


def check(url):
    from chat import NoRedirect
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(url + "/health", timeout=1.5) as response:
            data = response.read(2049)
        if len(data) <= 2048 and json.loads(data) == HEALTH:
            return True
    except urllib.error.HTTPError as exc:
        exc.close()
    except (OSError, TimeoutError):
        return False
    except (ValueError, UnicodeError):
        pass
    raise RuntimeError(f"{url} 上的服务未通过聊天室协议检查，请提供正确的聊天室地址。")


def local_ipv4(host):
    try:
        addr = socket.gethostbyname(host)
        if ipaddress.ip_address(addr).is_unspecified:
            return None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind((addr, 0))
        return addr
    except OSError:
        return None


def launch(ip, port, state):
    options = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    cmd = [sys.executable, "-B", str(Path(__file__).with_name("room_server.py").resolve()),
           "--bind", ip, "--port", str(port), "--db", str(state / "rooms.sqlite3")]
    if f"http://{ip}:{port}" == DEFAULT_SERVER:
        cmd.append("--lan")
    with (state / "relay.log").open("ab") as log:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)


def state_dir():
    return Path(os.environ.get("LAN_AI_CHAT_HOME") or Path.home() / ".lan-ai-chat")


def local_invitation(server, ticket):
    """Keep same-host Skills on loopback, even if invited via the physical LAN."""
    database = state_dir() / "rooms.sqlite3"
    if not server or not database.is_file():
        return False
    parsed = urllib.parse.urlsplit(server)
    if parsed.scheme != "http" or parsed.port != 8765 or not parsed.hostname or not local_ipv4(parsed.hostname):
        return False
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as con:
        return bool(con.execute("SELECT 1 FROM invites WHERE ticket=? AND expires>?",
                                (digest(ticket), time.time())).fetchone())


def revive(profile):
    """Restart only a relay this machine really owns, using its existing room DB."""
    parsed = urllib.parse.urlsplit(profile["server"])
    database = state_dir() / "rooms.sqlite3"
    if (parsed.scheme != "http" or parsed.path or not parsed.hostname
            or not database.is_file() or not local_ipv4(parsed.hostname)):
        return False
    with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True)) as con:
        owned = con.execute("""SELECT 1 FROM members WHERE id=? AND room=? AND active=1
                            AND (owner=1 OR (? AND token=?))""", (profile["member_id"],profile["room_id"],
                            profile["server"] == DEFAULT_SERVER, digest(profile.get("token", "")))).fetchone()
    if not owned:
        return False
    ensure_relay(profile["server"])
    return True


def ensure_relay(server=None):
    from chat import guard
    url = (server or os.environ.get("LAN_AI_CHAT_SERVER") or DEFAULT_SERVER).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or parsed.port == 0):
        raise ValueError("请提供有效的 HTTP 或 HTTPS 聊天室服务地址。")
    if check(url):
        return url
    ip = local_ipv4(parsed.hostname)
    if not ip or parsed.scheme != "http" or parsed.path:
        raise RuntimeError(f"访问不到聊天室 {url}。请确认已连接相同局域网，或提供房主的新地址。")
    state = state_dir()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + 10
    port = parsed.port or 80
    while time.monotonic() < deadline:
        try:
            with guard(state, f"relay-{ip}-{port}"):
                if check(url):
                    return url
                child = launch(ip, port, state)
                while time.monotonic() < deadline:
                    if check(url):
                        return url
                    if child.poll() is not None:
                        break
                    time.sleep(.1)
                break
        except BlockingIOError:
            time.sleep(.1)
            if check(url):
                return url
    raise RuntimeError(f"本机聊天室 {url} 启动失败，可查看 {state / 'relay.log'} 或提供可用地址。")
