"""Build a single job with verified upstream ImageBuilder files. No shell input from the web."""

import concurrent.futures
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, contextmanager
from pathlib import Path

MIB = 1024**2
RESERVE = 512 * MIB
ALLOWED = {
    "os": r"openwrt|immortalwrt",
    "version": r"SNAPSHOT|\d{2}\.\d{2}(?:\.\d+(?:-rc\d+)?|-rc\d+|-SNAPSHOT)",
    "target": r"[a-z0-9_][a-z0-9_-]{0,47}/[a-z0-9_][a-z0-9_-]{0,47}",
    "profile": r"[a-zA-Z0-9_][a-zA-Z0-9_.,+-]{0,159}",
    "filesystem": r"ext4|squashfs|ubifs|jffs2|jffs2-nand|erofs|targz|cpiogz|",
    "host": r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?|",
    "ip": r"[0-9.]{0,15}",
}
FILENAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.,+-]{0,239}")
PKG_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+~-]{0,200}\.(?:ipk|apk)")
FEED_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
PROTECTED_PACKAGES = frozenset(
    {
        "busybox",
        "base-files",
        "libc",
        "libgcc1",
        "kernel",
        "procd",
        "ubox",
        "ubus",
        "uci",
        "netifd",
        "opkg",
        "apk-mbedtls",
        "apk-openssl",
        "fstools",
        "mtd",
        "dropbear",
    }
)
EXTRA_FILE_PATH = re.compile(
    r"/(?:etc|root|usr/share|www)(?:/[A-Za-z0-9._-]+)+"
)
REQUIRED_TOOLS = (
    "make",
    "tar",
    "zstd",
    "xz",
    "gawk",
    "bash",
    "perl",
    "rsync",
    "unzip",
    "file",
    "patch",
    "which",
    "bzip2",
    "wget",
)
_RUNTIME = threading.local()


class CancelledError(ValueError):
    """Raised when the user cancels a queued or running build job."""


@contextmanager
def runtime_context(*, proxy="", mirror="", verify_gpg=False, cancel=None):
    prev = getattr(_RUNTIME, "ctx", None)
    _RUNTIME.ctx = {
        "proxy": proxy or "",
        "mirror": (mirror or "").rstrip("/"),
        "verify_gpg": bool(verify_gpg),
        "cancel": cancel,
    }
    try:
        yield
    finally:
        if prev is None:
            if hasattr(_RUNTIME, "ctx"):
                delattr(_RUNTIME, "ctx")
        else:
            _RUNTIME.ctx = prev


def _ctx():
    return getattr(_RUNTIME, "ctx", None) or {}


def _check_cancel():
    cancel = _ctx().get("cancel")
    if cancel is not None and cancel.is_set():
        raise CancelledError("任务已被用户取消")


def _make_opener():
    proxy = _ctx().get("proxy", "")
    if proxy:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}), HTTPSOnly
        )
    return urllib.request.build_opener(HTTPSOnly)


def validate_url(url, *, allow_http=False, allow_socks=False):
    if not isinstance(url, str):
        raise TypeError("地址格式无效")
    url = url.strip()
    if not url:
        return ""
    if len(url) > 512 or any(c in url for c in "\r\n\x00 \t"):
        raise ValueError("地址包含非法字符或过长")
    parsed = urllib.parse.urlsplit(url)
    schemes = {"https"}
    if allow_http:
        schemes.add("http")
    if allow_socks:
        schemes.update({"socks5", "socks5h"})
    if parsed.scheme.lower() not in schemes or not parsed.hostname:
        raise ValueError("仅支持有效的 HTTPS 地址" if not allow_http else "代理或地址协议不受支持")
    return url.rstrip("/")


def release_branch(version):
    m = re.match(r"^(\d{2}\.\d{2})", str(version or ""))
    return m[1] if m else "SNAPSHOT"


