"""Serialized, persistent ImageBuilder queue. Only the panel can contact the Unix socket."""

import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import socket
import socketserver
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import imagebuilder as ib

SOCKET = "/run/w-ui-builder/control"
WEB_RUNTIME = Path("/run/w-ui-web")
IPC_GROUP = "w-ui-ipc"
JOB = re.compile(r"[0-9a-f]{32}")
LOG_LIMIT = 64 * 1024
IPC_SEMAPHORE = threading.BoundedSemaphore(32)
MAX_PKG_SIZE = 64 * ib.MIB
MAX_PKG_FILES = 64
FEED_CACHE_TTL = 600
DEFAULT_SETTINGS = {
    "mirror_openwrt": "",
    "mirror_immortalwrt": "",
    "proxy": "",
    "catalog_proxy": False,
    "verify_gpg": False,
    "webhook_url": "",
    "keep_jobs": 0,
    "keep_days": 0,
    "custom_feeds": [],
    "allow_unsigned_feeds": True,
}


def validate_webhook_url(url):
    url = ib.validate_url(url, allow_http=True)
    if not url:
        return ""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        raise ValueError("Webhook 地址不能指向本机回环地址")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            raise ValueError("Webhook 地址不能指向回环或链路本地地址")
    except ValueError as exc:
        if "Webhook" in str(exc):
            raise
    return url


def validate_settings(data):
    if not isinstance(data, dict):
        raise TypeError("设置格式无效")
    unknown = set(data) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError("包含未知设置项：" + ", ".join(sorted(unknown)))
    out = dict(DEFAULT_SETTINGS)
    if "mirror_openwrt" in data:
        out["mirror_openwrt"] = ib.validate_url(data["mirror_openwrt"])
    if "mirror_immortalwrt" in data:
        out["mirror_immortalwrt"] = ib.validate_url(data["mirror_immortalwrt"])
    if "proxy" in data:
        out["proxy"] = ib.validate_url(
            data["proxy"], allow_http=True, allow_socks=True
        )
    if "catalog_proxy" in data:
        out["catalog_proxy"] = bool(data["catalog_proxy"])
    if "verify_gpg" in data:
        out["verify_gpg"] = bool(data["verify_gpg"])
    if "webhook_url" in data:
        out["webhook_url"] = validate_webhook_url(data["webhook_url"])
    for key, upper in (("keep_jobs", 100), ("keep_days", 3650)):
        if key in data:
            val = data[key]
            if type(val) is not int or not 0 <= val <= upper:
                raise ValueError(f"{key} 须为 0 至 {upper} 的整数")
            out[key] = val
    if "allow_unsigned_feeds" in data:
        out["allow_unsigned_feeds"] = bool(data["allow_unsigned_feeds"])
    if "custom_feeds" in data:
        raw_feeds = data["custom_feeds"]
        if not isinstance(raw_feeds, list) or len(raw_feeds) > 16:
            raise ValueError("自定义软件源最多支持 16 个")
        cleaned = []
        seen = set()
        for entry in raw_feeds:
            if not isinstance(entry, dict):
                raise TypeError("软件源配置格式无效")
            name = str(entry.get("name", "")).strip()
            if not ib.FEED_NAME.fullmatch(name) or name in seen:
                raise ValueError(f"软件源名称无效或重复：{name}")
            url = ib.validate_feed_template(entry.get("url", ""))
            os_filter = str(entry.get("os", "")).strip()
            if os_filter not in ("", "openwrt", "immortalwrt"):
                raise ValueError("软件源适用系统无效")
            key_url = ""
            if entry.get("key_url"):
                key_url = ib.validate_feed_template(entry["key_url"])
            seen.add(name)
            cleaned.append(
                {
                    "name": name,
                    "url": url,
                    "os": os_filter,
                    "key_url": key_url,
                    "enabled": bool(entry.get("enabled", True)),
                }
            )
        out["custom_feeds"] = cleaned
    return out


