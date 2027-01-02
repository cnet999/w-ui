"""Build a single job with verified upstream ImageBuilder files. No shell input from the web."""

import concurrent.futures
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
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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


def validate(data):
    if not isinstance(data, dict) or set(data) - set(ALLOWED) - {"size", "packages"}:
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
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", p)
            for p in pkgs
        )
    ):
        raise ValueError("软件包名称无效或数量超过 512 个")
    return dict(req, size=size, packages=sorted(set(pkgs)))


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
    missing = [
        x
        for x in (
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
        if not shutil.which(x)
    ]
    if missing:
        return "缺少 " + ", ".join(missing) + "，请在服务器运行 sudo w-ui deps"
    return ""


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
        if stop.is_set():
            return
        end = min(start + BLOCK, total)
        with lock:
            active.add(start)

        def notify(message, progress=None):
            nonlocal tick, previous, rate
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
            url, end - start, paths[start], notify, (start, total), started, resuming
        )

    if pending:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(task, start) for start in pending]
            try:
                for future in concurrent.futures.as_completed(futures):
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
    try:
        with urllib.request.build_opener(HTTPSOnly).open(probe, timeout=25) as response:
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


def fetch_one(url, limit, output, report, block=None, began=None, resuming=False):
    opener = urllib.request.build_opener(HTTPSOnly)
    name = url.rsplit("/", 1)[-1]
    host = urllib.parse.urlsplit(url).hostname
    started = time.monotonic()
    deadline = (began or started) + (1800 if output else 180)
    attempt = 1
    while True:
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
            time.sleep(delay)
            attempt += 1
        except ValueError as exc:
            raise ValueError(f"{host} · {name} · {exc}") from exc


def prepare(req, folder, stage, report=quiet):
    folder.mkdir(parents=True, exist_ok=True)
    version = req["version"]
    osname = req["os"]
    target = req["target"]
    branch = "snapshots" if version == "SNAPSHOT" else "releases/" + version
    root = f"https://downloads.{osname}.org/{branch}/targets/{target}/"
    meta = folder / "source.json"
    stage("检查官方构建工具与机型")
    # Snapshots are mutable. Never reuse their archive without checking the new digest.
    source = read(meta) if meta.is_file() and "SNAPSHOT" not in version else None
    if not source:
        sums = {}
        stage("下载 SHA-256 校验清单")
        for line in (
            fetch(root + "sha256sums", 8 * MIB, report=report)
            .decode("utf8")
            .splitlines()
        ):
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
        if len(filenames) != 1:
            raise ValueError("这个版本和平台没有可核验的 x86_64 Linux ImageBuilder")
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


def execute(args, cwd, limit, log, report=quiet):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "LANG": "C",
        "LC_ALL": "C",
        "TZ": "UTC",
    }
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
    if proc.returncode:
        raise ValueError(
            f"{args[0]} 执行失败（退出码 {proc.returncode}），请查看任务日志。"
        )


def command(req, src, out):
    cmd = ["make", "image", "PROFILE=" + req["profile"], "BIN_DIR=" + str(out)]
    if req["packages"]:
        cmd.append("PACKAGES=" + " ".join(req["packages"]))
    if req["size"]:
        cmd.append("ROOTFS_PARTSIZE=" + str(req["size"]))
    if req["filesystem"]:
        if "ROOTFS_FILESYSTEM" not in (src / "Makefile").read_text(encoding="utf8"):
            raise ValueError("该版本不支持指定文件系统，请选择设备默认")
        cmd.append("ROOTFS_FILESYSTEM=" + req["filesystem"])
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
    if lines:
        files = src / "wui-files"
        scripts = files / "etc/uci-defaults"
        scripts.mkdir(parents=True)
        script = scripts / "99-w-ui"
        script.write_text(
            "#!/bin/sh\n" + "\n".join(lines) + "\nexit 0\n", encoding="ascii"
        )
        script.chmod(0o755)
        cmd.append("FILES=" + str(files))
    return cmd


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
        result.append(
            {
                "name": name,
                "sha256": digest,
                "size": path.stat().st_size,
                "type": item.get("type", "固件"),
                "filesystem": item.get("filesystem", ""),
            }
        )
    if not result:
        raise ValueError("没有生成匹配的镜像，可能超出设备闪存限制。请减少插件后重试。")
    return result


def build(req, folder, work, destination, stage, preload=False, report=quiet):
    req = validate(req)
    reason = environment()
    if reason:
        raise ValueError(reason)
    space(work, 128 * MIB if preload else (1024 + req["size"]) * MIB)
    archive, official = prepare(req, folder, stage, report)
    if preload:
        return []
    with tempfile.TemporaryDirectory(dir=work) as staging:
        tmp = Path(staging)
        src = tmp / "builder"
        out = tmp / "output"
        log = tmp / "build.log"
        src.mkdir()
        out.mkdir()
        stage("解包官方构建工具")
        execute(
            ["tar", "--no-same-owner", "--strip-components=1", "-xf", str(archive)],
            src,
            180,
            log,
            report,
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
        execute(command(req, src, out), src, 2400, log, report)
        stage("核对设备并计算 SHA-256")
        images = collect(req, out, official)
        finished = tmp / "finished"
        finished.mkdir()
        for image in images:
            (out / image["name"]).replace(finished / image["name"])
        save(finished / "images.json", images)
        finished.rename(destination)
        return images
