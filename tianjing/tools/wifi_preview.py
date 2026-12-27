"""Serve a short-lived, static Tianjing demo on the selected WLAN only."""
import argparse
import ipaddress
import re
import secrets
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DIST = Path(__file__).resolve().parents[1] / "dist"
DURATION_MINUTES = 90


def preview(ip, prefix, port=4181):
    network = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    if not network.is_private or prefix < 16:
        raise ValueError("需要本机私有局域网地址")
    token = secrets.token_urlsafe(18)
    assets = {}
    for path in [DIST / "index.html", DIST / "cover.jpg", DIST / "base.jpg", *(DIST / "assets").iterdir()]:
        name = "/" + path.relative_to(DIST).as_posix()
        if name.startswith("/assets/") and not re.fullmatch(r"/assets/[\w.-]+\.(js|css)", name):
            continue
        if not path.resolve().is_relative_to(DIST.resolve()) or not path.is_file():
            continue
        assets[name] = path.read_bytes()
    index = assets.pop("/index.html")
    mime = {".jpg":"image/jpeg", ".js":"text/javascript", ".css":"text/css"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers.get("Host") != f"{ip}:{self.server.server_port}":
                return self.send_error(403)
            if path == "/" + token:
                self.send_response(303)
                self.send_header("Set-Cookie", f"tjpreview={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={DURATION_MINUTES * 60}")
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                return
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            if "tjpreview" not in cookies or cookies["tjpreview"].value != token:
                return self.send_error(403)
            if path == "/":
                body, kind = index, "text/html; charset=utf-8"
            elif path in assets:
                body, kind = assets[path], mime[Path(path).suffix]
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "connect-src 'self' blob: data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

    class Server(ThreadingHTTPServer):
        request_queue_size = 32

        def verify_request(self, request, address):
            request.settimeout(10)
            return ipaddress.ip_address(address[0]) in network

    server = Server((ip, port), Handler)
    server.timeout = 1
    return server, f"http://{ip}:{server.server_port}/{token}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("ip")
    parser.add_argument("prefix", type=int)
    args = parser.parse_args()
    server, link = preview(args.ip, args.prefix)
    with server:
        print("田镜 · 同一 Wi-Fi 临时演示", link, sep="\n", flush=True)
        print(f"{DURATION_MINUTES} 分钟后自动关闭，按 Ctrl+C 可提前结束。仅向可信任的人分享原始链接。", flush=True)
        until = time.monotonic() + DURATION_MINUTES * 60
        try:
            while time.monotonic() < until:
                server.handle_request()
        except KeyboardInterrupt:
            pass