def validate_feed_template(url):
    if not isinstance(url, str):
        raise TypeError("软件源地址格式无效")
    url = url.strip().rstrip("/")
    if not url or len(url) > 512 or any(c in url for c in "\r\n\x00 \t'\"`$;|&<>\\"):
        raise ValueError("软件源地址包含非法字符或过长")
    # Check template validity by substituting sample values.
    sample = (
        url.replace("{release}", "24.10")
        .replace("{version}", "24.10.1")
        .replace("{arch}", "x86_64")
    )
    if "{" in sample or "}" in sample:
        raise ValueError("软件源地址仅支持 {release}、{version}、{arch} 模板变量")
    parsed = urllib.parse.urlsplit(sample)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("自定义软件源仅支持 HTTPS 地址")
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValueError("软件源地址不能指向本机回环地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            raise ValueError("软件源地址不能指向回环或链路本地地址")
    except ValueError as exc:
        if "软件源" in str(exc):
            raise
    return url


def expand_feed_url(template, version, arch):
    resolved = (
        template.replace("{release}", release_branch(version))
        .replace("{version}", version)
        .replace("{arch}", arch)
    )
    return validate_url(resolved)


def _parse_control_fields(raw_text):
    fields = {}
    for line in raw_text.splitlines():
        if ":" in line and not line.startswith((" ", "\t")):
            k, _, v = line.partition(":")
            fields[k.strip().lower()] = v.strip()
    return fields


def _extract_ipk_control(path):
    raw = path.read_bytes()
    # Standard OpenWrt .ipk is either a gzipped tar archive or an ar archive containing control.tar.gz.
    def read_control_tar(tar_bytes):
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as ct:
            for member in ct.getmembers():
                if member.name.lstrip("./") == "control" and member.isfile():
                    f = ct.extractfile(member)
                    if f:
                        return _parse_control_fields(f.read(65536).decode("utf8", "replace"))
        return {}

    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as outer:
            for member in outer.getmembers():
                if member.name.lstrip("./").startswith("control.tar") and member.isfile():
                    f = outer.extractfile(member)
                    if f:
                        return read_control_tar(f.read(2 * MIB))
    except (tarfile.TarError, OSError):
        pass
    if raw.startswith(b"!<arch>\n"):
        pos = 8
        while pos + 60 <= len(raw):
            hdr = raw[pos : pos + 60]
            name = hdr[:16].decode("ascii", "ignore").strip().rstrip("/")
            size_str = hdr[48:58].decode("ascii", "ignore").strip()
            if not size_str.isdigit():
                break
            size = int(size_str)
            body = raw[pos + 60 : pos + 60 + size]
            if name.startswith("control.tar"):
                try:
                    return read_control_tar(body)
                except (tarfile.TarError, OSError):
                    break
            pos += 60 + size + (size % 2)
    return {}


def _extract_apk_pkginfo(path):
    try:
        with tarfile.open(path, mode="r:*") as tf:
            for member in tf.getmembers():
                if member.name.lstrip("./") == ".PKGINFO" and member.isfile():
                    f = tf.extractfile(member)
                    if f:
                        info = {}
                        for line in f.read(65536).decode("utf8", "replace").splitlines():
                            if "=" in line and not line.startswith("#"):
                                k, _, v = line.partition("=")
                                info[k.strip().lower()] = v.strip()
                        return info
    except (tarfile.TarError, OSError):
        pass
    return {}


def parse_package_metadata(path):
    name = path.name
    fmt = "apk" if name.endswith(".apk") else "ipk"
    pkg = ""
    ver = ""
    arch = ""
    if fmt == "ipk":
        fields = _extract_ipk_control(path)
        pkg = fields.get("package", "")
        ver = fields.get("version", "")
        arch = fields.get("architecture", "")
    else:
        fields = _extract_apk_pkginfo(path)
        pkg = fields.get("pkgname", "")
        ver = fields.get("pkgver", "")
        arch = fields.get("arch", "")
    if not pkg:
        stem = name[: -len(fmt) - 1]
        if fmt == "ipk":
            pkg = stem.split("_")[0]
        else:
            m = re.match(r"^([A-Za-z0-9_][A-Za-z0-9_.+-]*?)-\d", stem)
            pkg = m[1] if m else stem
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", pkg):
        pkg = ""
    return {
        "name": name,
        "pkg": pkg,
        "version": ver,
        "arch": arch,
        "format": fmt,
        "size": path.stat().st_size,
        "sha256": sha256(path),
    }


def parse_opkg_packages_text(text):
    pkgs = {}
    cur_pkg = ""
    cur_ver = ""
    for line in text.splitlines():
        if not line.strip():
            if cur_pkg:
                pkgs[cur_pkg] = cur_ver
                cur_pkg = cur_ver = ""
            continue
        if line.startswith("Package:"):
            cur_pkg = line.split(":", 1)[1].strip()
        elif line.startswith("Version:"):
            cur_ver = line.split(":", 1)[1].strip()
    if cur_pkg:
        pkgs[cur_pkg] = cur_ver
    return {
        k: v
        for k, v in pkgs.items()
        if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", k)
    }


def fetch_feed_index(feed, version, arch, proxy=""):
    base = expand_feed_url(feed["url"], version, arch)
    handlers = [HTTPSOnly]
    if proxy:
        handlers.insert(0, urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)

    def get_bytes(url, limit=8 * MIB):
        req = urllib.request.Request(url, headers={"User-Agent": "w-ui"})
        with opener.open(req, timeout=15) as resp:
            data = resp.read(limit + 1)
            if len(data) > limit:
                raise ValueError("索引文件过大")
            return data

    root_url = base.removesuffix("/packages.adb")
    # 1. Try JSON index (fastest, used by OpenWrt/ImmortalWrt and some third-party mirrors)
    try:
        doc = json.loads(get_bytes(root_url + "/index.json").decode("utf8"))
        if isinstance(doc.get("packages"), dict):
            pkgs = {
                k: str(v)
                for k, v in doc["packages"].items()
                if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", str(k))
            }
            return {"packages": pkgs, "format": "json", "url": root_url, "error": ""}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    # 2. Try opkg Packages.gz
    try:
        raw = gzip.decompress(get_bytes(root_url + "/Packages.gz")).decode("utf8", "replace")
        pkgs = parse_opkg_packages_text(raw)
        if pkgs:
            return {"packages": pkgs, "format": "opkg", "url": root_url, "error": ""}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    # 3. Try plain opkg Packages
    try:
        raw = get_bytes(root_url + "/Packages").decode("utf8", "replace")
        pkgs = parse_opkg_packages_text(raw)
        if pkgs:
            return {"packages": pkgs, "format": "opkg", "url": root_url, "error": ""}
    except (OSError, ValueError, http.client.HTTPException):
        pass
    # 4. Try apk packages.adb (OpenWrt 25.12+)
    adb_url = base if base.endswith("/packages.adb") else root_url + "/packages.adb"
    try:
        raw = get_bytes(adb_url, limit=12 * MIB)
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        # Extract recognizable luci/proxy/package identifiers cleanly from ADB strings if present.
        found = {}
        for m in re.finditer(
            rb"\x00((?:luci-(?:app|i18n|theme|proto)-[a-z0-9][a-z0-9._+-]{1,80}|(?:sing-box|xray-core|mihomo|chinadns-ng|dnsmasq-full|nikki|v2ray-geodata|geoview|hysteria|tuic-client|shadowsocks[a-z0-9-]*|trojan[a-z0-9-]*|mosdns|adguardhome)))\x00",
            raw,
        ):
            name = m[1].decode("ascii", "ignore")
            if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", name):
                found[name] = "apk"
        return {"packages": found, "format": "apk", "url": root_url, "error": ""}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return {"packages": {}, "format": "", "url": root_url, "error": str(exc)}


def validate(data):
    allowed_keys = set(ALLOWED) | {"size", "packages", "custom_script", "extra_files"}
    if not isinstance(data, dict) or set(data) - allowed_keys:
        raise ValueError("构建参数无效")
    req = {}
    for key, pattern in ALLOWED.items():
        value = data.get(key, "")
        if not isinstance(value, str) or not re.fullmatch(pattern, value, re.ASCII):
            raise ValueError("无效的构建参数：" + key)
        req[key] = value
    if req["ip"]:
        try:
            addr = ipaddress.IPv4Address(req["ip"])
            if not any(
                addr in ipaddress.ip_network(n)
                for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ) or addr.packed[-1] in (0, 255):
                raise ValueError
        except ValueError:
            raise ValueError("请输入有效的内网 LAN 地址") from None
    size = data.get("size", 0)
    if type(size) is not int or not 0 <= size <= 4096:
        raise ValueError("自定义根分区须为 1 至 4096 MB")
    pkgs = data.get("packages", [])
    if (
        not isinstance(pkgs, list)
        or len(pkgs) > 512
        or any(
            not isinstance(p, str)
            or not re.fullmatch(r"-?[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", p)
            for p in pkgs
        )
    ):
        raise ValueError("软件包名称无效或数量超过 512 个")
    for p in pkgs:
        if p.startswith("-") and p[1:] in PROTECTED_PACKAGES:
            raise ValueError("不能移除核心系统包：" + p[1:])
    result = dict(req, size=size, packages=sorted(set(pkgs)))
    script = data.get("custom_script", "")
    if script:
        if (
            not isinstance(script, str)
            or "\x00" in script
            or len(script.encode("utf8")) > 16 * 1024
        ):
            raise ValueError("自定义启动脚本须为 16 KiB 以内的纯文本")
        result["custom_script"] = script.replace("\r\n", "\n")
    extra_files = data.get("extra_files", [])
    if extra_files:
        if not isinstance(extra_files, list) or len(extra_files) > 16:
            raise ValueError("注入文件最多支持 16 个")
        cleaned = []
        seen_paths = set()
        total_bytes = 0
        for entry in extra_files:
            if not isinstance(entry, dict):
                raise TypeError("注入文件格式无效")
            fpath = entry.get("path", "")
            content = entry.get("content", "")
            if (
                not isinstance(fpath, str)
                or not isinstance(content, str)
                or not EXTRA_FILE_PATH.fullmatch(fpath)
                or ".." in fpath.split("/")
                or fpath in seen_paths
                or "\x00" in content
            ):
                raise ValueError("注入文件路径无效或重复：" + str(fpath))
            raw_len = len(content.encode("utf8"))
            total_bytes += raw_len
            if raw_len > 64 * 1024 or total_bytes > 256 * 1024:
                raise ValueError("注入文件大小超出限制（单文件 64 KiB，总计 256 KiB）")
            seen_paths.add(fpath)
            cleaned.append({"path": fpath, "content": content.replace("\r\n", "\n")})
        result["extra_files"] = cleaned
    return result


def cache_key(req):
    return "-".join((req["os"], req["version"], req["target"].replace("/", "-")))


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(MIB), b""):
            h.update(block)
    return h.hexdigest()


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def space(path, needed=0):
    if shutil.disk_usage(path).free < RESERVE + needed:
        raise ValueError("可用空间不足。请手动清理缓存或旧固件后重试，已有固件会保留。")


