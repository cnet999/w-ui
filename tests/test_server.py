import io
import re
import sys
import tarfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import manage
from server import Panel, fresh_login


class Login(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw, key = fresh_login()
        cls.srv = Panel(0, key)
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join()

    def request(self, path, body=None, **headers):
        conn = HTTPConnection(*self.srv.server_address, timeout=5)
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            headers.setdefault("Origin", f"http://127.0.0.1:{self.srv.server_port}")
        conn.request("POST" if body is not None else "GET", path, body, headers)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, r.headers, data

    def form(self, headers, password=None):
        status, h, page = self.request("/", **headers)
        self.assertEqual(status, 200)
        token = re.search(rb'name="csrf" value="([a-zA-Z0-9_-]+)"', page)[1].decode()
        body = urlencode(
            {
                "username": "admin",
                "password": self.pw if password is None else password,
                "csrf": token,
            }
        )
        return body, h["Set-Cookie"].split(";")[0]

    def test_login_logout(self):
        for host, origin, forwarded in [
            ("127.0.0.1:8877", "http://127.0.0.1:8877", {}),
            (
                "fw.example.org:8888",
                "https://fw.example.org:8888",
                {"X-Forwarded-Proto": "https"},
            ),
            ("127.0.0.1:8877", "https://proxy.example.net:12345", {}),
            (
                "10.0.0.5:9876",
                "https://panel.example.org",
                {"X-Forwarded-Host": "panel.example.org", "X-Forwarded-Proto": "https"},
            ),
            ("[::1]:18080", "http://[::1]:18080", {}),
            ("192.168.0.99:32100", "http://192.168.0.99:32100", {}),
        ]:
            with self.subTest(host=host, origin=origin):
                self.srv.next_try = 0
                headers = {"Host": host, **forwarded}
                body, pre = self.form(headers)
                headers["Origin"] = origin
                status, h, _ = self.request("/login", body, Cookie=pre, **headers)
                self.assertEqual(status, 303)
                self.assertEqual(h["Location"], "/")
                self.assertIn("HttpOnly", h["Set-Cookie"])
                self.assertIn("SameSite=Strict", h["Set-Cookie"])
                self.assertEqual(
                    "Secure" in h["Set-Cookie"], origin.startswith("https://")
                )
                cookie = h["Set-Cookie"].split(";")[0]
                self.assertIn(
                    b"w-ui-session", self.request("/", Cookie=cookie, **headers)[2]
                )
                self.assertEqual(
                    self.request("/app.mjs", Cookie=cookie, **headers)[0], 200
                )
                self.assertEqual(
                    self.request(
                        "/logout", "", Cookie=cookie, **headers, **{"X-W-UI": "1"}
                    )[0],
                    204,
                )
                self.assertEqual(
                    self.request("/app.mjs", Cookie=cookie, **headers)[0], 401
                )
                self.assertEqual(
                    self.request("/login", body, Cookie=pre, **headers)[0], 403
                )

    def test_anonymous(self):
        self.assertIn(b'action="/login"', self.request("/")[2])
        self.assertEqual(self.request("/app.mjs")[0], 401)
        self.assertEqual(self.request("/../server.py")[0], 404)
        self.assertEqual(self.request("/login.html")[0], 404)
        self.assertEqual(self.request("/", Host="external.example")[0], 200)
        self.assertEqual(self.request("/logo.svg")[0], 200)

    def test_login_failure(self):
        self.srv.next_try = 0
        body, pre = self.form({}, "wrong")
        status, h, html = self.request("/login", body, Cookie=pre)
        self.assertEqual(status, 401)
        new_cookie = h["Set-Cookie"].split(";")[0]
        self.assertNotEqual(new_cookie, pre)
        new_token = re.search(rb'name="csrf" value="([a-zA-Z0-9_-]+)"', html)[
            1
        ].decode()
        self.srv.next_try = float("inf")
        self.addCleanup(setattr, self.srv, "next_try", 0)
        retry = urlencode({"username": "admin", "password": "wrong", "csrf": new_token})
        self.assertEqual(self.request("/login", retry, Cookie=new_cookie)[0], 429)

    def test_form_binding_and_expiration(self):
        self.srv.next_try = 0
        body, pre = self.form({})
        _, other = self.form({})
        self.assertEqual(self.request("/login", body)[0], 403)
        self.assertEqual(self.request("/login", body, Cookie=other)[0], 403)
        self.assertEqual(
            self.request(
                "/login", body, Cookie=pre, **{"Sec-Fetch-Site": "cross-site"}
            )[0],
            403,
        )
        self.assertEqual(
            self.request("/login", body, Cookie=pre, **{"Sec-Fetch-Site": "same-site"})[
                0
            ],
            403,
        )
        with mock.patch("server.time.monotonic", return_value=10**12):
            self.assertEqual(self.request("/login", body, Cookie=pre)[0], 403)

    def test_proxy_forwards_no_origin(self):
        self.srv.next_try = 0
        headers = {"Host": "localhost:8877", "X-Forwarded-Proto": "https"}
        body, pre = self.form(headers)
        conn = HTTPConnection(*self.srv.server_address, timeout=5)
        conn.request(
            "POST",
            "/login",
            body,
            {
                **headers,
                "Cookie": pre,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        response = conn.getresponse()
        self.assertEqual(response.status, 303)
        self.assertIn("Secure", response.getheader("Set-Cookie"))
        response.read()
        conn.close()

    def test_stateless_form_immune_to_get_flood(self):
        self.srv.next_try = 0
        body, pre = self.form({})
        # Flood with 1200 anonymous GETs; none should evict the legitimate pre-login form.
        for _ in range(1200):
            s, _, _ = self.request("/")
            self.assertEqual(s, 200)
        status, _, _ = self.request("/login", body, Cookie=pre)
        self.assertEqual(status, 303)

    def test_per_client_rate_limit_isolation(self):
        self.srv.next_try = 0
        bad_body, pre_a = self.form({"X-Forwarded-For": "203.0.113.10"}, "wrong")
        s1, _, _ = self.request(
            "/login", bad_body, Cookie=pre_a, **{"X-Forwarded-For": "203.0.113.10"}
        )
        self.assertEqual(s1, 401)
        # Client A is now backed off, while Client B can still log in cleanly.
        good_body, pre_b = self.form({"X-Forwarded-For": "203.0.113.20"})
        s2, _, _ = self.request(
            "/login", good_body, Cookie=pre_b, **{"X-Forwarded-For": "203.0.113.20"}
        )
        self.assertEqual(s2, 303)

    def test_catalog_proxy_ssrf_allowlist(self):
        self.srv.next_try = 0
        body, pre = self.form({})
        _, h, _ = self.request("/login", body, Cookie=pre)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(
            self.request(
                "/api/catalog?url=https://127.0.0.1:8877/api/session", Cookie=cookie
            )[0],
            403,
        )
        self.assertEqual(
            self.request(
                "/api/catalog?url=http://downloads.openwrt.org/releases/", Cookie=cookie
            )[0],
            400,
        )


class Archive(unittest.TestCase):
    def bootstrap(self, repo="demo/example", missing=None):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            for f in manage.FILES:
                if f != missing:
                    archive.add(f, arcname="project-main/" + f)
            archive.add(
                "README.md" if Path("README.md").exists() else "server.py",
                arcname="project-main/unused",
            )
        buf.seek(0)
        program = (
            Path("install.sh")
            .read_text(encoding="utf-8")
            .split("'PY'\n", 1)[1]
            .rsplit("\nPY", 1)[0]
        )

        def install(command, check):
            root = Path(command[2]).parent
            self.assertEqual(command[-3:], ["install", repo, "main"])
            self.assertEqual(
                set(manage.FILES),
                {
                    f.relative_to(root).as_posix()
                    for f in root.rglob("*")
                    if f.is_file()
                },
            )
            for f in manage.FILES:
                self.assertEqual(Path(f).read_bytes(), (root / f).read_bytes())

        with (
            mock.patch.object(sys, "argv", ["-", repo]),
            mock.patch("urllib.request.urlopen", return_value=buf),
            mock.patch("subprocess.run", side_effect=install) as run,
        ):
            exec(program, {})  # noqa: S102 - exercise the checked-in bootstrap with mocked I/O
            run.assert_called_once()

    def test_upgrade_from_fixed_file_list(self):
        # The old archive includes new manage.py and install.sh, but no worker.py.
        import tempfile

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(manage, "HERE", Path(tmp)),
            mock.patch.object(manage.sys, "platform", "linux"),
            mock.patch.object(manage.os, "geteuid", return_value=0, create=True),
            mock.patch.object(Path, "is_dir", return_value=True),
            mock.patch.object(manage.os, "execve", side_effect=SystemExit) as restart,
        ):
            with self.assertRaises(SystemExit):
                manage.main(["install", "example/w-ui", "v1.2.0"])
            self.assertEqual(
                restart.call_args.args[1],
                ["bash", str(Path(tmp) / "install.sh"), "example/w-ui", "v1.2.0"],
            )
            self.assertEqual(restart.call_args.args[2]["WUI_RELOAD_INSTALLER"], "1")
            with (
                mock.patch.dict(manage.os.environ, {"WUI_RELOAD_INSTALLER": "1"}),
                self.assertRaisesRegex(SystemExit, "不完整"),
            ):
                manage.main(["install", "example/w-ui", "v1.2.0"])
            restart.assert_called_once()

    def test_archive(self):
        self.bootstrap()

    def test_invalid_archive(self):
        with self.assertRaises(SystemExit):
            self.bootstrap(missing="server.py")
        with self.assertRaises(SystemExit):
            self.bootstrap("../src")

    @unittest.skipIf(
        sys.platform == "win32", "Linux symlink and systemd lifecycle check"
    )
    def test_lifecycle(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opt" / "w-ui"
            conf = Path(tmp) / "cfg"
            with (
                mock.patch.multiple(
                    manage,
                    ROOT=root,
                    CONF=conf,
                    CLI=Path(tmp) / "bin" / "w-ui",
                    STAMP=root / ".w-ui-personal",
                    UNIT=Path(tmp) / "w-ui.service",
                    CURRENT=root / "current",
                    LOGIN=conf / "login",
                ),
                mock.patch.object(manage, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(manage, "wait_ready") as wait,
                mock.patch.object(manage, "show_login"),
            ):
                manage.install([])
                manage.save_listener("::1", 18443)
                self.assertTrue(manage.builder_unit().is_file())
                key = manage.LOGIN.read_bytes()
                manage.install(["demo/project", "main"])
                self.assertEqual(manage.LOGIN.read_bytes(), key)
                self.assertEqual(manage.read_listener(), ("::1", 18443))
                old = manage.CURRENT.resolve()
                wait.side_effect = RuntimeError("rollback")
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    manage.install([])
                self.assertEqual(old, manage.CURRENT.resolve())
                manage.guard(True)
                with mock.patch("builtins.input", return_value="DELETE"):
                    manage.uninstall()
                self.assertFalse(manage.builder_unit().exists())
                self.assertFalse(root.exists())
                self.assertFalse(conf.exists())
