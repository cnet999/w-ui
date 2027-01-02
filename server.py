"""Authenticated w-ui panel and private ImageBuilder gateway."""

import argparse
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import imagebuilder as ib

VERSION = "1.4.1"
REPO_SLUG = "cnet999/w-ui"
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
    "panel.mjs",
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
MAX_USED_FORMS = 4096
MAX_CLIENTS = 1024
MAX_API_BODY = 384 * 1024
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8877
CATALOG_OFFICIAL_HOSTS = frozenset(
    {
        "sysupgrade.openwrt.org",
        "sysupgrade.immortalwrt.org",
        "downloads.openwrt.org",
        "downloads.immortalwrt.org",
    }
)


def parse_semver(tag):
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", str(tag).strip())
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def endpoint(host, port, *, ephemeral=False):
    try:
        ip = ipaddress.ip_address(host)
        number = int(port)
        if (
            "%" in str(host)
            or ip.is_multicast
            or not (0 if ephemeral else 1) <= number <= 65535
        ):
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


def persist_account(path, generation, name, credential):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        filename = Path(tmp.name)
        try:
            tmp.write(
                json.dumps(
                    {
                        "generation": generation,
                        "username": name,
                        "credential": credential.hex(),
                    }
                ).encode()
            )
            tmp.flush()
            os.fsync(tmp.fileno())
        except OSError:
            tmp.close()
            filename.unlink(missing_ok=True)
            raise
    try:
        filename.replace(path)
    finally:
        filename.unlink(missing_ok=True)