def format_webhook(url, title, message, status):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    text = f"{title}\n{message}"
    if "oapi.dingtalk.com" in host:
        return {"msgtype": "text", "text": {"content": text}}
    if "open.feishu.cn" in host or "open.larksuite.com" in host:
        return {"msg_type": "text", "content": {"text": text}}
    if "qyapi.weixin.qq.com" in host:
        return {"msgtype": "text", "text": {"content": text}}
    if "sctapi.ftqq.com" in host:
        return {"title": title, "desp": message}
    if "api.day.app" in host:
        return {"title": title, "body": message}
    return {
        "event": "w-ui",
        "status": status,
        "title": title,
        "message": message,
        "timestamp": now(),
    }


def send_webhook(url, title, message, status, proxy=""):
    if not url:
        return
    payload = json.dumps(
        format_webhook(url, title, message, status), ensure_ascii=False
    ).encode("utf8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "w-ui"},
        method="POST",
    )
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(req, timeout=10) as resp:
        resp.read(4096)


def clean_line(message):
    message = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", message)
    message = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", message)
    message = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1***@", message)
    message = re.sub(r"(?i)(https?://[^\s?]+)\?\S+", r"\1?***", message)
    return re.sub(
        r"(?i)\b(password|token|authorization|cookie)\s*[:=]\s*[^\n]+",
        r"\1=***",
        message,
    )


def total_size(folder):
    size = 0
    for path in folder.rglob("*"):
        try:
            if not path.is_symlink() and path.is_file():
                size += path.stat().st_size
        except FileNotFoundError:
            pass
    return size


def now():
    return int(time.time() * 1000)


