"""Publish the local dashboard on one active private LAN, without moving localhost."""
import ipaddress
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer


def private(address):
    ip = ipaddress.ip_address(address)
    return any(ip in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def mac_output(*cmd):
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=3, check=False)
        return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def mac_address():
    # Local hostnames may be unresolvable on macOS. Prefer the primary
    # interface, then Ethernet/Wi-Fi if the default route belongs to a VPN.
    route = mac_output("/sbin/route", "-n", "get", "default")
    primary = re.search(r"(?m)^\s*interface:\s*(en[0-9]+)\s*$", route)
    interfaces = [primary[1]] if primary else []
    interfaces.extend(mac_output("/sbin/ifconfig", "-l").split())
    for name in dict.fromkeys(interfaces):
        if not re.fullmatch(r"en[0-9]+", name):
            continue
        value = mac_output("/usr/sbin/ipconfig", "getifaddr", name).strip()
        try:
            if value and private(value):
                return value
        except ValueError:
            continue
    return None


def detect():
    if sys.platform == "darwin":
        return mac_address()
    if os.name == "nt":
        script = """
        Get-NetAdapter -Physical | Where-Object Status -eq Up | Sort-Object InterfaceIndex |
          ForEach-Object { Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 -AddressState Preferred -ErrorAction SilentlyContinue } |
          Where-Object { !$_.SkipAsSource } | Select-Object -ExpandProperty IPAddress
        """
        addresses = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                   capture_output=True, timeout=12,
                                   creationflags=subprocess.CREATE_NO_WINDOW).stdout.decode("ascii", "ignore").split()
    else:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    return next((ip for ip in addresses if private(ip)), None)


def maintain(local):
    remote = None
    signature = None
    refresh = 0
    while True:
        try:
            if sys.platform == "darwin":
                current = detect()
            else:
                current = sorted(socket.gethostbyname_ex(socket.gethostname())[2])
            if current != signature or time.monotonic() >= refresh:
                ip = current if sys.platform == "darwin" else detect()
                if remote and remote.server_address[0] != ip:
                    local.relay.lan_url = None
                    remote.shutdown()
                    remote.server_close()
                    remote = None
                if ip and not remote:
                    remote = ThreadingHTTPServer((ip, local.server_port), local.RequestHandlerClass)
                    remote.relay = local.relay
                    threading.Thread(target=remote.serve_forever, daemon=True).start()
                    local.relay.lan_url = f"http://{ip}:{local.server_port}"
                    print("LAN:", local.relay.lan_url, flush=True)
                signature, refresh = current, time.monotonic()+180
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            print("LAN unavailable:", exc, flush=True)
        time.sleep(10)
