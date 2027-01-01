import io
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

    def test_login_logout(self):
        self.srv.next_try = 0
        body = urlencode({"username": "admin", "password": self.pw})
        self.assertEqual(
            self.request("/login", body, Origin="https://unrelated.example")[0], 403
        )
        status, headers, _ = self.request("/login", body)
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertIn(b"w-ui-session", self.request("/", Cookie=cookie)[2])
        self.assertEqual(self.request("/app.mjs", Cookie=cookie)[0], 200)
        self.assertEqual(
            self.request("/logout", "", Cookie=cookie, **{"X-W-UI": "1"})[0], 204
        )
        self.assertEqual(self.request("/app.mjs", Cookie=cookie)[0], 401)

    def test_anonymous(self):
        self.assertIn(b'action="/login"', self.request("/")[2])
        self.assertEqual(self.request("/app.mjs")[0], 401)
        self.assertEqual(self.request("/../server.py")[0], 404)
        self.assertEqual(self.request("/login.html")[0], 404)
        self.assertEqual(self.request("/", Host="external.example")[0], 403)
        self.assertEqual(self.request("/logo.svg")[0], 200)

    def test_login_failure(self):
        self.srv.next_try = 0
        self.assertEqual(
            self.request("/login", "username=admin&password=wrong")[0], 401
        )
        self.assertEqual(
            self.request("/login", "username=admin&password=wrong")[0], 429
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
                mock.patch.object(manage, "run"),
                mock.patch.object(manage, "wait_ready") as wait,
                mock.patch.object(manage, "show_login"),
            ):
                manage.install([])
                key = manage.LOGIN.read_bytes()
                manage.install(["demo/project", "main"])
                self.assertEqual(manage.LOGIN.read_bytes(), key)
                old = manage.CURRENT.resolve()
                wait.side_effect = RuntimeError("rollback")
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    manage.install([])
                self.assertEqual(old, manage.CURRENT.resolve())
                manage.guard(True)
                with mock.patch("builtins.input", return_value="DELETE"):
                    manage.uninstall()
                self.assertFalse(root.exists())
                self.assertFalse(conf.exists())