class Builder:
    def __init__(self, root):
        self.lock = threading.RLock()
        self.todo = queue.Queue()
        self.root = root
        self.jobs = {}
        self.cancels = {}
        self.records = root / "jobs"
        self.files = root / "firmware"
        self.cache = root / "cache"
        self.work = root / "work"
        self.packages_dir = root / "packages"
        self.feed_cache = {}
        self.settings_path = root / "settings.json"
        self.settings = dict(DEFAULT_SETTINGS)
        for folder in (self.records, self.files, self.cache, self.work, self.packages_dir):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.settings_path.is_file():
            try:
                self.settings = validate_settings(ib.read(self.settings_path))
            except (OSError, ValueError):
                self.settings = dict(DEFAULT_SETTINGS)
        for child in self.work.iterdir():
            if (
                child.is_dir()
                and not child.is_symlink()
                and child.name.startswith("tmp")
            ):
                shutil.rmtree(child)
        for path in self.records.glob("*.json"):
            if not JOB.fullmatch(path.stem):
                continue
            item = ib.read(path)
            self.jobs[path.stem] = item
            if item["state"] == "running":
                complete = self.files / path.stem / "images.json"
                if complete.exists():
                    self.update(
                        item,
                        state="done",
                        stage="已完成",
                        images=ib.read(complete),
                        finished=now(),
                    )
                else:
                    self.log(item, "构建服务重启，任务已中断。请重试。")
                    self.update(
                        item,
                        state="failed",
                        error="构建服务重启，任务已中断。请重试。",
                        finished=now(),
                    )
        for item in sorted(self.jobs.values(), key=lambda j: j["time"]):
            if item["state"] == "queued":
                self.todo.put(item)

    def update(self, item, **fields):
        with self.lock:
            updated = {**item, **fields}
            ib.save(self.records / (item["id"] + ".json"), updated)
            item.update(fields)

    def log(self, item, message):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        line = f"[{stamp}] {clean_line(message)}\n".encode()
        path = self.records / (item["id"] + ".log")
        with self.lock:
            with path.open("ab") as stream:
                stream.write(line)
                size = stream.tell()
            if size > LOG_LIMIT * 2:
                path.write_bytes(path.read_bytes()[-LOG_LIMIT:])

    def logs(self, ident):
        with self.lock:
            item = self.lookup(ident)
            path = self.records / (ident + ".log")
            if path.is_file():
                data = path.read_bytes()[-LOG_LIMIT:].decode("utf8", "replace")
            else:
                data = "旧版任务未记录详细日志。重试后可查看新任务日志。\n" + item.get(
                    "error", item["stage"]
                )
            return {"text": data, "state": item["state"], "stage": item["stage"]}

    def submit(self, action, data):
        req = ib.validate(data)
        reason = ib.environment()
        if reason:
            raise ValueError(reason)
        key = ib.cache_key(req)
        with self.lock:
            active = self.active()
            for job in active:
                if job["kind"] == action and job["request"] == req:
                    return {"id": job["id"]}
            if len(active) >= 10:
                raise ValueError("本地队列已有 10 个任务，请稍后提交")
            ib.space(self.root, 128 * ib.MIB)
            item = {
                "id": secrets.token_hex(16),
                "key": key,
                "kind": action,
                "time": now(),
                "request": req,
            }
            self.update(item, state="queued", stage="等待本地构建服务", images=[])
            self.log(
                item,
                f"已排队 · {req['os']} {req['version']} · {req['target']} · {req['profile']}",
            )
            self.jobs[item["id"]] = item
            self.todo.put(item)
            return {"id": item["id"]}

    def active(self):
        return [j for j in self.jobs.values() if j["state"] in ("queued", "running")]

    def get_settings(self):
        with self.lock:
            return dict(self.settings)

    def save_settings(self, data):
        with self.lock:
            merged = {**self.settings, **(data if isinstance(data, dict) else {})}
            validated = validate_settings(merged)
            ib.save(self.settings_path, validated)
            self.settings = validated
            self.feed_cache.clear()
            return dict(self.settings)

    def list_packages(self):
        with self.lock:
            items = []
            for p in sorted(self.packages_dir.iterdir()):
                if (
                    p.is_file()
                    and not p.is_symlink()
                    and ib.PKG_FILE.fullmatch(p.name)
                ):
                    try:
                        items.append(ib.parse_package_metadata(p))
                    except OSError:
                        pass
            return {"packages": items}

    def save_package_stream(self, name, size, stream):
        if not isinstance(name, str) or not ib.PKG_FILE.fullmatch(name):
            raise ValueError("仅支持有效的 .ipk 或 .apk 文件名")
        if type(size) is not int or not 1 <= size <= MAX_PKG_SIZE:
            raise ValueError("单个插件包大小须在 1 字节至 64 MiB 之间")
        with self.lock:
            existing = [
                p
                for p in self.packages_dir.iterdir()
                if p.is_file() and ib.PKG_FILE.fullmatch(p.name)
            ]
            if len(existing) >= MAX_PKG_FILES and not (self.packages_dir / name).exists():
                raise ValueError(f"本地插件包数量已达上限（{MAX_PKG_FILES} 个）")
        ib.space(self.packages_dir, size)
        tmp = self.packages_dir / (".upload-" + secrets.token_hex(8) + ".tmp")
        remaining = size
        try:
            with tmp.open("wb") as out:
                while remaining > 0:
                    chunk = stream.read(min(256 * 1024, remaining))
                    if not chunk:
                        raise ValueError("上传数据不完整")
                    out.write(chunk)
                    remaining -= len(chunk)
            with self.lock:
                dst = self.packages_dir / name
                tmp.replace(dst)
                return ib.parse_package_metadata(dst)
        finally:
            tmp.unlink(missing_ok=True)

    def fetch_package_url(self, data):
        url = ib.validate_feed_template(data.get("url", "") if isinstance(data, dict) else "")
        parsed_name = urllib.parse.unquote(
            urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
        )
        name = str(data.get("name", "") if isinstance(data, dict) else "").strip() or parsed_name
        if not ib.PKG_FILE.fullmatch(name):
            raise ValueError("链接末尾必须为有效的 .ipk 或 .apk 文件名")
        with self.lock:
            existing = [
                p
                for p in self.packages_dir.iterdir()
                if p.is_file() and ib.PKG_FILE.fullmatch(p.name)
            ]
            if len(existing) >= MAX_PKG_FILES and not (self.packages_dir / name).exists():
                raise ValueError(f"本地插件包数量已达上限（{MAX_PKG_FILES} 个）")
        cfg = self.get_settings()
        tmp = self.packages_dir / (".fetch-" + secrets.token_hex(8) + ".tmp")
        try:
            with ib.runtime_context(proxy=cfg.get("proxy", "")):
                ib.fetch(url, MAX_PKG_SIZE, tmp)
            with self.lock:
                dst = self.packages_dir / name
                tmp.replace(dst)
                return ib.parse_package_metadata(dst)
        finally:
            tmp.unlink(missing_ok=True)

    def delete_package(self, name):
        if not isinstance(name, str) or not ib.PKG_FILE.fullmatch(name):
            raise ValueError("插件包名称无效")
        with self.lock:
            target = self.packages_dir / name
            if not target.is_file() or target.is_symlink():
                raise ValueError("插件包不存在")
            target.unlink()
            return {"ok": True}

    def feed_packages(self, data):
        osname = str(data.get("os", "")).strip()
        version = str(data.get("version", "")).strip()
        arch = str(data.get("arch", "")).strip()
        refresh = bool(data.get("refresh", False))
        if osname not in ("openwrt", "immortalwrt") or not version or not arch:
            raise ValueError("缺少系统、版本或架构参数")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", arch):
            raise ValueError("架构名称无效")
        cfg = self.get_settings()
        proxy = cfg.get("proxy", "")
        feeds = [
            f
            for f in (cfg.get("custom_feeds") or [])
            if f.get("enabled", True) and f.get("os", "") in ("", osname)
        ]
        feed_reports = []
        merged = {}
        ts_now = time.monotonic()
        for feed in feeds:
            cache_k = (feed["name"], feed["url"], version, arch, proxy)
            cached = None if refresh else self.feed_cache.get(cache_k)
            if cached and ts_now - cached[0] < FEED_CACHE_TTL:
                res = cached[1]
            else:
                res = ib.fetch_feed_index(feed, version, arch, proxy=proxy)
                self.feed_cache[cache_k] = (ts_now, res)
            feed_reports.append(
                {
                    "name": feed["name"],
                    "url": res["url"],
                    "format": res["format"],
                    "count": len(res["packages"]),
                    "error": res["error"],
                }
            )
            for pkg, ver in res["packages"].items():
                merged.setdefault(
                    pkg,
                    {
                        "source": "第三方源 · " + feed["name"],
                        "version": ver,
                        "kind": "feed",
                    },
                )
        local_list = self.list_packages()["packages"]
        for item in local_list:
            if item["pkg"]:
                merged[item["pkg"]] = {
                    "source": f"本地上传 ({item['format']}) · {item['name']}",
                    "version": item["version"],
                    "kind": "local",
                    "format": item["format"],
                    "file": item["name"],
                }
        return {
            "feeds": feed_reports,
            "packages": merged,
            "local_files": local_list,
        }

    def cancel(self, ident):
        with self.lock:
            item = self.lookup(ident)
            if item["state"] == "queued":
                self.log(item, "任务已被用户取消")
                self.update(
                    item,
                    state="cancelled",
                    stage="已取消",
                    error="",
                    finished=now(),
                    progress=None,
                )
                return {"id": ident, "state": "cancelled"}
            if item["state"] == "running":
                ev = self.cancels.get(ident)
                if ev is not None:
                    ev.set()
                self.log(item, "收到取消请求，正在中止任务…")
                return {"id": ident, "state": "cancelling"}
            raise ValueError("仅可取消排队中或运行中的任务")

    def cleanup(self):
        with self.lock:
            keep_jobs = self.settings.get("keep_jobs", 0)
            keep_days = self.settings.get("keep_days", 0)
            if not keep_jobs and not keep_days:
                return {"removed": 0, "freed": 0}
            cutoff = now() - keep_days * 86400 * 1000 if keep_days else 0
            completed = sorted(
                (
                    j
                    for j in self.jobs.values()
                    if j["state"] == "done" and j.get("images")
                ),
                key=lambda j: -(j.get("finished") or j["time"]),
            )
            to_delete = set()
            if keep_jobs and len(completed) > keep_jobs:
                for item in completed[keep_jobs:]:
                    to_delete.add(item["id"])
            if cutoff:
                for item in completed:
                    if (item.get("finished") or item["time"]) < cutoff:
                        to_delete.add(item["id"])
            removed = 0
            freed = 0
            for ident in list(to_delete):
                folder = self.files / ident
                if folder.exists():
                    freed += total_size(folder)
                self.remove(ident)
                removed += 1
            return {"removed": removed, "freed": freed}

    def notify_webhook(self, item, status, summary):
        cfg = self.get_settings()
        url = cfg.get("webhook_url", "")
        if not url:
            return
        req = item["request"]
        title = f"[w-ui] {req['os']} {req['version']} {req['profile']} {'构建完成' if status == 'done' else '构建失败'}"
        proxy = cfg.get("proxy", "")

        def _send():
            try:
                send_webhook(url, title, summary, status, proxy=proxy)
            except Exception as exc:  # noqa: BLE001
                try:
                    self.log(item, f"Webhook 推送失败 · {clean_line(str(exc))}")
                except OSError:
                    pass

        threading.Thread(target=_send, daemon=True).start()

    def test_webhook(self, data):
        cfg = self.get_settings()
        url = (
            validate_webhook_url(data["webhook_url"])
            if isinstance(data, dict) and "webhook_url" in data
            else cfg.get("webhook_url", "")
        )
        if not url:
            raise ValueError("请先填写 Webhook 地址")
        proxy = (
            ib.validate_url(data["proxy"], allow_http=True, allow_socks=True)
            if isinstance(data, dict) and "proxy" in data
            else cfg.get("proxy", "")
        )
        try:
            send_webhook(
                url,
                "[w-ui] 通知测试",
                "这是一条来自 w-ui 固件工作台的测试推送，配置生效。",
                "test",
                proxy=proxy,
            )
        except Exception as exc:
            raise ValueError("测试推送失败：" + clean_line(str(exc))) from exc
        return {"ok": True}

    def process(self, item):
        with self.lock:
            if item["state"] != "queued":
                return
            cancel_event = threading.Event()
            self.cancels[item["id"]] = cancel_event
        self.update(item, state="running", stage="准备中")

        def stage(msg):
            self.log(item, msg)
            self.update(item, stage=msg, progress=None)

        def report(message="", progress=None):
            if progress is not None:
                # Live counters need no fsync per chunk. The final update persists failures.
                with self.lock:
                    previous = item.get("progress") or {}
                    if previous.get("name") == progress["name"] and not progress.get(
                        "total"
                    ):
                        progress = dict(progress, total=previous.get("total"))
                    item["progress"] = dict(progress, updated=now())
            if message:
                self.log(item, message)

        try:
            cfg = self.get_settings()
            build_kwargs = {}
            if any(
                cfg.get(k)
                for k in (
                    "mirror_openwrt",
                    "mirror_immortalwrt",
                    "proxy",
                    "verify_gpg",
                    "custom_feeds",
                )
            ):
                build_kwargs["settings"] = cfg
            if cancel_event is not None:
                build_kwargs["cancel"] = cancel_event
            if any(self.packages_dir.iterdir()):
                build_kwargs["local_packages"] = self.packages_dir
            images = ib.build(
                item["request"],
                self.cache / item["key"],
                self.work,
                self.files / item["id"],
                stage,
                item["kind"] == "preload",
                report,
                **build_kwargs,
            )
        except ib.CancelledError:
            self.log(item, "任务已取消")
            self.update(
                item,
                state="cancelled",
                stage="已取消",
                error="",
                finished=now(),
                progress=None,
            )
        except Exception as exc:  # noqa: BLE001 - isolate a failed task from subsequent jobs
            error = clean_line(str(exc))[:3000] or "构建失败"
            self.log(item, "失败 · " + error)
            self.update(
                item,
                state="failed",
                error=error,
                finished=now(),
            )
            self.notify_webhook(item, "failed", f"平台：{item['request']['target']}\n错误：{error[:400]}")
        else:
            self.log(
                item,
                "任务完成"
                + (f"，生成 {len(images)} 个镜像" if images else "，工具已缓存"),
            )
            self.update(
                item,
                state="done",
                stage="已完成",
                images=images,
                finished=now(),
                progress=None,
            )
            if images:
                lines = [
                    f"平台：{item['request']['target']}",
                    f"生成镜像：{len(images)} 个",
                    *[f"- {img['name']} ({img['sha256'][:12]}…)" for img in images[:5]],
                ]
                self.notify_webhook(item, "done", "\n".join(lines))
                try:
                    cleaned = self.cleanup()
                    if cleaned["removed"]:
                        self.log(
                            item,
                            f"自动清理策略已移除 {cleaned['removed']} 条旧固件记录",
                        )
                except OSError as exc:
                    self.log(item, f"自动清理旧固件失败 · {clean_line(str(exc))}")
        finally:
            with self.lock:
                self.cancels.pop(item["id"], None)

    def loop(self):
        while True:
            item = self.todo.get()
            try:
                self.process(item)
            except Exception as exc:  # noqa: BLE001 - fail closed if the queue cannot progress
                # If the record cannot be saved, restart to reconcile the atomic output directory.
                print(
                    "写入任务状态失败", type(exc).__name__, file=sys.stderr, flush=True
                )
                os._exit(1)
            finally:
                self.todo.task_done()

    def status(self, include_cache=True):
        with self.lock:
            jobs = sorted(
                (dict(j) for j in self.jobs.values()), key=lambda j: -j["time"]
            )
            active = {j["key"] for j in self.active()}
        disk = shutil.disk_usage(self.root)
        result = {
            "jobs": jobs,
            "now": now(),
            "free": disk.free,
            "total": disk.total,
            "reason": ib.environment(),
        }
        if include_cache:
            caches = []
            for folder in sorted(self.cache.iterdir()):
                if not folder.is_dir() or folder.is_symlink():
                    continue
                try:
                    meta = folder / "source.json"
                    data = ib.read(meta) if meta.exists() else {}
                    caches.append(
                        {
                            "key": folder.name,
                            "size": total_size(folder),
                            "busy": folder.name in active,
                            "ready": bool(data) and (folder / data["name"]).is_file(),
                        }
                    )
                except FileNotFoundError:
                    pass
            result["caches"] = caches
        return result

    def clear(self, key):
        if not isinstance(key, str) or not re.fullmatch(
            r"(?:openwrt|immortalwrt)-[\w.-]+", key, re.ASCII
        ):
            raise ValueError("缓存标识不正确")
        with self.lock:
            if any(j["key"] == key for j in self.active()):
                raise ValueError("该缓存有正在使用或排队的任务")
            folder = self.cache / key
            if not folder.is_dir() or folder.is_symlink():
                raise ValueError("缓存不存在")
            shutil.rmtree(folder)
            return {}

    def remove(self, ident):
        with self.lock:
            item = self.lookup(ident)
            if item in self.active():
                raise ValueError("请等待任务完成")
            folder = self.files / ident
            if folder.exists():
                shutil.rmtree(folder)
            (self.records / (ident + ".log")).unlink(missing_ok=True)
            (self.records / (ident + ".json")).unlink()
            del self.jobs[ident]
            return {}

    def lookup(self, ident):
        if (
            not isinstance(ident, str)
            or not JOB.fullmatch(ident)
            or ident not in self.jobs
        ):
            raise ValueError("任务不存在")
        return self.jobs[ident]

    def download(self, ident, index):
        with self.lock:
            item = self.lookup(ident)
            if (
                item["state"] != "done"
                or type(index) is not int
                or not 0 <= index < len(item["images"])
            ):
                raise ValueError("镜像不存在")
            image = item["images"][index]
            name = image["name"]
            if not ib.FILENAME.fullmatch(name):
                raise ValueError("镜像名称异常")
            path = self.files / ident / name
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size != image["size"]
            ):
                raise ValueError("镜像文件不完整")
            return image, path.open("rb")

    def dispatch(self, action, data):
        if action == "ping":
            return {"ok": True}
        if action == "status":
            return self.status(data.get("cache", True))
        if action == "log":
            return self.logs(data.get("id"))
        if action in ("build", "preload"):
            return self.submit(action, data)
        if action == "cancel":
            return self.cancel(data.get("id"))
        if action == "clear":
            return self.clear(data.get("key"))
        if action == "delete":
            return self.remove(data.get("id"))
        if action == "get_settings":
            return self.get_settings()
        if action == "save_settings":
            return self.save_settings(data)
        if action == "cleanup":
            return self.cleanup()
        if action == "webhook_test":
            return self.test_webhook(data)
        if action == "system":
            return ib.diagnostics(self.work)
        if action == "list_packages":
            return self.list_packages()
        if action == "fetch_package":
            return self.fetch_package_url(data)
        if action == "delete_package":
            return self.delete_package(data.get("name"))
        if action == "feed_packages":
            return self.feed_packages(data)
        raise ValueError("未知操作")


