"""Authenticated static file host. All ASU traffic stays in the browser."""

import argparse
import hashlib
import hmac
import ipaddress
import os
import secrets
import socket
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
FORM_TTL = 1800
MAX_FORMS = 1024
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8877


def endpoint(host, port, *, ephemeral=False):
    try:
        ip = ipaddress.ip_address(host)
        number = int(port)
        if "%" in str(host) or ip.is_multicast or not (0 if ephemeral else 1) <= number <= 65535:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError("请输入本机 IPv4 或 IPv6 地址和 1 至 65535 的端口") from exc
    return str(ip), number


def address(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def fresh_login():
    password, salt = secrets.token_urlsafe(18), secrets.token_bytes(16)
    return password, salt + password_hash(password, salt)


class Panel(ThreadingHTTPServer):
    # Linux needs SO_REUSEADDR when systemd restarts just after the HTTP probe.
    allow_reuse_address = os.name == "posix"

    def __init__(self, port, credential, host=DEFAULT_HOST):
        if len(credential) != 48:
            raise ValueError("登录配置格式错误")
        self.credential = credential
        self.sessions = {}
        self.forms = {}
        self.next_try = 0
        self.lock = threading.Lock()
        self.assets = {"/" + name: (ROOT / "site" / name).read_bytes() for name in SITE}
        self.assets["/index.html"] = self.assets["/index.html"].replace(
            b"<head>", b'<head><meta name="w-ui-session" content="1">'
        )
        self.login = (ROOT / "login.html").read_bytes()
        host, port = endpoint(host, port, ephemeral=True)
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "w-ui/1.1.0"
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

    def cookie_value(self, name):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            return cookie[name].value
        except (CookieError, KeyError):
            return ""

    def cookie(self, name, token, lifetime):
        # The external address is not an authorization signal. These hints
        # can only strengthen cookies, never bypass authentication.
        https = (
            self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
            == "https"
            or self.headers.get("Origin", "").lower().startswith("https://")
            or self.headers.get("X-Forwarded-Ssl", "").lower() == "on"
        )
        return (
            f"{name}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={lifetime}"
            + ("; Secure" if https else "")
        )

    def login_page(self, status=200, message=""):
        # A pre-login cookie binds the hidden form token to this browser.
        # Expiry order matches insertion order, keeping cleanup bounded.
        now = time.monotonic()
        forms = self.server.forms
        key = self.cookie_value("wui_form")
        with self.server.lock:
            while forms:
                first = next(iter(forms))
                if forms[first][0] > now:
                    break
                del forms[first]
            if key not in forms:
                if len(forms) >= MAX_FORMS:
                    del forms[next(iter(forms))]
                key = secrets.token_urlsafe(32)
                forms[key] = (now + FORM_TTL, secrets.token_urlsafe(32))
            _, token = forms[key]
        content = self.server.login.replace(b"{{csrf}}", token.encode()).replace(
            b"<!--message-->", message.encode()
        )
        self.reply(status, content, Set_Cookie=self.cookie("wui_form", key, FORM_TTL))

    def do_GET(self):
        try:
            path = urlsplit(self.path).path
        except ValueError:
            return self.reply(400)
        if path == "/":
            path = "/index.html"
        if path not in self.server.assets:
            return self.reply(HTTPStatus.NOT_FOUND)
        if path not in PUBLIC:
            with self.server.lock:
                valid = (
                    self.server.sessions.get(self.cookie_value("wui_session"), 0)
                    > time.monotonic()
                )
            if not valid:
                if path == "/index.html":
                    return self.login_page()
                return self.reply(401)
        self.reply(200, self.server.assets[path], MIME[path.split(".")[-1]])

    do_HEAD = do_GET

    def do_POST(self):
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self.reply(403, "请在面板所在页面完成操作。".encode())
        if self.path == "/logout" and self.headers.get("X-W-UI") == "1":
            with self.server.lock:
                self.server.sessions.pop(self.cookie_value("wui_session"), None)
            return self.reply(
                204,
                Set_Cookie=self.cookie("wui_session", "", 0),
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
            params = parse_qs(self.rfile.read(int(size)).decode(), max_num_fields=3)
        except ValueError:
            return self.reply(400)
        now = time.monotonic()
        form_id = self.cookie_value("wui_form")
        submitted = params.get("csrf", [""])[0]
        with self.server.lock:
            expiry, expected = self.server.forms.get(form_id, (0, ""))
            valid_form = (
                expiry > now
                and submitted.isascii()
                and hmac.compare_digest(submitted, expected)
            )
            limited = now < self.server.next_try
            if valid_form and not limited:
                del self.server.forms[form_id]
                self.server.next_try = now + 1
        if not valid_form:
            return self.login_page(
                403, "登录页面已过期，请重新输入密码。请允许 Cookie 并关闭代理缓存。"
            )
        if limited:
            return self.login_page(429, "请稍后再试")
        key = self.server.credential
        valid = hmac.compare_digest(
            password_hash(params.get("password", [""])[0], key[:16]), key[16:]
        )
        if not valid or params.get("username") != ["admin"]:
            return self.login_page(401, "用户名或密码错误")
        token = secrets.token_urlsafe(32)
        with self.server.lock:
            self.server.sessions = {
                t: end for t, end in self.server.sessions.items() if end > now
            }
            self.server.sessions.pop(self.cookie_value("wui_session"), None)
            if len(self.server.sessions) >= 10:
                self.server.sessions.pop(next(iter(self.server.sessions)))
            self.server.sessions[token] = now + TTL
        self.reply(
            303,
            Location="/",
            Set_Cookie=self.cookie("wui_session", token, TTL),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("WUI_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=os.environ.get("WUI_PORT", DEFAULT_PORT))
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Generate a temporary password in this console",
    )
    args = parser.parse_args()
    try:
        host, port = endpoint(args.host, args.port, ephemeral=args.preview)
    except ValueError as exc:
        parser.error(str(exc))
    if args.preview:
        pw, credential = fresh_login()
    else:
        credential = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "login").read_bytes()
    with Panel(port, credential, host) as panel:
        if args.preview:
            print(f"http://{address(host, panel.server_port)}  admin  {pw}", flush=True)
        panel.serve_forever()