def environment():
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        return "官方 ImageBuilder 需要 x86_64 Linux 服务器"
    missing = [x for x in REQUIRED_TOOLS if not shutil.which(x)]
    if missing:
        return "缺少 " + ", ".join(missing) + "，请在服务器运行 sudo w-ui deps"
    return ""


def diagnostics(work=None):
    tools = {x: bool(shutil.which(x)) for x in (*REQUIRED_TOOLS, "gpg")}
    mem_total = 0
    mem_avail = 0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="ascii", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1]) * 1024
        except (OSError, ValueError):
            pass
    dirs = []
    candidates = [work, *PRIVATE_TEMP_DIRS] if work else list(PRIVATE_TEMP_DIRS)
    for d in candidates:
        p = Path(d)
        info = {"path": str(p), "exists": p.is_dir(), "exec": None, "free": 0}
        if info["exists"]:
            try:
                info["free"] = shutil.disk_usage(p).free
            except OSError:
                pass
            if hasattr(os, "statvfs"):
                try:
                    info["exec"] = not bool(
                        os.statvfs(p).f_flag & getattr(os, "ST_NOEXEC", 0)
                    )
                except OSError:
                    pass
        dirs.append(info)
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 1,
        "mem_total": mem_total,
        "mem_available": mem_avail,
        "tools": tools,
        "dirs": dirs,
        "reason": environment(),
    }


class HTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("官方源返回了非 HTTPS 跳转")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def quiet(message="", progress=None):
    pass


class TransferError(ValueError):
    """Transient failure. Preserve partial archives for a subsequent attempt."""


def network_error(exc, reading):
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(exc, urllib.error.HTTPError):
        exc.close()
        message = f"下载源返回 HTTP {exc.code}"
        if exc.code not in (408, 429, 500, 502, 503, 504):
            return ValueError(message)
    elif isinstance(reason, socket.gaierror):
        message = f"DNS 解析失败（{reason.errno}），请检查服务器 DNS"
    elif isinstance(reason, ssl.SSLCertVerificationError):
        return ValueError("TLS 证书校验失败，请检查服务器时间和 CA 证书")
    elif isinstance(reason, ssl.SSLError):
        message = "TLS 连接异常（" + (getattr(reason, "reason", None) or "SSL") + "）"
    elif isinstance(reason, TimeoutError):
        message = "读取数据超时" if reading else "连接或等待响应超时"
    elif isinstance(reason, ConnectionRefusedError):
        message = "下载源拒绝连接"
    elif isinstance(reason, (ConnectionError, http.client.HTTPException)):
        message = "连接中断（" + type(reason).__name__ + "）"
    else:
        code = getattr(reason, "errno", None)
        message = (
            "网络请求失败（"
            + type(reason).__name__
            + (f" {code}" if code else "")
            + "）"
        )
    return TransferError(message)


def response_size(response, offset, limit):
    length = response.headers.get("Content-Length", "")
    size = int(length) if length.isdigit() else None
    if response.status == 206:
        span = re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", "")
        )
        if not span:
            raise TransferError("续传范围无效")
        first, last, total = map(int, span.groups())
        if (
            not offset
            or first != offset
            or last < first
            or last + 1 != total
            or size not in (None, total - first)
        ):
            raise TransferError("续传范围不匹配")
        size = total
    elif response.status != 200:
        raise ValueError(f"下载源返回 HTTP {response.status}")
    if size is not None and size > limit:
        raise ValueError("下载文件超出大小限制")
    return size


def receive(response, limit, output, progress, deadline, report, block):
    offset = progress["received"]
    if offset and response.status == 200:
        report("下载源返回完整文件，从头下载")
        offset = 0
    try:
        total = limit if block else response_size(response, offset, limit)
    except TransferError:
        if offset:
            output.unlink()
        raise
    name = progress["name"]
    size = f"{total} 字节" if total is not None else "大小未知"
    progress = dict(progress, received=offset, total=total, phase="reading")
    report(f"HTTP {response.status} · {name} · {size}", progress)
    received = previous = offset
    tick = last_log = time.monotonic()
    with output.open("ab" if offset else "wb") if output else io.BytesIO() as out:
        while True:
            _check_cancel()
            if time.monotonic() >= deadline:
                raise TransferError("下载总时长超限")
            try:
                chunk = response.read1(128 * 1024)
            except (OSError, http.client.HTTPException) as exc:
                raise network_error(exc, True) from exc
            if not chunk:
                break
            received += len(chunk)
            if received > limit or (total is not None and received > total):
                raise ValueError("下载数据超出预期大小")
            if output:
                space(output.parent, len(chunk))
            out.write(chunk)
            now = time.monotonic()
            if now - tick >= 0.75 or received == len(chunk) + offset:
                rate = (
                    int((received - previous) / (now - tick))
                    if now - tick >= 0.5
                    else 0
                )
                progress = dict(progress, received=received, rate=rate)
                line = ""
                if now - last_log >= 15:
                    line = f"{name} 已接收 {received} 字节，{rate // 1024} KiB/s"
                    last_log = now
                report(line, progress)
                previous, tick = received, now
        if not received or (total is not None and received != total):
            raise TransferError(f"文件不完整，收到 {received} 字节，预期 {size}")
        if not output:
            return out.getvalue()
    return received


class RangeUnsupported(Exception):
    pass