class Request(socketserver.StreamRequestHandler):
    timeout = 45

    def send(self, value):
        self.wfile.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")

    def handle(self):
        if not IPC_SEMAPHORE.acquire(blocking=False):
            try:
                self.send({"error": "构建服务繁忙，请稍后重试"})
            except OSError:
                pass
            return
        header_sent = False
        try:
            query = json.loads(self.rfile.readline(400 * 1024))
            action, data = query["action"], query["data"]
            if action == "upload_pkg":
                self.connection.settimeout(300)
                meta = self.server.builder.save_package_stream(
                    data.get("name"), data.get("size"), self.rfile
                )
                self.send(meta)
                return
            if action == "download":
                image, stream = self.server.builder.download(data["id"], data["index"])
                with stream:
                    header_sent = True
                    self.send(image)
                    if not data.get("head"):
                        self.connection.settimeout(300)
                        shutil.copyfileobj(stream, self.wfile, 256 * 1024)
                return
            self.send(self.server.builder.dispatch(action, data))
        except (KeyError, ValueError, TypeError, OSError) as exc:
            if not header_sent:
                try:
                    self.send({"error": str(exc) or "构建服务请求失败"})
                except OSError:
                    pass
        finally:
            IPC_SEMAPHORE.release()


if sys.platform == "linux":

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        request_queue_size = 32

        def verify_request(self, request, address):
            # RuntimeDirectory is created by systemd and owned by the panel's DynamicUser.
            uid = struct.unpack(
                "3i", request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )[1]
            try:
                return uid == 0 or uid == WEB_RUNTIME.stat().st_uid
            except FileNotFoundError:
                return False


if __name__ == "__main__":
    if sys.platform != "linux" or os.geteuid() == 0:
        sys.exit("请使用非 root 的 Linux systemd 构建服务")
    builder = Builder(Path(os.environ["STATE_DIRECTORY"]))
    Path(SOCKET).unlink(missing_ok=True)
    with Server(SOCKET, Request) as server:
        server.builder = builder
        mode = 0o666
        try:
            import grp

            gid = grp.getgrnam(IPC_GROUP).gr_gid
            os.chown(SOCKET, -1, gid)
            mode = 0o660
        except (ImportError, KeyError, PermissionError, OSError):
            pass
        os.chmod(SOCKET, mode)
        threading.Thread(target=builder.loop, daemon=True).start()
        server.serve_forever()
