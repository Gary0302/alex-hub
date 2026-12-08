#!/usr/bin/env python3
"""審查頁的靜態伺服器（launchd app.discordnotify.review）。用法：review_server.py <綁定位址> <port>

頁面裡可能有 owner 的 preview 連結：不列目錄、擋 DNS rebinding（Host 只認這台自己的名字）。
2026-12-03（alex-hub 第三批）：再加身分檢查，跟 alex-hub 遙控器一樣——連線來源要是同一個 Tailscale 帳號的
**另一台**裝置（tailscale whois），mini 自己和查不到身分的一律 403。網址的 slug 是時間＋4 位數，猜得到，不能當密碼。
"""
import functools
import http.server
import ipaddress
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TAILSCALE = next((p for p in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",      # App 版
                              "/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale")  # Homebrew 的 CLI
                  if os.path.exists(p)), "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
TAILNET = ipaddress.ip_network("100.64.0.0/10")
_whois: dict = {}


def whois(ip: str):
    hit = _whois.get(ip)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    try:
        proc = subprocess.run([TAILSCALE, "whois", "--json", ip], capture_output=True, text=True, timeout=5,
                              env=dict(os.environ, SHLVL="1"))   # launchd 底下沒有 SHLVL 會當成開 GUI
        login = json.loads(proc.stdout)["UserProfile"]["LoginName"] if proc.returncode == 0 else None
    except Exception:
        login = None
    if login:
        _whois[ip] = (time.monotonic(), login)
    return login


def authorize(peer: str, local: str) -> bool:
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if ip.is_loopback or peer == local or ip.version != 4 or ip not in TAILNET:
        return False
    owner, who = whois(local), whois(peer)
    return bool(owner and who and owner == who)

ROOT = Path.home() / ".local/share/discord-notify/review"


class Handler(http.server.SimpleHTTPRequestHandler):
    allowed: set = set()

    def _host_ok(self) -> bool:
        if self.headers.get("Host", "").rsplit(":", 1)[0] in self.allowed and \
                authorize(self.client_address[0], self.connection.getsockname()[0]):
            return True
        self.send_error(403)
        return False

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def do_GET(self):
        if self._host_ok():
            super().do_GET()

    def do_HEAD(self):
        if self._host_ok():
            super().do_HEAD()

    def list_directory(self, path):
        self.send_error(404)

    def log_message(self, *args):
        pass


def main() -> None:
    host, port = sys.argv[1], int(sys.argv[2])
    ROOT.mkdir(parents=True, exist_ok=True)
    Handler.allowed = {"localhost", "127.0.0.1", host}
    server = http.server.ThreadingHTTPServer((host, port), functools.partial(Handler, directory=str(ROOT)))
    server.serve_forever()


if __name__ == "__main__":
    main()
