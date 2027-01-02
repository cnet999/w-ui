"""GitHub runner smoke test for a disposable installation. Reads the installer output from stdin."""

import argparse
import hashlib
import json
import re
import secrets
import sys
import time
from http.client import HTTPConnection
from urllib.parse import urlencode


class Client:
    def __init__(self, address):
        self.address = address
        self.cookie = ""
        self.csrf = ""

    def request(self, path, data=None):
        conn = HTTPConnection(self.address, timeout=60)
        headers = {
            "Cookie": self.cookie,
            "X-WUI-CSRF": self.csrf,
            "Origin": "https://proxy.example.test:8443",
        }
        if isinstance(data, dict):
            headers["Content-Type"] = "application/json"
            data = json.dumps(data)
        elif data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        conn.request("GET" if data is None else "POST", path, data, headers)
        response = conn.getresponse()
        body = response.read()
        conn.close()
        if response.status not in (200, 303):
            raise RuntimeError(f"{path}: {response.status} {body[:200]!r}")
        cookie = response.getheader("Set-Cookie")
        if cookie:
            self.cookie = cookie.split(";")[0]
        return body

    def api(self, action, data=None):
        return json.loads(self.request("/api/" + action, data))

    def login(self, user, password):
        self.cookie = ""
        self.csrf = ""
        token = re.search(rb'name="csrf" value="([^"]+)"', self.request("/"))[
            1
        ].decode()
        self.request(
            "/login", urlencode({"username": user, "password": password, "csrf": token})
        )
        identity = self.api("session")
        assert identity["username"] == user and not identity["preview"]
        self.csrf = identity["csrf"]

    def run_build(self, action, req):
        job_id = self.api(action, req)["id"]
        end = time.monotonic() + 2000
        stage = None
        while time.monotonic() < end:
            item = next(j for j in self.api("status?jobs")["jobs"] if j["id"] == job_id)
            if stage != item["stage"]:
                stage = item["stage"]
                print(req["os"], action, stage, flush=True)
            if item["state"] == "failed":
                print(self.api("log/" + job_id)["text"][-3000:])
                raise RuntimeError(item["error"])
            if item["state"] == "done":
                log = self.api("log/" + job_id)
                assert "任务完成" in log["text"]
                return item
            time.sleep(3)
        raise TimeoutError("本地任务超时")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address")
    parser.add_argument(
        "provider",
        choices=["openwrt", "immortalwrt", "openwrt-r5s", "none"],
        default="none",
        nargs="?",
    )
    args = parser.parse_args()
    pw = re.search(r"初始密码仅在此显示一次：\s+(\S+)", sys.stdin.read())[1]
    c = Client(args.address)
    c.login("admin", pw)
    status = c.api("status")
    assert "caches" in status and "jobs" in status
    replacement = secrets.token_urlsafe(20)
    result = c.api(
        "account",
        {
            "username": "runner",
            "current": pw,
            "password": replacement,
            "confirm": replacement,
        },
    )
    assert c.csrf != result["csrf"]
    c.csrf = result["csrf"]
    assert c.api("session")["username"] == "runner"
    c.login("runner", replacement)
    print("面板登录、会话轮换和 systemd 构建服务通信通过")
    if args.provider == "none":
        return
    if status["reason"]:
        raise RuntimeError(status["reason"])
    r5s = args.provider == "openwrt-r5s"
    provider = "openwrt" if r5s else args.provider
    version = {"openwrt": "25.12.7", "immortalwrt": "25.12.3"}[provider]
    req = {
        "os": provider,
        "version": version,
        "target": "rockchip/armv8" if r5s else "x86/64",
        "profile": "friendlyarm_nanopi-r5s" if r5s else "generic",
    }
    preload = c.run_build("preload", req)
    assert any(
        e["ready"] and e["key"] == preload["key"] for e in c.api("status")["caches"]
    )
    for packages in (["luci"], ["luci", "luci-app-ddns"]):
        started = time.monotonic()
        job = c.run_build(
            "build",
            {**req, "packages": packages, "filesystem": "ext4", "host": "wui-ci"},
        )
        image_kind = "friendlyarm_nanopi-r5s-ext4-sysupgrade" if r5s else "combined"
        index = next(
            i
            for i, image in enumerate(job["images"])
            if image_kind in image["name"] and image["name"].endswith(".img.gz")
        )
        image = job["images"][index]
        content = c.request("/api/download/" + job["id"] + "/" + str(index))
        assert content.startswith(b"\x1f\x8b") and len(content) == image["size"]
        assert hashlib.sha256(content).hexdigest() == image["sha256"]
        print(
            image["name"],
            image["size"],
            "SHA-256 OK",
            round(time.monotonic() - started, 1),
            "s",
        )


if __name__ == "__main__":
    main()
