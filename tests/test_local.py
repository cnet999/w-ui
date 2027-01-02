"""Offline checks for download verification, queue persistence, deletion, and account rotation."""

import hashlib
import io
import json
import re
import socket
import socketserver
import sys
import tarfile
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import linux_smoke

import imagebuilder as ib
import worker
from server import Panel, fresh_login

REQ = {
    "os": "immortalwrt",
    "version": "25.12.3",
    "target": "x86/64",
    "profile": "generic",
    "packages": ["luci", "luci-app-ddns"],
    "host": "router",
    "ip": "192.168.1.1",
    "filesystem": "ext4",
    "size": 256,
}
ARCHIVE = "immortalwrt-imagebuilder-25.12.3-x86-64.Linux-x86_64.tar.xz"
IMAGE = "immortalwrt-test.img.gz"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def fixture():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as tar:
        make = (
            "-include .profiles.mk\n"
            ".profiles.mk: .targetinfo\n"
            "\t@$(CURDIR)/scripts/target-metadata.pl profile_mk $< 'x86/64' > $@\n"
            "image:\n"
            '\ttest "$(PROFILE_NAMES)" = DEVICE_generic\n'
            '\ttest "$(PROFILE)" = generic && test "$(ROOTFS_FILESYSTEM)" = ext4 && test "$(ROOTFS_PARTSIZE)" = 256\n'
            '\ttest "$(PACKAGES)" = "luci luci-app-ddns"\n'
            '\tgrep -q "192.168.1.1" "$(FILES)/etc/uci-defaults/99-w-ui"\n'
            "\techo cached > dl/package.apk\n"
            '\tprintf output > "$(BIN_DIR)/' + IMAGE + '"\n'
        ).encode()
        script = (
            b"#!/bin/sh\nset -eu\n"
            b'test -d "$TMPDIR" && test "$TMPDIR" = "$PWD/tmp" || exit 1\n'
            b"echo 'PROFILE_NAMES = DEVICE_generic'\n"
        )
        for path, data in [
            ("Makefile", make),
            (".targetinfo", b"device"),
            ("scripts/target-metadata.pl", script),
        ]:
            entry = tarfile.TarInfo("ib/" + path)
            entry.size = len(data)
            entry.mode = 0o644
            tar.addfile(entry, io.BytesIO(data))
    return buf.getvalue()


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.builder = worker.Builder(self.root)
        self.archive = fixture()
        self.urls = []
        self.bad = False
        for name, value in [("environment", lambda: ""), ("fetch", self.fetch)]:
            p = patch.object(ib, name, value)
            p.start()
            self.addCleanup(p.stop)

    def fetch(self, url, limit, output=None, report=ib.quiet):
        self.urls.append(url)
        filename = url.rsplit("/", 1)[1]
        profiles = json.dumps(
            {
                "target": "x86/64",
                "version_number": "25.12.3",
                "profiles": {"generic": {"images": [{"name": IMAGE}]}},
            }
        ).encode()
        if filename == "sha256sums":
            return (
                digest(self.archive)
                + " *"
                + ARCHIVE
                + "\n"
                + digest(profiles)
                + " *profiles.json\n"
            ).encode()
        if filename == "profiles.json":
            return profiles
        self.assertEqual(filename, ARCHIVE)
        self.assertTrue(
            url.startswith(
                "https://downloads.immortalwrt.org/releases/25.12.3/targets/x86/64/"
            )
        )
        output.write_bytes(b"bad" if self.bad else self.archive)
        return ib.sha256(output)

    def test_validated_parameters(self):
        for change in (
            {"os": "other"},
            {"profile": ".."},
            {"version": "a/b"},
            {"packages": ["-busybox"]},
            {"size": False},
            {"ip": "8.8.8.8"},
            {"filesystem": "unknown"},
            {"extra": "field"},
            {"host": "two words"},
            {"target": "../64"},
        ):
            with self.assertRaises(ValueError):
                ib.validate({**REQ, **change})
        req = ib.validate(REQ)
        (self.root / "Makefile").write_text("ROOTFS_FILESYSTEM")
        cmd = ib.command(req, self.root, self.root / "out")
        self.assertIn("PACKAGES=luci luci-app-ddns", cmd)
        self.assertIn("ROOTFS_PARTSIZE=256", cmd)
        self.assertIn("ROOTFS_FILESYSTEM=ext4", cmd)
        self.assertIn(
            "hostname='router'",
            (self.root / "wui-files/etc/uci-defaults/99-w-ui").read_text(),
        )

    def test_queue_and_cache(self):
        b = self.builder
        ident = b.submit("preload", REQ)
        self.assertEqual(ident, b.submit("preload", REQ))
        item = b.todo.get_nowait()
        with self.assertRaises(ValueError):
            b.remove(item["id"])
        with self.assertRaises(ValueError):
            b.clear(item["key"])
        restarted = worker.Builder(self.root)
        item = restarted.todo.get_nowait()
        restarted.process(item)
        self.assertEqual(item["state"], "done", item.get("error"))
        self.assertEqual(len(self.urls), 3)
        self.assertTrue(restarted.status()["caches"][0]["ready"])
        ib.prepare(REQ, b.cache / item["key"], lambda _: None)
        self.assertEqual(len(self.urls), 3)
        (b.cache / item["key"] / ARCHIVE).write_bytes(b"bad")
        self.bad = True
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            ib.prepare(REQ, b.cache / item["key"], lambda _: None)
        self.assertFalse(list((b.cache / item["key"]).glob("*.part")))
        restarted.clear(item["key"])
        self.assertFalse(restarted.status()["caches"])

    def test_missing_device_and_disk_full(self):
        item = self.builder.submit("build", {**REQ, "profile": "unknown"})
        self.builder.process(self.builder.todo.get_nowait())
        self.assertEqual(self.builder.lookup(item["id"])["state"], "failed")
        self.assertEqual(len(self.urls), 2)
        with patch("imagebuilder.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            with self.assertRaisesRegex(ValueError, "空间不足"):
                self.builder.submit("build", REQ)
        with self.assertRaises(ValueError):
            self.builder.clear("../jobs")

    def test_publish_and_recovery(self):
        b = self.builder
        ident = b.submit("build", REQ)["id"]
        item = b.todo.get_nowait()
        b.update(item, state="running")
        out = b.files / ident
        out.mkdir()
        (out / IMAGE).write_bytes(b"output")
        info = {
            "target": "x86/64",
            "profiles": {
                "generic": {"images": [{"name": IMAGE, "sha256": digest(b"output")}]}
            },
        }
        ib.save(out / "profiles.json", info)
        images = ib.collect(REQ, out, [])
        ib.save(out / "images.json", images)
        info["target"] = "rockchip/armv8"
        ib.save(out / "profiles.json", info)
        with self.assertRaisesRegex(ValueError, "不匹配"):
            ib.collect(REQ, out, [])
        b = worker.Builder(self.root)
        self.assertEqual(b.lookup(ident)["state"], "done")
        (b.cache / item["key"]).mkdir()
        b.clear(item["key"])
        image, stream = b.download(ident, 0)
        with stream:
            self.assertEqual(digest(stream.read()), image["sha256"])
        with self.assertRaises(ValueError):
            b.download(ident, -1)
        b.remove(ident)
        self.assertFalse(out.exists())
        self.assertEqual(worker.Builder(self.root).jobs, {})

    def test_interruption(self):
        self.builder.submit("build", REQ)
        item = self.builder.todo.get_nowait()
        self.builder.update(item, state="running")
        b = worker.Builder(self.root)
        self.assertEqual(b.lookup(item["id"])["state"], "failed")
        self.assertTrue(b.todo.empty())

    @unittest.skipUnless(sys.platform == "linux", "GNU tar, symlinks and make")
    def test_real_make_with_fixture(self):
        b = self.builder
        b.submit("build", REQ)
        item = b.todo.get_nowait()
        b.process(item)
        self.assertEqual(item["state"], "done", item.get("error"))
        self.assertTrue((b.cache / item["key"] / "dl/package.apk").is_file())
        self.assertEqual((b.files / item["id"] / IMAGE).read_bytes(), b"output")
        self.assertIn("echo cached", b.logs(item["id"])["text"])
        self.assertIn("机型清单校验通过", b.logs(item["id"])["text"])
        self.assertIn("恢复所有者执行权限", b.logs(item["id"])["text"])
        self.assertFalse(list(b.work.iterdir()))

    def test_v130_packages_scripts_files_cancel_settings_cleanup(self):
        # Safe -pkg exclusion, custom_script, and extra_files
        ext_req = {
            **REQ,
            "packages": ["-dnsmasq", "dnsmasq-full", "luci"],
            "custom_script": "uci set system.@system[0].zonename='Asia/Shanghai'\nuci commit system",
            "extra_files": [{"path": "/etc/banner", "content": "hello w-ui\n"}],
        }
        validated = ib.validate(ext_req)
        self.assertIn("-dnsmasq", validated["packages"])
        # Makefile without ROOTFS_FILESYSTEM no longer crashes
        (self.root / "Makefile").write_text("image:\n\ttrue\n")
        msgs = []
        cmd = ib.command(validated, self.root, self.root / "out", msgs.append)
        self.assertIn("PACKAGES=-dnsmasq dnsmasq-full luci", cmd)
        self.assertFalse(any(a.startswith("ROOTFS_FILESYSTEM=") for a in cmd))
        self.assertTrue(any("ROOTFS_FILESYSTEM" in m for m in msgs))
        self.assertIn(
            "Asia/Shanghai",
            (self.root / "wui-files/etc/uci-defaults/99-w-ui-custom").read_text(encoding="utf8"),
        )
        self.assertEqual(
            (self.root / "wui-files/etc/banner").read_text(encoding="utf8"),
            "hello w-ui\n",
        )
        with self.assertRaises(ValueError):
            ib.validate({**REQ, "extra_files": [{"path": "/etc/../passwd", "content": "x"}]})

        # Cancel queued job
        b = self.builder
        ident = b.submit("preload", REQ)["id"]
        res = b.cancel(ident)
        self.assertEqual(res["state"], "cancelled")
        item = b.todo.get_nowait()
        b.process(item)
        self.assertEqual(b.lookup(ident)["state"], "cancelled")

        # Settings validation, persistence & webhook SSRF guard
        with self.assertRaises(ValueError):
            b.save_settings({"webhook_url": "http://127.0.0.1:9999/hook"})
        saved = b.save_settings(
            {
                "mirror_openwrt": "https://mirrors.tuna.tsinghua.edu.cn/openwrt",
                "proxy": "http://192.168.1.2:7890",
                "catalog_proxy": True,
                "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=abc",
                "keep_jobs": 1,
            }
        )
        self.assertEqual(saved["keep_jobs"], 1)
        self.assertEqual(worker.Builder(self.root).get_settings()["catalog_proxy"], True)

        # Retention cleanup keeps only newest keep_jobs completed builds
        ids = []
        for idx in range(3):
            jid = b.submit("build", {**REQ, "host": f"r{idx}"})["id"]
            job = b.todo.get_nowait()
            out = b.files / jid
            out.mkdir()
            (out / IMAGE).write_bytes(b"img")
            b.update(
                job,
                state="done",
                finished=1000 + idx * 100,
                images=[{"name": IMAGE, "size": 3, "sha256": digest(b"img")}],
            )
            ids.append(jid)
        cleaned = b.cleanup()
        self.assertEqual(cleaned["removed"], 2)
        self.assertIn(ids[-1], b.jobs)
        self.assertNotIn(ids[0], b.jobs)

        # Diagnostics
        diag = ib.diagnostics(b.work)
        self.assertIn("tools", diag)
        self.assertIn("dirs", diag)

    def test_v140_custom_feeds_and_local_packages(self):
        # Template validation, expansion & SSRF blocking
        with self.assertRaises(ValueError):
            ib.validate_feed_template("https://127.0.0.1/feed")
        with self.assertRaises(ValueError):
            ib.validate_feed_template("http://example.com/feed")
        tpl = "https://example.com/packages-{release}/{arch}/passwall_luci"
        self.assertEqual(
            ib.expand_feed_url(tpl, "24.10.1", "aarch64_generic"),
            "https://example.com/packages-24.10/aarch64_generic/passwall_luci",
        )
        parsed = ib.parse_opkg_packages_text(
            "Package: luci-app-passwall\nVersion: 25.1-1\n\nPackage: luci-app-passwall2\nVersion: 25.2-1\n"
        )
        self.assertEqual(parsed["luci-app-passwall"], "25.1-1")
        self.assertEqual(parsed["luci-app-passwall2"], "25.2-1")

        # Build a valid mock .ipk with control.tar.gz inside tar.gz
        ctrl_buf = io.BytesIO()
        with tarfile.open(fileobj=ctrl_buf, mode="w:gz") as ct:
            ctrl_bytes = b"Package: luci-app-openclash\nVersion: 0.46.0\nArchitecture: all\n"
            ti = tarfile.TarInfo("./control")
            ti.size = len(ctrl_bytes)
            ct.addfile(ti, io.BytesIO(ctrl_bytes))
        ipk_buf = io.BytesIO()
        with tarfile.open(fileobj=ipk_buf, mode="w:gz") as outer:
            cb = ctrl_buf.getvalue()
            ti = tarfile.TarInfo("./control.tar.gz")
            ti.size = len(cb)
            outer.addfile(ti, io.BytesIO(cb))
        ipk_bytes = ipk_buf.getvalue()

        b = self.builder
        meta = b.save_package_stream(
            "luci-app-openclash_0.46.0_all.ipk", len(ipk_bytes), io.BytesIO(ipk_bytes)
        )
        self.assertEqual(meta["pkg"], "luci-app-openclash")
        self.assertEqual(meta["version"], "0.46.0")
        self.assertEqual(meta["format"], "ipk")
        self.assertEqual(len(b.list_packages()["packages"]), 1)

        # Save custom feed setting & apply to opkg staging dir
        cfg = b.save_settings(
            {
                "custom_feeds": [
                    {"name": "passwall_luci", "url": tpl, "os": "", "enabled": True}
                ],
                "allow_unsigned_feeds": True,
            }
        )
        opkg_src = self.root / "opkg_src"
        opkg_src.mkdir()
        (opkg_src / "repositories.conf").write_text(
            "src/gz base https://downloads.openwrt.org/releases/24.10.1/packages/x86_64/base\noption check_signature\n",
            encoding="utf8",
        )
        ib._apply_custom_feeds_and_local_pkgs(
            opkg_src,
            {**REQ, "version": "24.10.1"},
            "x86_64",
            cfg,
            b.packages_dir,
            ib.quiet,
        )
        conf_text = (opkg_src / "repositories.conf").read_text(encoding="utf8")
        self.assertIn("src/gz passwall_luci https://example.com/packages-24.10/x86_64/passwall_luci", conf_text)
        self.assertIn("# option check_signature", conf_text)
        self.assertTrue((opkg_src / "packages/luci-app-openclash_0.46.0_all.ipk").is_file())

        # Apply to apk staging dir (25.12+)
        apk_src = self.root / "apk_src"
        apk_src.mkdir()
        (apk_src / "repositories").write_text(
            "https://downloads.openwrt.org/releases/25.12.7/packages/x86_64/base/packages.adb\n",
            encoding="utf8",
        )
        (apk_src / "Makefile").write_text(
            "APK := staging_dir/host/bin/apk $(if $(CONFIG_SIGNATURE_CHECK),,--allow-untrusted)\n",
            encoding="utf8",
        )
        unsigned_flag = ib._apply_custom_feeds_and_local_pkgs(
            apk_src,
            {**REQ, "version": "25.12.7"},
            "x86_64",
            cfg,
            b.packages_dir,
            ib.quiet,
        )
        self.assertTrue(unsigned_flag)
        self.assertIn(
            "https://example.com/packages-25.12/x86_64/passwall_luci/packages.adb",
            (apk_src / "repositories").read_text(encoding="utf8"),
        )
        self.assertIn("--allow-untrusted", (apk_src / "Makefile").read_text(encoding="utf8"))
        self.assertNotIn("CONFIG_SIGNATURE_CHECK", (apk_src / "Makefile").read_text(encoding="utf8"))

        # Delete local package
        b.delete_package("luci-app-openclash_0.46.0_all.ipk")
        self.assertEqual(b.list_packages()["packages"], [])


class Accounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "account.json"
        self.pw, self.seed = fresh_login()
        self.srv = Panel(0, self.seed, account_path=self.path)
        thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def request(
        self,
        path,
        cookie="",
        body=None,
        csrf="",
        media="application/json",
        site="same-origin",
    ):
        c = HTTPConnection(*self.srv.server_address, timeout=5)
        headers = {
            "Host": "10.0.1.20:7088",
            "Origin": "https://panel.example:8888",
            "Cookie": cookie,
            "Content-Type": media,
            "Sec-Fetch-Site": site,
            "X-WUI-CSRF": csrf,
        }
        c.request("GET" if body is None else "POST", path, body, headers)
        r = c.getresponse()
        result = (r.status, r.getheader("Set-Cookie", "").split(";")[0], r.read())
        c.close()
        return result

    def login(self, name, pw):
        self.srv.next_try = 0
        _, pre, page = self.request("/")
        form = re.search(rb'name="csrf" value="([^"]+)"', page)[1].decode()
        return self.request(
            "/login",
            pre,
            urlencode({"username": name, "password": pw, "csrf": form}),
            media="application/x-www-form-urlencoded",
        )

    def test_account_update_and_rotation(self):
        self.assertEqual(self.request("/api/session")[0], 401)
        self.assertEqual(self.request("/api/download/" + "1" * 32 + "/0")[0], 401)
        self.assertEqual(self.request("/api/log/" + "1" * 32)[0], 401)
        first = self.login("admin", self.pw)[1]
        second = self.login("admin", self.pw)[1]
        token = json.loads(self.request("/api/session", first)[2])["csrf"]
        fields = {
            "current": self.pw,
            "username": "owner",
            "password": "other-password",
            "confirm": "other-password",
        }
        data = json.dumps(fields)
        for cookie, csrf, site in [
            (second, token, "same-origin"),
            (first, "", "same-origin"),
            (first, token, "cross-site"),
        ]:
            self.assertEqual(
                self.request("/api/account", cookie, data, csrf, site=site)[0], 403
            )
        self.assertEqual(
            self.request(
                "/api/account", first, json.dumps({**fields, "current": "wrong"}), token
            )[0],
            400,
        )
        self.srv.change_after = 0
        with patch("server.persist_account", side_effect=OSError):
            self.assertEqual(self.request("/api/account", first, data, token)[0], 500)
        self.assertFalse(self.path.exists())
        self.srv.change_after = 0
        code, current, result = self.request("/api/account", first, data, token)
        self.assertEqual(code, 200)
        self.assertNotIn(current, [first, second])
        self.assertNotEqual(json.loads(result)["csrf"], token)
        self.assertEqual(self.request("/api/session", current)[0], 200)
        for invalid in (first, second):
            self.assertEqual(self.request("/api/session", invalid)[0], 401)
        self.assertNotIn("other-password", self.path.read_text())
        self.assertEqual(self.login("admin", self.pw)[0], 401)
        self.assertEqual(self.login("owner", "other-password")[0], 303)
        with Panel(0, self.seed, account_path=self.path) as restarted:
            self.assertEqual(restarted.username, "owner")
            self.assertEqual(restarted.credential, self.srv.credential)
        with Panel(0, fresh_login()[1], account_path=self.path) as reset:
            self.assertEqual(reset.username, "admin")

    def test_name_only_and_preview(self):
        cookie = self.login("admin", self.pw)[1]
        token = json.loads(self.request("/api/session", cookie)[2])["csrf"]
        self.assertEqual(self.request("/api/build", cookie, "{}", "")[0], 403)
        self.assertEqual(self.request("/api/build", cookie, "{}", token)[0], 503)
        payload = json.dumps({"username": "新账号", "current": self.pw})
        self.assertEqual(self.request("/api/account", cookie, payload, token)[0], 200)
        self.assertEqual(self.login("新账号", self.pw)[0], 303)

    def test_worker_bridge(self):
        cookie = self.login("admin", self.pw)[1]
        if sys.platform == "linux":
            backend = worker.Server(str(self.path.parent / "control"), worker.Request)
        else:
            # Exercise the same wire format and streaming path on platforms without AF_UNIX.
            backend = socketserver.TCPServer(("127.0.0.1", 0), worker.Request)
            tcp = patch(
                "server.Handler.worker_socket",
                lambda _: socket.socket(socket.AF_INET, socket.SOCK_STREAM),
            )
            tcp.start()
            self.addCleanup(tcp.stop)
        self.srv.worker = backend.server_address
        with patch.object(worker, "WEB_RUNTIME", self.path.parent), backend:
            backend.builder = worker.Builder(self.path.parent / "jobs")
            threading.Thread(target=backend.serve_forever, daemon=True).start()
            try:
                self.assertEqual(self.request("/api/status", cookie)[0], 200)
                token = json.loads(self.request("/api/session", cookie)[2])["csrf"]
                with patch.object(ib, "environment", return_value=""):
                    code, _, body = self.request(
                        "/api/build", cookie, json.dumps(REQ), token
                    )
                self.assertEqual(code, 200)
                ident = json.loads(body)["id"]
                item = backend.builder.lookup(ident)
                code, _, payload = self.request("/api/log/" + ident, cookie)
                self.assertEqual(code, 200)
                self.assertIn("已排队", json.loads(payload)["text"])
                self.assertEqual(self.request("/api/log/../../etc", cookie)[0], 404)
                self.assertEqual(self.request("/api/log/" + "0" * 32, cookie)[0], 400)
                out = backend.builder.files / ident
                out.mkdir()
                (out / IMAGE).write_bytes(b"abc")
                backend.builder.update(
                    item, state="done", images=ib.collect(REQ, out, [IMAGE])
                )
                self.assertEqual(
                    self.request("/api/download/" + ident + "/0", cookie)[2], b"abc"
                )
                address = "127.0.0.1:" + str(self.srv.server_port)
                self.srv.next_try = 0
                with (
                    patch.object(
                        sys, "stdin", io.StringIO("初始密码仅在此显示一次： " + self.pw)
                    ),
                    patch.object(sys, "argv", ["linux_smoke.py", address]),
                ):
                    linux_smoke.main()
            finally:
                backend.shutdown()