class Panel(ThreadingHTTPServer):
    # Linux needs SO_REUSEADDR when systemd restarts just after the HTTP probe.
    allow_reuse_address = os.name == "posix"

    def __init__(
        self, port, credential, host=DEFAULT_HOST, account_path=None, worker=None
    ):
        if len(credential) != 48:
            raise ValueError("登录配置格式错误")
        self.worker = worker
        self.account_path = account_path
        self.csrf_key = secrets.token_bytes(32)
        self.change_after = 0
        self.username = "admin"
        # CLI reset rotates the root-owned generation and invalidates the previous override.
        self.generation = hashlib.sha256(credential).hexdigest()
        if account_path and account_path.exists():
            saved = json.loads(account_path.read_text(encoding="utf8"))
            if saved["generation"] == self.generation:
                self.username = saved["username"]
                credential = bytes.fromhex(saved["credential"])
                if len(credential) != 48:
                    raise ValueError("账户文件损坏")
        self.credential = credential
        self.sessions = {}
        self.used_forms = {}
        self.form_epoch = 0
        self.client_limits = {}
        self._next_try = 0
        self.lock = threading.Lock()
        self.assets = {"/" + name: (ROOT / "site" / name).read_bytes() for name in SITE}
        self.assets["/index.html"] = re.sub(
            rb'id="verTag">v[^<]+<',
            f'id="verTag">v{VERSION}<'.encode(),
            self.assets["/index.html"].replace(
                b"<head>", b'<head><meta name="w-ui-session" content="1">'
            ),
        )
        self.login = (ROOT / "login.html").read_bytes()
        host, port = endpoint(host, port, ephemeral=True)
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), Handler)

    @property
    def next_try(self):
        return self._next_try

    @next_try.setter
    def next_try(self, value):
        self._next_try = value
        if value == 0:
            self.client_limits.clear()

    def csrf(self, token):
        return hmac.new(self.csrf_key, token.encode(), hashlib.sha256).hexdigest()

    def form_token(self, key):
        return hmac.new(
            self.csrf_key,
            f"form:{self.form_epoch}:{key}".encode(),
            hashlib.sha256,
        ).hexdigest()

    def session_info(self, token):
        return {
            "username": self.username,
            "csrf": self.csrf(token),
            "preview": not self.worker,
            "version": VERSION,
        }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"w-ui/{VERSION}"
    sys_version = ""
    timeout = 10

    def log_message(self, *args):
        pass

    def reply(
        self, status, body=b"", mime="text/html; charset=utf-8", length=None, **headers
    ):
        if status >= 400:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        if self.close_connection:
            self.send_header("Connection", "close")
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

    def client_key(self):
        forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if forwarded:
            try:
                return str(ipaddress.ip_address(forwarded))
            except ValueError:
                pass
        return self.client_address[0] if self.client_address else "unknown"

    def _valid_form_key(self, key, now):
        ts_str, sep, nonce = key.partition("_")
        if not sep or not ts_str.isdecimal() or len(nonce) < 16 or len(key) > 80:
            return False
        ts = int(ts_str)
        return 0 <= now - ts <= FORM_TTL

    def login_page(self, status=200, message="", force_new=False):
        # Stateless HMAC binding: anonymous GET floods cannot evict real login forms.
        now = time.monotonic()
        key = "" if force_new else self.cookie_value("wui_form")
        with self.server.lock:
            if (
                not key
                or not self._valid_form_key(key, now)
                or key in self.server.used_forms
            ):
                key = f"{int(now)}_{secrets.token_urlsafe(18)}"
            token = self.server.form_token(key)
        content = self.server.login.replace(b"{{csrf}}", token.encode()).replace(
            b"<!--message-->", html.escape(message).encode()
        )
        if self.server.username != "admin":
            content = content.replace(
                b'value="admin"', 'placeholder="请输入用户名"'.encode()
            )
        self.reply(status, content, Set_Cookie=self.cookie("wui_form", key, FORM_TTL))

    def json_reply(self, obj, code=200, **headers):
        self.reply(
            code,
            json.dumps(obj, ensure_ascii=False).encode(),
            "application/json; charset=utf-8",
            **headers,
        )

    def authenticated(self):
        token = self.cookie_value("wui_session")
        with self.server.lock:
            return (
                token if self.server.sessions.get(token, 0) > time.monotonic() else None
            )

    def worker_socket(self):
        return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

    def worker_call(self, action, data):
        with self.worker_socket() as sock:
            sock.settimeout(20)
            sock.connect(self.server.worker)
            payload = json.dumps(
                {"action": action, "data": data}, ensure_ascii=False
            ).encode()
            if len(payload) > MAX_API_BODY + 4096:
                raise OverflowError("请求过大")
            sock.sendall(payload + b"\n")
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline(32 * 1024 * 1024))

    def _worker_settings(self):
        if not self.server.worker:
            return {}
        try:
            res = self.worker_call("get_settings", {})
            return res if isinstance(res, dict) and "error" not in res else {}
        except (OSError, ValueError, OverflowError):
            return {}

    def catalog_proxy(self, raw_query):
        params = parse_qs(raw_query)
        target = params.get("url", [""])[0].strip()
        if not target or len(target) > 512:
            return self.json_reply({"error": "无效的目录地址"}, 400)
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme != "https" or not parsed.hostname:
            return self.json_reply({"error": "仅允许代理官方 HTTPS 目录地址"}, 400)
        cfg = self._worker_settings()
        allowed_hosts = set(CATALOG_OFFICIAL_HOSTS)
        for key in ("mirror_openwrt", "mirror_immortalwrt"):
            m = cfg.get(key, "")
            if m:
                mh = urllib.parse.urlsplit(m).hostname
                if mh:
                    allowed_hosts.add(mh.lower())
        host = parsed.hostname.lower()
        if host not in allowed_hosts:
            return self.json_reply({"error": "不允许代理该域名"}, 403)
        fetch_url = target
        for osname in ("openwrt", "immortalwrt"):
            official = f"https://downloads.{osname}.org"
            mirror = cfg.get("mirror_" + osname, "")
            if mirror and target.startswith(official + "/"):
                fetch_url = mirror.rstrip("/") + target[len(official) :]
                break

        class StrictCatalogRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                np = urllib.parse.urlsplit(newurl)
                if np.scheme != "https" or (np.hostname or "").lower() not in allowed_hosts:
                    raise ValueError("重定向目标不在白名单中")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        handlers = [StrictCatalogRedirect]
        proxy = cfg.get("proxy", "")
        if proxy:
            handlers.insert(
                0, urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(fetch_url, headers={"User-Agent": f"w-ui/{VERSION}"})
        try:
            with opener.open(req, timeout=25) as resp:
                body = resp.read(24 * 1024 * 1024 + 1)
                if len(body) > 24 * 1024 * 1024:
                    return self.json_reply({"error": "目录响应过大"}, 502)
                self.reply(200, body, "application/json; charset=utf-8")
        except urllib.error.HTTPError as exc:
            exc.close()
            return self.json_reply({"error": f"上游返回 HTTP {exc.code}"}, 502)
        except (OSError, ValueError) as exc:
            return self.json_reply({"error": f"服务端获取目录失败：{exc}"}, 502)

    def check_update(self):
        cfg = self._worker_settings()
        handlers = []
        proxy = cfg.get("proxy", "")
        if proxy:
            handlers.append(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
        opener = urllib.request.build_opener(*handlers)
        url = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"w-ui/{VERSION}",
            },
        )
        try:
            with opener.open(req, timeout=15) as resp:
                data = json.loads(resp.read(256 * 1024).decode("utf8"))
            tag = str(data.get("tag_name", "")).strip()
            has_update = parse_semver(tag) > parse_semver(VERSION)
            return self.json_reply(
                {
                    "current": VERSION,
                    "latest": tag or f"v{VERSION}",
                    "has_update": has_update,
                    "url": data.get("html_url", f"https://github.com/{REPO_SLUG}/releases"),
                    "published_at": data.get("published_at", ""),
                    "upgrade_cmd": f"sudo w-ui upgrade {REPO_SLUG} {tag}" if tag else "",
                }
            )
        except (OSError, ValueError) as exc:
            return self.json_reply({"error": f"检查更新失败：{exc}"}, 502)

    def upload_package(self):
        token = self.authenticated()
        if not token:
            return self.json_reply({"error": "请重新登录"}, 401)
        csrf = self.headers.get("X-WUI-CSRF", "")
        if not csrf.isascii() or not hmac.compare_digest(csrf, self.server.csrf(token)):
            return self.json_reply({"error": "请求校验失败，请刷新页面"}, 403)
        if not self.server.worker:
            return self.json_reply(
                {"error": "预览模式未连接构建服务，请在 Linux 服务器安装 w-ui。"}, 503
            )
        raw_name = urllib.parse.unquote(self.headers.get("X-WUI-Filename", "")).strip()
        if not ib.PKG_FILE.fullmatch(raw_name):
            return self.json_reply({"error": "仅支持上传有效的 .ipk 或 .apk 文件"}, 400)
        size_hdr = self.headers.get("Content-Length", "")
        if not size_hdr.isdecimal() or not 1 <= int(size_hdr) <= 64 * 1024 * 1024:
            return self.json_reply({"error": "文件大小须在 1 字节至 64 MiB 之间"}, 400)
        size = int(size_hdr)
        try:
            with self.worker_socket() as sock:
                sock.settimeout(300)
                self.connection.settimeout(300)
                sock.connect(self.server.worker)
                header = (
                    json.dumps(
                        {"action": "upload_pkg", "data": {"name": raw_name, "size": size}},
                        ensure_ascii=False,
                    ).encode()
                    + b"\n"
                )
                sock.sendall(header)
                remaining = size
                while remaining > 0:
                    chunk = self.rfile.read(min(256 * 1024, remaining))
                    if not chunk:
                        return self.json_reply({"error": "上传连接中断"}, 400)
                    sock.sendall(chunk)
                    remaining -= len(chunk)
                with sock.makefile("rb") as stream:
                    result = json.loads(stream.readline(1024 * 1024))
                    if "error" in result:
                        return self.json_reply(result, 400)
                    return self.json_reply(result)
        except (OSError, ValueError):
            return self.json_reply(
                {"error": "本地构建服务不可用，请检查 sudo w-ui status。"}, 503
            )

    def local(self, action, data, timeout=20):
        if not self.server.worker:
            return self.json_reply(
                {"error": "预览模式未连接构建服务，请在 Linux 服务器安装 w-ui。"}, 503
            )
        sent = False
        try:
            with self.worker_socket() as sock:
                sock.settimeout(timeout)
                sock.connect(self.server.worker)
                payload = json.dumps(
                    {"action": action, "data": data}, ensure_ascii=False
                ).encode()
                if len(payload) > MAX_API_BODY + 4096:
                    return self.json_reply({"error": "请求过大"}, 413)
                sock.sendall(payload + b"\n")
                with sock.makefile("rb") as stream:
                    result = json.loads(stream.readline(32 * 1024 * 1024))
                    if "error" in result:
                        return self.json_reply(result, 400)
                    if action != "download":
                        return self.json_reply(result)
                    filename = result["name"]
                    if not re.fullmatch(
                        r"[a-zA-Z0-9_][a-zA-Z0-9_.,+-]{0,239}", filename
                    ):
                        raise ValueError
                    size = int(result["size"])
                    sent = True
                    self.reply(
                        200,
                        mime="application/octet-stream",
                        length=size,
                        Content_Disposition=f'attachment; filename="{filename}"',
                    )
                    if self.command != "HEAD":
                        sock.settimeout(300)
                        self.connection.settimeout(300)
                        shutil.copyfileobj(stream, self.wfile, 256 * 1024)
        except (OSError, ValueError, KeyError):
            if not sent:
                return self.json_reply(
                    {"error": "本地构建服务不可用，请检查 sudo w-ui status。"}, 503
                )

    def change_account(self, token, data):
        srv = self.server
        name = data.get("username")
        current = data.get("current")
        password = data.get("password", "")
        if not all(
            isinstance(x, str) for x in (name, current, password)
        ) or not re.fullmatch(r"[\w.@+-]{1,48}", name):
            return self.json_reply(
                {"error": "用户名请使用 1 至 48 位字母、汉字、数字或 _ . @ + -"}, 400
            )
        if not current or len(current.encode()) > 256:
            return self.json_reply({"error": "请输入当前密码"}, 400)
        if password != data.get("confirm", "") or (
            password and not (8 <= len(password) and len(password.encode()) <= 256)
        ):
            return self.json_reply(
                {"error": "新密码至少 8 个字符，最多 256 字节，两次输入须一致"}, 400
            )
        with srv.lock:
            if time.monotonic() < srv.change_after:
                return self.json_reply({"error": "操作过快，请稍后重试"}, 429)
            srv.change_after = time.monotonic() + 1
            old = srv.credential
        if not hmac.compare_digest(password_hash(current, old[:16]), old[16:]):
            return self.json_reply({"error": "当前密码错误"}, 400)
        salt = secrets.token_bytes(16)
        credential = salt + password_hash(password, salt) if password else old
        new = secrets.token_urlsafe(32)
        with srv.lock:
            if srv.sessions.get(token, 0) <= time.monotonic():
                return self.json_reply({"error": "请重新登录"}, 401)
            if not password and name == srv.username:
                return self.json_reply({"error": "请修改用户名或填写新密码"}, 400)
            if srv.account_path:
                try:
                    persist_account(srv.account_path, srv.generation, name, credential)
                except OSError:
                    return self.json_reply(
                        {"error": "无法保存账号，原登录信息仍有效。请检查磁盘和权限。"},
                        500,
                    )
            srv.username, srv.credential = name, credential
            srv.form_epoch += 1
            srv.used_forms.clear()
            srv.client_limits.clear()
            srv.sessions = {new: time.monotonic() + TTL}
            srv.next_try = 0
        self.json_reply(
            srv.session_info(new), Set_Cookie=self.cookie("wui_session", new, TTL)
        )

    def api_post(self):
        if self.path == "/api/packages/upload":
            return self.upload_package()
        token = self.authenticated()
        if not token:
            return self.json_reply({"error": "请重新登录"}, 401)
        csrf = self.headers.get("X-WUI-CSRF", "")
        if (
            self.headers.get_content_type() != "application/json"
            or not csrf.isascii()
            or not hmac.compare_digest(csrf, self.server.csrf(token))
        ):
            return self.json_reply({"error": "请求校验失败，请刷新页面"}, 403)
        size = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,6}", size) or not 1 <= int(size) <= MAX_API_BODY:
            return self.json_reply({"error": "请求大小不正确"}, 400)
        try:
            data = json.loads(self.rfile.read(int(size)).decode())
            if not isinstance(data, dict):
                return self.json_reply({"error": "需要 JSON 对象"}, 400)
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return self.json_reply({"error": "请求格式不正确"}, 400)
        if self.authenticated() != token:
            return self.json_reply({"error": "请重新登录"}, 401)
        if self.path == "/api/account":
            return self.change_account(token, data)
        if self.path == "/api/settings":
            return self.local("save_settings", data)
        if self.path == "/api/webhook-test":
            return self.local("webhook_test", data)
        if self.path == "/api/packages/fetch":
            return self.local("fetch_package", data, timeout=180)
        if self.path == "/api/packages/delete":
            return self.local("delete_package", data)
        if self.path in (
            "/api/build",
            "/api/preload",
            "/api/cancel",
            "/api/clear",
            "/api/delete",
            "/api/cleanup",
        ):
            return self.local(self.path[5:], data)
        return self.reply(404)

    def do_GET(self):
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
        except ValueError:
            return self.reply(400)
        if path.startswith("/api/"):
            token = self.authenticated()
            if not token:
                return self.json_reply({"error": "登录已过期"}, 401)
            if path == "/api/session":
                return self.json_reply(self.server.session_info(token))
            if path == "/api/packages":
                if not self.server.worker:
                    return self.json_reply({"packages": [], "preview": True})
                return self.local("list_packages", {})
            if path == "/api/feed-packages":
                if not self.server.worker:
                    return self.json_reply({"feeds": [], "packages": {}, "local_files": []})
                q = parse_qs(parsed.query)
                return self.local(
                    "feed_packages",
                    {
                        "os": q.get("os", [""])[0],
                        "version": q.get("version", [""])[0],
                        "arch": q.get("arch", [""])[0],
                        "refresh": q.get("refresh", [""])[0] == "1",
                    },
                    timeout=45,
                )
            if path == "/api/settings":
                if not self.server.worker:
                    return self.json_reply({"preview": True})
                return self.local("get_settings", {})
            if path == "/api/system":
                if not self.server.worker:
                    info = ib.diagnostics()
                    info["version"] = VERSION
                    info["preview"] = True
                    return self.json_reply(info)
                try:
                    info = self.worker_call("system", {})
                    if "error" in info:
                        return self.json_reply(info, 400)
                    info["version"] = VERSION
                    return self.json_reply(info)
                except (OSError, ValueError, OverflowError):
                    return self.json_reply(
                        {"error": "本地构建服务不可用，请检查 sudo w-ui status。"}, 503
                    )
            if path == "/api/update-check":
                return self.check_update()
            if path == "/api/catalog":
                return self.catalog_proxy(parsed.query)
            if path == "/api/status":
                return self.local("status", {"cache": parsed.query != "jobs"})
            match = re.fullmatch(r"/api/log/([a-f0-9]{32})", path)
            if match:
                return self.local("log", {"id": match[1]})
            match = re.fullmatch(r"/api/download/([a-f0-9]{32})/([0-9]{1,4})", path)
            if match:
                return self.local(
                    "download",
                    {
                        "id": match[1],
                        "index": int(match[2]),
                        "head": self.command == "HEAD",
                    },
                )
            return self.reply(404)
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
        if self.path.startswith("/api/"):
            return self.api_post()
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
        client = self.client_key()
        with self.server.lock:
            used = self.server.used_forms
            while used:
                first = next(iter(used))
                if used[first] > now:
                    break
                del used[first]
            valid_form = (
                self._valid_form_key(form_id, now)
                and form_id not in used
                and submitted.isascii()
                and hmac.compare_digest(submitted, self.server.form_token(form_id))
            )
            client_next, fails = self.server.client_limits.get(client, (0, 0))
            limited = now < self.server.next_try or now < client_next
            if valid_form and not limited:
                if len(used) >= MAX_USED_FORMS:
                    del used[next(iter(used))]
                used[form_id] = int(form_id.partition("_")[0]) + FORM_TTL
                if len(self.server.client_limits) >= MAX_CLIENTS and client not in self.server.client_limits:
                    del self.server.client_limits[next(iter(self.server.client_limits))]
                self.server.client_limits[client] = (now + 1, fails)
        if not valid_form:
            return self.login_page(
                403,
                "登录页面已过期，请重新输入密码。请允许 Cookie 并关闭代理缓存。",
                force_new=True,
            )
        if limited:
            return self.login_page(429, "操作过快，请稍后再试")
        with self.server.lock:
            key = self.server.credential
            username = self.server.username
        valid = hmac.compare_digest(
            password_hash(params.get("password", [""])[0], key[:16]), key[16:]
        )
        if not valid or params.get("username") != [username]:
            with self.server.lock:
                _, prev_fails = self.server.client_limits.get(client, (0, 0))
                new_fails = min(prev_fails + 1, 6)
                backoff = min(30, 1 << (new_fails - 1))
                self.server.client_limits[client] = (time.monotonic() + backoff, new_fails)
            return self.login_page(401, "用户名或密码错误", force_new=True)
        token = secrets.token_urlsafe(32)
        with self.server.lock:
            if self.server.credential != key or self.server.username != username:
                return self.reply(401, "登录信息已更新，请重新登录".encode())
            self.server.client_limits.pop(client, None)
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
    parser.add_argument(
        "--port", type=int, default=os.environ.get("WUI_PORT", DEFAULT_PORT)
    )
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
    state = (
        None if args.preview else Path(os.environ["STATE_DIRECTORY"]) / "account.json"
    )
    worker = None if args.preview else "/run/w-ui-builder/control"
    with Panel(port, credential, host, state, worker) as panel:
        if args.preview:
            print(f"http://{address(host, panel.server_port)}  admin  {pw}", flush=True)
        panel.serve_forever()
