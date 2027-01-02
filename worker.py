"""Serialized, persistent ImageBuilder queue. Only the panel can contact the Unix socket."""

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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import imagebuilder as ib

SOCKET = "/run/w-ui-builder/control"
WEB_RUNTIME = Path("/run/w-ui-web")
JOB = re.compile(r"[0-9a-f]{32}")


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
        self.records = root / "jobs"
        self.files = root / "firmware"
        self.cache = root / "cache"
        self.work = root / "work"
        for folder in (self.records, self.files, self.cache, self.work):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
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
            self.jobs[item["id"]] = item
            self.todo.put(item)
            return {"id": item["id"]}

    def active(self):
        return [j for j in self.jobs.values() if j["state"] in ("queued", "running")]

    def process(self, item):
        self.update(item, state="running", stage="准备中")

        def stage(msg):
            self.update(item, stage=msg)

        try:
            images = ib.build(
                item["request"],
                self.cache / item["key"],
                self.work,
                self.files / item["id"],
                stage,
                item["kind"] == "preload",
            )
        except Exception as exc:  # noqa: BLE001 - isolate a failed task from subsequent jobs
            self.update(
                item,
                state="failed",
                error=str(exc)[:3000] or "构建失败",
                finished=now(),
            )
        else:
            self.update(
                item, state="done", stage="已完成", images=images, finished=now()
            )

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
        if action in ("build", "preload"):
            return self.submit(action, data)
        if action == "clear":
            return self.clear(data.get("key"))
        if action == "delete":
            return self.remove(data.get("id"))
        raise ValueError("未知操作")


class Request(socketserver.StreamRequestHandler):
    timeout = 45

    def send(self, value):
        self.wfile.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")

    def handle(self):
        try:
            query = json.loads(self.rfile.readline(65537))
            action, data = query["action"], query["data"]
            if action == "download":
                image, stream = self.server.builder.download(data["id"], data["index"])
                with stream:
                    self.send(image)
                    if not data.get("head"):
                        shutil.copyfileobj(stream, self.wfile, 256 * 1024)
                return
            self.send(self.server.builder.dispatch(action, data))
        except (KeyError, ValueError, TypeError, OSError) as exc:
            self.send({"error": str(exc) or "构建服务请求失败"})


if sys.platform == "linux":

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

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
        os.chmod(SOCKET, 0o666)
        threading.Thread(target=builder.loop, daemon=True).start()
        server.serve_forever()
