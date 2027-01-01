"""Loopback-only authenticated static file host. All ASU traffic stays in the browser."""

import argparse
import hashlib
import hmac
import os
import secrets
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
PUBLIC = ("/logo.svg", "/style.css")
MIME = {
    "html": "text/html; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "mjs": "text/javascript; charset=utf-8",
    "svg": "image/svg+xml",
}
SITE = (
    "index.html",
    "app.mjs",
    "core.mjs",
    "icons.mjs",
    "style.css",
    "logo.svg",
    "device.svg",
)
POLICY = (
    "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; "
    "form-action 'self'; connect-src 'self' https://sysupgrade.openwrt.org "
    "https://sysupgrade.immortalwrt.org https://downloads.openwrt.org https://downloads.immortalwrt.org"
)
TTL = 43200


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def fresh_login():
    password, salt = secrets.token_urlsafe(18), secrets.token_bytes(16)
    return password, salt + password_hash(password, salt)


class Panel(ThreadingHTTPServer):
    # Linux needs SO_REUSEADDR when systemd restarts just after the HTTP probe.
    allow_reuse_address = os.name == "posix"

    def __init__(self, port, credential):
        if len(credential) != 48:
            raise ValueError("登录配置格式错误")
        self.credential = credential
        self.sessions = {}
        self.next_try = 0
        self.lock = threading.Lock()
        self.assets = {"/" + name: (ROOT / "site" / name).read_bytes() for name in SITE}
        self.assets["/index.html"] = self.assets["/index.html"].replace(
            b"<head>", b'<head><meta name="w-ui-session" content="1">'
        )
        self.login = (ROOT / "login.html").read_bytes()
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "w-ui/1.0.0"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", mime="text/html; charset=utf-8", **headers):
        self.send_response(status)
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def session(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            return cookie["wui_session"].value
        except (CookieError, KeyError):
            return ""

    def allowed(self):
        host = self.headers.get("Host", "")
        return host.split(":")[0] in ("127.0.0.1", "localhost") and (
            self.command != "POST"
            or self.headers.get("Origin") == "http://" + host
            or self.headers.get("Sec-Fetch-Site") == "same-origin"
            and self.headers.get("Origin") == "null"
        )

    def do_GET(self):
        if not self.allowed():
            return self.reply(403)
        path = urlsplit(self.path).path
        if path == "/":
            path = "/index.html"
        if path not in self.server.assets:
            return self.reply(HTTPStatus.NOT_FOUND)
        if path not in PUBLIC:
            with self.server.lock:
                valid = self.server.sessions.get(self.session(), 0) > time.monotonic()
            if not valid:
                if path == "/index.html":
                    return self.reply(
                        200, self.server.login.replace(b"<!--message-->", b"")
                    )
                return self.reply(401)
        self.reply(200, self.server.assets[path], MIME[path.split(".")[-1]])

    do_HEAD = do_GET

    def do_POST(self):
        if not self.allowed():
            return self.reply(403)
        if self.path == "/logout" and self.headers.get("X-W-UI") == "1":
            with self.server.lock:
                self.server.sessions.pop(self.session(), None)
            return self.reply(
                204,
                Set_Cookie="wui_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0",
            )
        if (
            self.path != "/login"
            or self.headers.get_content_type() != "application/x-www-form-urlencoded"
        ):
            return self.reply(404)
        size = self.headers.get("Content-Length", "")
        if not size.isdecimal() or len(size) > 4 or not 1 <= int(size) <= 2048:
            return self.reply(400)
        try:
            params = parse_qs(self.rfile.read(int(size)).decode(), max_num_fields=2)
        except ValueError:
            return self.reply(400)
        now = time.monotonic()
        with self.server.lock:
            if now < self.server.next_try:
                return self.reply(
                    429,
                    self.server.login.replace(b"<!--message-->", "请稍后再试".encode()),
                )
            self.server.next_try = now + 1
        key = self.server.credential
        valid = hmac.compare_digest(
            password_hash(params.get("password", [""])[0], key[:16]), key[16:]
        )
        if not valid or params.get("username") != ["admin"]:
            return self.reply(
                401,
                self.server.login.replace(
                    b"<!--message-->", "用户名或密码错误".encode()
                ),
            )
        token = secrets.token_urlsafe(32)
        with self.server.lock:
            self.server.sessions = {
                t: end for t, end in self.server.sessions.items() if end > now
            }
            self.server.sessions.pop(self.session(), None)
            if len(self.server.sessions) >= 10:
                self.server.sessions.pop(next(iter(self.server.sessions)))
            self.server.sessions[token] = now + TTL
        self.reply(
            303,
            Location="/",
            Set_Cookie=f"wui_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={TTL}",
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Generate a temporary password in this console",
    )
    args = parser.parse_args()
    if args.preview:
        pw, credential = fresh_login()
    else:
        credential = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "login").read_bytes()
    with Panel(args.port, credential) as panel:
        if args.preview:
            print(f"http://127.0.0.1:{panel.server_port}  admin  {pw}", flush=True)
        panel.serve_forever()