THREADS = 4
BLOCK = 4 * MIB
RETRY_BLOCK = MIB


def parallel_download(url, output, total, report):
    # Bind partial blocks to the upstream digest and byte offset. Only the
    # coordinator appends them to the contiguous prefix, in ascending order.
    folder = output.with_suffix(".parts")
    folder.mkdir(exist_ok=True)
    prefix = output.stat().st_size if output.exists() else 0
    if prefix >= total:
        output.unlink()
        prefix = 0
    blocks = list(range(prefix, total, BLOCK))
    paths = {start: folder / f"{start}.part" for start in blocks}
    expected_names = {p.name for p in paths.values()}
    for stale in folder.glob("*.part"):
        if stale.name not in expected_names:
            stale.unlink(missing_ok=True)
    counts = {}
    for start, path in paths.items():
        length = min(BLOCK, total - start)
        if path.exists() and path.stat().st_size > length:
            path.unlink()
        counts[start] = path.stat().st_size if path.exists() else 0
    pending = [i for i in blocks if counts[i] < min(BLOCK, total - i)]
    name = url.rsplit("/", 1)[-1]
    workers = min(THREADS, len(pending))
    lock = threading.Lock()
    stop = threading.Event()
    active = set()
    started = tick = time.monotonic()
    previous = prefix + sum(counts.values())
    resuming = previous > 0
    if resuming:
        report("检测到未完成的下载，将复用已下载的数据并缩小请求范围")
    rate = 0
    report(
        f"分段下载 · {workers} 线程 · {total} 字节 · 已有 {previous} 字节 · {url}",
        {
            "name": name,
            "threads": workers,
            "received": previous,
            "total": total,
            "rate": 0,
            "phase": "connecting",
        },
    )

    def task(start):
        _check_cancel()
        if stop.is_set():
            return
        end = min(start + BLOCK, total)
        with lock:
            active.add(start)

        def notify(message, progress=None):
            nonlocal tick, previous, rate
            _check_cancel()
            if stop.is_set():
                raise concurrent.futures.CancelledError()
            with lock:
                if progress:
                    counts[start] = progress["received"]
                    if progress["phase"] == "complete":
                        active.discard(start)
                done = prefix + sum(counts.values())
                now = time.monotonic()
                if now - tick >= 1:
                    rate = max(0, int((done - previous) / (now - tick)))
                    tick, previous = now, done
                # One compact line per completed block, plus any retry information.
                if (
                    progress
                    and progress["phase"] in ("reading", "connecting")
                    and progress.get("attempt", 1) == 1
                ):
                    message = ""
                line = f"分段 {start}–{end - 1} · {message}" if message else ""
                report(
                    line,
                    {
                        "name": name,
                        "threads": len(active),
                        "received": done,
                        "total": total,
                        "rate": rate,
                        "phase": "merging" if done == total else "reading",
                    },
                )

        fetch_one(
            url,
            end - start,
            paths[start],
            notify,
            (start, total),
            started,
            resuming,
            stop,
        )

    if pending:
        cancel = _ctx().get("cancel")
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(task, start) for start in pending]
            try:
                remaining = set(futures)
                while remaining:
                    if cancel is not None and cancel.is_set():
                        stop.set()
                        raise CancelledError("任务已被用户取消")
                    done, remaining = concurrent.futures.wait(
                        remaining,
                        timeout=0.5,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for future in done:
                        future.result()
            finally:
                stop.set()
                for future in futures:
                    future.cancel()
    report(
        "所有分段已下载，正在合并",
        {
            "name": name,
            "threads": 0,
            "received": total,
            "total": total,
            "rate": 0,
            "phase": "merging",
        },
    )
    with output.open("ab") as out:
        out.seek(0, io.SEEK_END)
        for start, path in paths.items():
            if out.tell() != start or path.stat().st_size != min(BLOCK, total - start):
                raise ValueError("分段长度异常，已停止合并")
            space(output.parent, path.stat().st_size)
            with path.open("rb") as part:
                shutil.copyfileobj(part, out, MIB)
            out.flush()
            path.unlink()
    report(f"{name} 下载完成，{total} 字节，耗时 {time.monotonic() - started:.1f} 秒")
    return sha256(output)


def fetch(url, limit, output=None, report=quiet):
    if not output:
        return fetch_one(url, limit, output, report)
    name = url.rsplit("/", 1)[-1]
    report(
        f"检查下载源是否支持多线程 · {url}",
        {
            "name": name,
            "attempt": 1,
            "received": 0,
            "total": None,
            "rate": 0,
            "phase": "connecting",
        },
    )
    probe = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
    _check_cancel()
    try:
        with _make_opener().open(probe, timeout=25) as response:
            span = re.fullmatch(
                r"bytes 0-0/(\d+)", response.headers.get("Content-Range", "")
            )
            total = int(span[1]) if response.status == 206 and span else 0
    except (OSError, http.client.HTTPException) as exc:
        reason = network_error(exc, False)
        if isinstance(exc, ssl.SSLCertVerificationError) or isinstance(
            getattr(exc, "reason", None), ssl.SSLCertVerificationError
        ):
            report(f"{urllib.parse.urlsplit(url).hostname} · {name} · {reason}")
            raise reason from exc
        report(f"分段探测失败 · {reason}")
        total = 0
    if total > limit:
        raise ValueError("下载文件超出大小限制")
    if total > BLOCK:
        try:
            return parallel_download(url, output, total, report)
        except RangeUnsupported:
            report("下载源未正确返回请求区间，切换到单线程")
    else:
        report("小文件或下载源未确认支持分段，使用单线程")
    return fetch_one(url, limit, output, report)


def fetch_one(
    url, limit, output, report, block=None, began=None, resuming=False, stop=None
):
    opener = _make_opener()
    cancel = _ctx().get("cancel")
    name = url.rsplit("/", 1)[-1]
    host = urllib.parse.urlsplit(url).hostname
    started = time.monotonic()
    deadline = (began or started) + (1800 if output else 180)
    attempt = 1
    while True:
        _check_cancel()
        offset = output.stat().st_size if output and output.is_file() else 0
        if offset >= limit:
            output.unlink()
            offset = 0
        request = urllib.request.Request(url)
        goal = limit
        if block:
            start, total = block
            # Shorter requests on unstable paths. Keep the on-disk block layout.
            if attempt > 1 or resuming:
                goal = min(limit, offset + RETRY_BLOCK)
            end = start + goal
            request.add_header("Range", f"bytes={start + offset}-{end - 1}")
        elif offset:
            request.add_header("Range", f"bytes={offset}-")
        progress = {
            "name": name,
            "attempt": attempt,
            "received": offset,
            "total": None,
            "rate": 0,
            "phase": "connecting",
        }
        resume = f"，尝试从 {offset} 字节续传" if offset else ""
        report(f"第 {attempt}/3 次请求 {url}{resume}", progress)
        try:
            if time.monotonic() >= deadline:
                raise TransferError("下载总时长超限")
            try:
                response = opener.open(request, timeout=60 if output else 25)
            except (OSError, http.client.HTTPException) as exc:
                if (
                    block
                    and isinstance(exc, urllib.error.HTTPError)
                    and exc.code in (400, 416)
                ):
                    exc.close()
                    raise RangeUnsupported from exc
                if (
                    offset
                    and isinstance(exc, urllib.error.HTTPError)
                    and exc.code == 416
                ):
                    exc.close()
                    output.unlink()
                    raise TransferError("下载源拒绝续传，已丢弃旧片段") from exc
                raise network_error(exc, False) from exc
            with response:
                if block:
                    expected = f"bytes {start + offset}-{end - 1}/{total}"
                    if (
                        response.status != 206
                        or response.headers.get("Content-Range") != expected
                    ):
                        raise RangeUnsupported
                    if response.headers.get(
                        "Content-Length", str(goal - offset)
                    ) != str(goal - offset):
                        raise RangeUnsupported
                data = receive(
                    response, goal, output, progress, deadline, report, block
                )
            if goal < limit:
                # A shorter request completed. The next range has its own retry budget.
                attempt = 1
                resuming = True
                continue
            count = data if output else len(data)
            report(
                f"{name} 下载完成，{count} 字节，耗时 {time.monotonic() - started:.1f} 秒",
                dict(progress, received=count, total=count, phase="complete"),
            )
            if block:
                return
            return sha256(output) if output else data
        except TransferError as exc:
            message = f"{host} · {name} · {exc}"
            received = output.stat().st_size if output and output.is_file() else 0
            if attempt == 3 or time.monotonic() >= deadline:
                report(message, dict(progress, received=received, phase="failed"))
                raise TransferError(f"{message}（已尝试 {attempt} 次）") from exc
            delay = 2 * attempt
            report(
                f"{message}，{delay} 秒后重试",
                dict(progress, received=received, phase="retry"),
            )
            if stop is not None or cancel is not None:
                end_wait = time.monotonic() + delay
                while time.monotonic() < end_wait:
                    _check_cancel()
                    if stop is not None and stop.wait(
                        min(0.25, max(0.01, end_wait - time.monotonic()))
                    ):
                        raise concurrent.futures.CancelledError() from exc
                    if stop is None and cancel.wait(
                        min(0.25, max(0.01, end_wait - time.monotonic()))
                    ):
                        raise CancelledError("任务已被用户取消") from exc
            else:
                time.sleep(delay)
            attempt += 1
        except CancelledError:
            raise
        except ValueError as exc:
            raise ValueError(f"{host} · {name} · {exc}") from exc


def _verify_gpg(root, sums_raw, osname, report):
    if not _ctx().get("verify_gpg"):
        return
    gpg = shutil.which("gpgv") or shutil.which("gpg")
    if not gpg:
        report("已开启 GPG 校验但服务器未安装 gpg/gpgv，已回退为 HTTPS + SHA-256 校验")
        return
    keyring = next(
        (
            p
            for p in (
                Path(f"/etc/w-ui/keyrings/{osname}.gpg"),
                Path(f"/usr/share/keyrings/{osname}.gpg"),
            )
            if p.is_file()
        ),
        None,
    )
    if not keyring:
        report(
            f"未找到官方公钥环 /etc/w-ui/keyrings/{osname}.gpg，已使用 HTTPS + SHA-256 校验"
        )
        return
    asc = fetch(root + "sha256sums.asc", 256 * 1024, report=report)
    with tempfile.TemporaryDirectory(prefix="wui-gpg-") as tmpdir:
        base = Path(tmpdir)
        (base / "sha256sums").write_bytes(sums_raw)
        (base / "sha256sums.asc").write_bytes(asc)
        if Path(gpg).name == "gpgv":
            cmd = [gpg, "--keyring", str(keyring), str(base / "sha256sums.asc"), str(base / "sha256sums")]
        else:
            cmd = [
                gpg,
                "--batch",
                "--no-default-keyring",
                "--keyring",
                str(keyring),
                "--verify",
                str(base / "sha256sums.asc"),
                str(base / "sha256sums"),
            ]
        proc = subprocess.run(cmd, capture_output=True, timeout=20, check=False)
        if proc.returncode != 0:
            raise ValueError("sha256sums.asc GPG 签名校验失败，已阻止解包")
        report("sha256sums.asc GPG 签名校验通过")


def prepare(req, folder, stage, report=quiet):
    folder.mkdir(parents=True, exist_ok=True)
    version = req["version"]
    osname = req["os"]
    target = req["target"]
    branch = "snapshots" if version == "SNAPSHOT" else "releases/" + version
    base_url = _ctx().get("mirror") or f"https://downloads.{osname}.org"
    root = f"{base_url}/{branch}/targets/{target}/"
    meta = folder / "source.json"
    stage("检查官方构建工具与机型")
    # Snapshots are mutable. Never reuse their archive without checking the new digest.
    source = read(meta) if meta.is_file() and "SNAPSHOT" not in version else None
    if not source:
        sums = {}
        stage("下载 SHA-256 校验清单")
        sums_raw = fetch(root + "sha256sums", 8 * MIB, report=report)
        _verify_gpg(root, sums_raw, osname, report)
        for line in sums_raw.decode("utf8").splitlines():
            match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(?:\./)?([^\s/]+)", line)
            if match:
                sums[match[2]] = match[1].lower()
        filenames = [
            f
            for f in sums
            if re.fullmatch(
                osname
                + r"-imagebuilder-[A-Za-z0-9_.+-]+\.Linux-x86_64\.tar\.(?:zst|xz|gz)",
                f,
            )
        ]
        if not filenames:
            raise ValueError("这个版本和平台没有可核验的 x86_64 Linux ImageBuilder")
        rank = lambda fn: 0 if fn.endswith(".zst") else 1 if fn.endswith(".xz") else 2
        filenames.sort(key=lambda fn: (rank(fn), fn))
        filename = filenames[0]
        stage("下载设备索引")
        raw = fetch(root + "profiles.json", 24 * MIB, report=report)
        if (
            "profiles.json" in sums
            and hashlib.sha256(raw).hexdigest() != sums["profiles.json"]
        ):
            raise ValueError("官方设备索引校验失败，请稍后重试")
        doc = json.loads(raw)
        if doc.get("target") != target or (
            "SNAPSHOT" not in version and doc.get("version_number") != version
        ):
            raise ValueError("官方设备索引与所选平台或版本不符")
        source = {
            "name": filename,
            "hash": sums[filename],
            "os": osname,
            "version": version,
            "target": target,
            "arch": doc.get("arch_packages", ""),
            "profiles": {
                name: [
                    img["name"] for img in profile.get("images", []) if "name" in img
                ]
                for name, profile in doc["profiles"].items()
            },
        }
    if req["profile"] not in source["profiles"]:
        raise ValueError("此版本的设备索引不包含所选机型")
    if not FILENAME.fullmatch(source["name"]) or any(
        source[k] != req[k] for k in ("os", "version", "target")
    ):
        raise ValueError("缓存标识不匹配，请清理此平台缓存")
    archive = folder / source["name"]
    if not archive.is_file() or sha256(archive) != source["hash"]:
        if not re.fullmatch("[0-9a-f]{64}", source["hash"]):
            raise ValueError("缓存校验值异常，请清理此平台缓存")
        stage("下载 ImageBuilder")
        tmp = folder / (source["hash"] + ".part")
        parts = tmp.with_suffix(".parts")
        for old in folder.glob("*.parts"):
            if old != parts and re.fullmatch(r"[0-9a-f]{64}\.parts", old.name):
                shutil.rmtree(old)
        for old in folder.glob("*.part"):
            if old != tmp:
                old.unlink()
        try:
            digest = fetch(root + source["name"], 1024 * MIB, tmp, report=report)
            if parts.exists():
                shutil.rmtree(parts)
            stage("校验 ImageBuilder")
            if digest != source["hash"]:
                raise ValueError("ImageBuilder SHA-256 校验失败，已阻止解包")
            tmp.replace(archive)
            report("SHA-256 校验通过 · " + digest)
        except TransferError:
            partial = sum(p.stat().st_size for p in parts.glob("*.part"))
            if tmp.is_file():
                partial += tmp.stat().st_size
            if partial:
                report(
                    f"已保留 {partial} 字节，重试时将尝试续传",
                    {
                        "name": source["name"],
                        "received": partial,
                        "phase": "paused",
                        "rate": 0,
                    },
                )
            raise
        except Exception:
            tmp.unlink(missing_ok=True)
            if parts.exists():
                shutil.rmtree(parts)
            raise
    else:
        stage("复用已校验的 ImageBuilder")
    save(meta, source)
    return archive, source["profiles"][req["profile"]]


class ExecutionDenied(PermissionError):
    """The build tools cannot execute in this staging directory."""


def execute(args, cwd, limit, log, report=quiet):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "LANG": "C",
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    proxy = _ctx().get("proxy", "")
    if proxy and args[0] == "make":
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["no_proxy"] = "localhost,127.0.0.1,::1"
    if args[0] == "make":
        env["TMPDIR"] = str(cwd / "tmp")
    with log.open("wb") as out, log.open("rb") as stream:

        def drain():
            # Avoid loading unbounded tool output into the worker or status payload.
            end = os.fstat(stream.fileno()).st_size
            if end - stream.tell() > 65536:
                stream.seek(end - 65536)
                report("工具输出过长，仅显示最近部分")
            data = stream.read(end - stream.tell())
            if data:
                report(data.decode("utf8", "replace").rstrip())

        _check_cancel()
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        deadline = time.monotonic() + limit
        try:
            while proc.poll() is None:
                drain()
                _check_cancel()
                space(cwd)
                if time.monotonic() > deadline:
                    raise ValueError("构建超时，请检查网络或减少软件包")
                time.sleep(0.6)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            drain()
    if proc.returncode or args[-1] == ".profiles.mk":
        with log.open("rb") as tail:
            tail.seek(max(0, log.stat().st_size - 65536))
            if re.search(rb"target-metadata\.pl[^\n]*Permission denied", tail.read()):
                raise ExecutionDenied("target-metadata.pl 被拒绝执行，无法生成机型清单")
    if proc.returncode:
        raise ValueError(
            f"{args[0]} 执行失败（退出码 {proc.returncode}），请查看任务日志。"
        )


def check_execution(src):
    """Check the same absolute path and credentials that make will use."""
    if os.statvfs(src).f_flag & getattr(os, "ST_NOEXEC", 0):
        raise ExecutionDenied("文件系统带有 noexec 挂载选项")
    probe = src / ".w-ui-exec-check"
    probe.write_bytes(b"#!/bin/sh\nexit 0\n")
    probe.chmod(0o700)
    try:
        result = subprocess.run(
            [str(probe.resolve())],
            cwd=src,
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        if result.returncode:
            raise ExecutionDenied(f"脚本执行检查失败（退出码 {result.returncode}）")
    finally:
        probe.unlink(missing_ok=True)


def prepare_profiles(src, profile, log, report):
    # OpenWrt exports TMPDIR before it runs its own prerequisite checks.
    (src / "tmp").mkdir(exist_ok=True)
    makefile = (src / "Makefile").read_text(encoding="utf8")
    if (
        "target-metadata.pl profile_mk" not in makefile
        or ".profiles.mk:" not in makefile
    ):
        return
    script = src / "scripts" / "target-metadata.pl"
    if script.parent.is_symlink() or script.is_symlink() or not script.is_file():
        raise ValueError("ImageBuilder 缺少有效的 scripts/target-metadata.pl")
    mode = script.stat().st_mode & 0o777
    if not mode & 0o100:
        script.chmod(mode | 0o100)
        report("已为本次解包的 target-metadata.pl 恢复所有者执行权限")
    if not os.access(script, os.X_OK):
        raise ExecutionDenied("系统不允许执行 target-metadata.pl")
    # The normal '-include .profiles.mk' can mask failure and report a missing device.
    # Request this target explicitly using the board/subtarget from the official Makefile.
    execute(["make", "-s", ".profiles.mk"], src, 120, log, report)
    index = src / ".profiles.mk"
    if not index.is_file() or not index.stat().st_size:
        raise ValueError(
            "ImageBuilder 未生成机型清单，请检查任务日志中的脚本和 Perl 错误"
        )
    names = re.search(
        r"^PROFILE_NAMES[ \t]*[:+?]?=([^\n]+)",
        index.read_text(encoding="utf8"),
        re.MULTILINE,
    )
    if names and "\\" not in names[1] and "$" not in names[1]:
        if not {profile, "DEVICE_" + profile}.intersection(names[1].split()):
            raise ValueError(
                f"ImageBuilder 已生成机型清单，但其中没有 {profile}，请核对版本和平台"
            )
        report(f"机型清单校验通过 · {profile}")


PRIVATE_TEMP_DIRS = (Path("/var/tmp"), Path("/tmp"))


@contextmanager
def tool_directory(work, archive, req, log, stage, report):
    # Only the extracted tools change location. Output stays beside the persistent
    # firmware directory so publication remains an atomic rename even across mounts.
    stage("检查构建目录执行权限")
    for parent in (work, *PRIVATE_TEMP_DIRS):
        if not parent.is_dir():
            report(f"跳过不可用的工作目录 · {parent}")
            continue
        with ExitStack() as cleanup:
            try:
                directory = cleanup.enter_context(
                    tempfile.TemporaryDirectory(prefix="tmp-w-ui-", dir=parent)
                )
                src = Path(directory) / "builder"
                src.mkdir()
                check_execution(src)
                if shutil.disk_usage(src).free < RESERVE + (1024 + req["size"]) * MIB:
                    report(f"跳过可用空间不足的工作目录 · {parent}")
                    continue
                report(f"构建目录执行检查通过 · {parent}")
                stage("解包官方构建工具")
                execute(
                    [
                        "tar",
                        "--no-same-owner",
                        "--strip-components=1",
                        "-xf",
                        str(archive),
                    ],
                    src,
                    180,
                    log,
                    report,
                )
                stage("检查 ImageBuilder 机型清单")
                prepare_profiles(src, req["profile"], log, report)
            except OSError as exc:
                report(f"构建目录 {parent} 无法使用 · {exc}")
                continue
            yield src
            return
    raise ValueError(
        "没有可用的构建工具目录，请在任务日志中检查挂载选项、执行权限和可用空间"
    )


def _apply_mirror(src, osname, report):
    mirror = _ctx().get("mirror", "")
    if not mirror:
        return
    official = f"https://downloads.{osname}.org"
    if mirror == official:
        return
    changed = []
    for name in ("repositories.conf", "repositories"):
        repo_file = src / name
        if repo_file.is_file() and not repo_file.is_symlink():
            raw = repo_file.read_text(encoding="utf8")
            updated = raw.replace(official, mirror)
            if updated != raw:
                repo_file.write_text(updated, encoding="utf8")
                changed.append(name)
    if changed:
        report(f"已将 {', '.join(changed)} 指向镜像源 · {mirror}")


def command(req, src, out, report=quiet):
    cmd = ["make", "image", "PROFILE=" + req["profile"], "BIN_DIR=" + str(out)]
    if req["packages"]:
        cmd.append("PACKAGES=" + " ".join(req["packages"]))
    if req["size"]:
        cmd.append("ROOTFS_PARTSIZE=" + str(req["size"]))
    if req["filesystem"]:
        makefile_text = (src / "Makefile").read_text(encoding="utf8")
        if "ROOTFS_FILESYSTEM" in makefile_text:
            cmd.append("ROOTFS_FILESYSTEM=" + req["filesystem"])
        else:
            report(
                f"当前 ImageBuilder 不支持 ROOTFS_FILESYSTEM 参数，将在构建后优先筛选 {req['filesystem']} 镜像"
            )
    lines = []
    if req["host"]:
        lines.extend(
            [
                "uci set system.@system[0].hostname='" + req["host"] + "'",
                "uci commit system",
            ]
        )
    if req["ip"]:
        lines.extend(
            ["uci set network.lan.ipaddr='" + req["ip"] + "'", "uci commit network"]
        )
    custom_script = req.get("custom_script", "")
    extra_files = req.get("extra_files", [])
    if lines or custom_script or extra_files:
        files = src / "wui-files"
        files.mkdir(exist_ok=True)
        if lines:
            scripts = files / "etc/uci-defaults"
            scripts.mkdir(parents=True, exist_ok=True)
            script = scripts / "99-w-ui"
            script.write_text(
                "#!/bin/sh\n" + "\n".join(lines) + "\nexit 0\n", encoding="ascii"
            )
            script.chmod(0o755)
        if custom_script:
            scripts = files / "etc/uci-defaults"
            scripts.mkdir(parents=True, exist_ok=True)
            body = custom_script.strip("\n")
            if not body.startswith("#!"):
                body = "#!/bin/sh\n" + body
            if not re.search(r"(?m)^\s*exit\s+\d+\s*$", body):
                body += "\nexit 0"
            custom_path = scripts / "99-w-ui-custom"
            custom_path.write_text(body + "\n", encoding="utf8")
            custom_path.chmod(0o755)
        for entry in extra_files:
            rel = entry["path"].lstrip("/")
            dst = (files / rel).resolve()
            root_resolved = files.resolve()
            if not dst.is_relative_to(root_resolved):
                raise ValueError("注入文件路径越界")
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(entry["content"], encoding="utf8")
            mode = (
                0o755
                if rel.startswith(("etc/init.d/", "etc/uci-defaults/"))
                else 0o644
            )
            dst.chmod(mode)
        cmd.append("FILES=" + str(files))
    return cmd


def image_purpose(name, img_type=""):
    text = f"{img_type} {name}".lower()
    if "combined-efi" in text:
        return "x86 UEFI 完整盘镜像"
    if "combined" in text:
        return "x86 BIOS 完整盘镜像"
    if "sysupgrade" in text:
        return "升级刷机（保留/覆盖现有系统）"
    if "factory" in text:
        return "首次刷机（原厂固件转刷）"
    if "initramfs" in text:
        return "内存临时启动（排障/过渡）"
    if "rootfs" in text:
        return "仅根文件系统（容器/特殊引导）"
    return ""


def collect(req, out, official):
    images = []
    profiles = out / "profiles.json"
    if profiles.is_file():
        doc = read(profiles)
        if doc.get("target") != req["target"] or req["profile"] not in doc.get(
            "profiles", {}
        ):
            raise ValueError("构建输出中的设备或平台不匹配")
        images = doc["profiles"][req["profile"]].get("images", [])
    if not images:
        images = [{"name": n} for n in official]
    result = []
    for item in images:
        name = item.get("name", "")
        if not FILENAME.fullmatch(name):
            continue
        path = out / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            continue
        digest = sha256(path)
        if item.get("sha256") and digest != item["sha256"]:
            raise ValueError("本地镜像校验失败：" + name)
        img_type = item.get("type", "固件")
        result.append(
            {
                "name": name,
                "sha256": digest,
                "size": path.stat().st_size,
                "type": img_type,
                "filesystem": item.get("filesystem", ""),
                "purpose": image_purpose(name, img_type),
            }
        )
    if not result:
        raise ValueError("没有生成匹配的镜像，可能超出设备闪存限制。请减少插件后重试。")
    wanted_fs = req.get("filesystem", "")
    if wanted_fs:
        matched = [
            img
            for img in result
            if img["filesystem"] == wanted_fs or f"-{wanted_fs}-" in img["name"]
        ]
        if matched:
            result = matched
    return result


def _detect_arch(src, meta_path):
    if meta_path and meta_path.is_file():
        try:
            arch = read(meta_path).get("arch", "")
            if arch:
                return arch
        except (OSError, ValueError):
            pass
    for name in ("repositories.conf", "repositories"):
        repo_file = src / name
        if repo_file.is_file():
            m = re.search(r"/packages/([A-Za-z0-9_.-]+)/base\b", repo_file.read_text(encoding="utf8"))
            if m:
                return m[1]
    return ""


def _allow_unsigned_packages(src, is_apk, report):
    if is_apk:
        makefile = src / "Makefile"
        if makefile.is_file():
            text = makefile.read_text(encoding="utf8")
            updated = text.replace(
                "$(if $(CONFIG_SIGNATURE_CHECK),,--allow-untrusted)",
                "--allow-untrusted",
            )
            if updated == text and "--allow-untrusted" not in text:
                updated, _ = re.subn(
                    r"(?m)^(APK\s*[:?]?=\s*[^\n]+)$",
                    r"\1 --allow-untrusted",
                    text,
                    count=1,
                )
            if updated != text:
                makefile.write_text(updated, encoding="utf8")
                report("已为本次构建临时启用 apk --allow-untrusted（用于第三方源/本地包）")
    else:
        repo_conf = src / "repositories.conf"
        if repo_conf.is_file():
            text = repo_conf.read_text(encoding="utf8")
            updated = re.sub(
                r"(?m)^\s*option\s+check_signature\s*$",
                "# option check_signature",
                text,
            )
            if updated != text:
                repo_conf.write_text(updated, encoding="utf8")
                report("已为本次构建临时关闭 opkg 签名检查（用于第三方源/本地包）")


def _apply_custom_feeds_and_local_pkgs(src, req, arch, cfg, local_pkgs_dir, report):
    is_apk = (src / "repositories").is_file() and not (src / "repositories.conf").is_file()
    feeds = [
        f
        for f in (cfg.get("custom_feeds") or [])
        if f.get("enabled", True) and f.get("os", "") in ("", req["os"])
    ]
    allow_unsigned = bool(cfg.get("allow_unsigned_feeds", True))
    used_untrusted = False
    if feeds:
        if not arch:
            report("未能识别当前目标平台架构，跳过含 {arch} 的第三方软件源")
        keys_dir = src / "keys"
        repo_file = src / ("repositories" if is_apk else "repositories.conf")
        lines_to_add = []
        for feed in feeds:
            if "{arch}" in feed["url"] and not arch:
                continue
            resolved = expand_feed_url(feed["url"], req["version"], arch)
            if feed.get("key_url"):
                try:
                    key_bytes = fetch(feed["key_url"], 32 * 1024, report=report)
                    is_pem = b"BEGIN PUBLIC KEY" in key_bytes
                    is_usign = b"untrusted comment:" in key_bytes
                    if is_apk and is_pem:
                        keys_dir.mkdir(exist_ok=True)
                        (keys_dir / f"wui-{feed['name']}.pem").write_bytes(key_bytes)
                        report(f"已导入第三方源 APK 公钥 · {feed['name']}")
                    elif not is_apk and is_usign:
                        keys_dir.mkdir(exist_ok=True)
                        (keys_dir / f"wui-{feed['name']}.pub").write_bytes(key_bytes)
                        report(f"已导入第三方源 opkg 公钥 · {feed['name']}")
                    else:
                        used_untrusted = True
                except Exception as exc:  # noqa: BLE001
                    report(f"导入公钥 {feed['name']} 失败 · {exc}")
                    used_untrusted = True
            else:
                used_untrusted = True
            if is_apk:
                entry = (
                    resolved
                    if resolved.endswith("/packages.adb")
                    else resolved + "/packages.adb"
                )
            else:
                entry = f"src/gz {feed['name']} {resolved}"
            lines_to_add.append(entry)
            report(f"已注入第三方软件源 · {feed['name']} → {entry}")
        if lines_to_add and repo_file.is_file():
            existing = repo_file.read_text(encoding="utf8").rstrip("\n")
            repo_file.write_text(
                existing + "\n" + "\n".join(lines_to_add) + "\n", encoding="utf8"
            )
    if local_pkgs_dir and Path(local_pkgs_dir).is_dir():
        wanted_ext = ".apk" if is_apk else ".ipk"
        pkg_dst = src / "packages"
        pkg_dst.mkdir(exist_ok=True)
        copied = []
        for item in sorted(Path(local_pkgs_dir).iterdir()):
            if (
                item.is_file()
                and not item.is_symlink()
                and item.name.endswith(wanted_ext)
                and PKG_FILE.fullmatch(item.name)
            ):
                shutil.copyfile(item, pkg_dst / item.name)
                copied.append(item.name)
        if copied:
            used_untrusted = True
            report(f"已加载 {len(copied)} 个本地插件包到 packages/ · {', '.join(copied[:8])}")
    if used_untrusted and allow_unsigned:
        _allow_unsigned_packages(src, is_apk, report)
        return True
    return False


def build(
    req,
    folder,
    work,
    destination,
    stage,
    preload=False,
    report=quiet,
    settings=None,
    cancel=None,
    local_packages=None,
):
    req = validate(req)
    reason = environment()
    if reason:
        raise ValueError(reason)
    cfg = settings or {}
    mirror = cfg.get("mirror_" + req["os"], "")
    with runtime_context(
        proxy=cfg.get("proxy", ""),
        mirror=mirror,
        verify_gpg=cfg.get("verify_gpg", False),
        cancel=cancel,
    ):
        space(work, 128 * MIB if preload else 256 * MIB)
        archive, official = prepare(req, folder, stage, report)
        if preload:
            return []
        with ExitStack() as cleanup:
            tmp = Path(cleanup.enter_context(tempfile.TemporaryDirectory(dir=work)))
            out = tmp / "output"
            log = tmp / "build.log"
            src = cleanup.enter_context(
                tool_directory(work, archive, req, log, stage, report)
            )
            out.mkdir()
            _apply_mirror(src, req["os"], report)
            arch = _detect_arch(src, folder / "source.json")
            unsigned_used = _apply_custom_feeds_and_local_pkgs(
                src, req, arch, cfg, local_packages, report
            )
            # Keep dl outside the workspace. Never run 'make clean' against a shared dl.
            cache = folder / "dl"
            cache.mkdir(exist_ok=True)
            dl = src / "dl"
            if dl.is_symlink():
                dl.unlink()
            elif dl.exists():
                shutil.copytree(dl, cache, dirs_exist_ok=True)
                shutil.rmtree(dl)
            dl.symlink_to(cache, target_is_directory=True)
            stage("安装软件包并生成镜像")
            make_cmd = command(req, src, out, report)
            if unsigned_used:
                make_cmd.append("CONFIG_SIGNATURE_CHECK=")
            execute(make_cmd, src, 2400, log, report)
            stage("核对设备并计算 SHA-256")
            images = collect(req, out, official)
            finished = tmp / "finished"
            finished.mkdir()
            for image in images:
                (out / image["name"]).replace(finished / image["name"])
            save(finished / "images.json", images)
            finished.rename(destination)
            return images
