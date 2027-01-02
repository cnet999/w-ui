"""Exercise the actual range downloader and the worker with offline HTTP responses."""

import hashlib
import io
import json
import re
import socket
import ssl
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import imagebuilder as ib
import worker

NAME = "openwrt-imagebuilder-25.12.7-rockchip-armv8.Linux-x86_64.tar.zst"
ROOT = "https://downloads.openwrt.org/releases/25.12.7/targets/rockchip/armv8/"
REQ = {
    "os": "openwrt",
    "version": "25.12.7",
    "target": "rockchip/armv8",
    "profile": "friendlyarm_nanopi-r5s",
}
RAW = bytes(range(123))
HASH = hashlib.sha256(RAW).hexdigest()


class Response(io.BytesIO):
    def __init__(self, data, span=None, fail=False):
        super().__init__(data)
        self.status = 206 if span else 200
        self.headers = {"Content-Length": str(len(data))}
        if span:
            self.headers["Content-Range"] = span
        self.fail = fail

    def read1(self, amount):
        if self.fail and self.tell():
            raise TimeoutError
        return super().read1(min(7, amount))


class Transfer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.builder = worker.Builder(self.root)
        self.file = self.root / "archive.part"
        self.requests = []
        self.events = []
        self.gate = None
        self.failures = set()
        self.ignore = False
        self.bad_range = False
        self.corrupt = False
        for p in (
            patch.object(ib, "BLOCK", 32),
            patch.object(ib, "environment", return_value=""),
            patch("imagebuilder.urllib.request.build_opener", return_value=self),
            patch("imagebuilder.time.sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def open(self, request, timeout):
        name = request.full_url.removeprefix(ROOT)
        if name == "sha256sums":
            return Response(f"{HASH} *{NAME}\n".encode())
        if name == "profiles.json":
            return Response(
                json.dumps(
                    {
                        "target": REQ["target"],
                        "version_number": REQ["version"],
                        "profiles": {REQ["profile"]: {}},
                    }
                ).encode()
            )
        self.assertEqual(name, NAME)
        header = request.get_header("Range")
        self.requests.append(header)
        data = bytes(reversed(RAW)) if self.corrupt else RAW
        if not header or self.ignore:
            return Response(data)
        start, stop = re.fullmatch(r"bytes=(\d+)-(\d*)", header).groups()
        first, last = int(start), int(stop) if stop else len(data) - 1
        if last:
            if self.bad_range:
                return Response(data[:1], f"bytes 0-0/{len(data)}")
            if self.gate and first % ib.BLOCK == 0:
                self.gate.wait(5)
        return Response(
            data[first : last + 1],
            f"bytes {first}-{last}/{len(data)}",
            fail=first in self.failures,
        )

    def report(self, message="", progress=None):
        if progress:
            self.events.append(progress)

    def submit(self):
        self.builder.submit("preload", REQ)
        job = self.builder.todo.get_nowait()
        self.builder.process(job)
        return job

    def test_four_threads_resume_only_failed_block(self):
        self.gate = threading.Barrier(4)
        self.failures.add(32)
        digest = ib.fetch(ROOT + NAME, 2048, self.file, self.report)
        self.assertEqual(digest, HASH)
        self.assertIn("bytes=39-63", self.requests)
        self.assertEqual(self.requests.count("bytes=0-31"), 1)
        self.assertEqual(self.file.read_bytes(), RAW)
        self.assertTrue(any(p.get("threads") == 4 for p in self.events))
        self.assertEqual(self.events[-1]["received"], len(RAW))
        self.assertTrue(all(p["received"] <= len(RAW) for p in self.events))

    def test_persistent_fragments_and_log(self):
        self.failures = {0, 7, 14}
        job = self.submit()
        self.assertEqual(job["state"], "failed")
        self.assertIn("读取数据超时", job["error"])
        self.assertEqual(job["progress"]["phase"], "paused")
        self.assertEqual(job["progress"]["total"], len(RAW))
        self.assertGreaterEqual(job["progress"]["received"], 21)
        log = self.builder.logs(job["id"])["text"]
        for part in ["sha256sums", "profiles.json", "4 线程", "已保留", NAME]:
            self.assertIn(part, log)
        self.requests.clear()
        self.failures.clear()
        self.builder = worker.Builder(self.root)
        self.assertEqual(self.builder.logs(job["id"])["text"], log)
        with patch.object(ib, "RETRY_BLOCK", 8):
            retry = self.submit()
        self.assertEqual(retry["state"], "done", retry.get("error"))
        self.assertIn("bytes=21-28", self.requests)
        self.assertIn("bytes=29-31", self.requests)
        self.assertNotIn("bytes=0-31", self.requests)
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertTrue(self.builder.status()["caches"][0]["ready"])
        self.assertNotIn("text", self.builder.status()["jobs"][0])
        self.builder.remove(job["id"])
        self.assertFalse((self.builder.records / (job["id"] + ".log")).exists())
        with self.assertRaises(ValueError):
            self.builder.logs("../outside")

    def test_ignored_or_incorrect_ranges_fall_back(self):
        for self.ignore, self.bad_range in [(True, False), (False, True)]:
            self.requests.clear()
            self.file.write_bytes(RAW[:3])
            self.assertEqual(ib.fetch(ROOT + NAME, 2048, self.file), HASH)
            self.assertEqual(self.file.read_bytes(), RAW)
            self.assertTrue(None in self.requests or "bytes=3-" in self.requests)

    def test_bad_hash_never_published(self):
        self.corrupt = True
        job = self.submit()
        self.assertEqual(job["state"], "failed")
        self.assertIn("SHA-256", job["error"])
        self.assertFalse(any(self.root.rglob("*.part")))
        self.assertFalse(self.builder.status()["caches"][0]["ready"])

    def test_cached_build_and_legacy_record(self):
        first = self.submit()
        self.assertEqual(first["state"], "done")
        self.requests.clear()
        second = self.submit()
        self.assertEqual(second["state"], "done")
        self.assertEqual(self.requests, [])
        self.assertIn("复用已校验", self.builder.logs(second["id"])["text"])
        (self.builder.records / (first["id"] + ".log")).unlink()
        self.assertIn("旧版", self.builder.logs(first["id"])["text"])

    def test_single_download_resumes_and_checks_length(self):
        with patch.object(
            self,
            "open",
            side_effect=[
                Response(RAW, fail=True),
                Response(RAW[7:], f"bytes 7-{len(RAW) - 1}/{len(RAW)}"),
            ],
        ) as get:
            self.assertEqual(
                ib.fetch_one(ROOT + NAME, 2048, self.file, self.report), HASH
            )
            self.assertEqual(get.call_args.args[0].get_header("Range"), "bytes=7-")
        truncated = Response(RAW[:8])
        truncated.headers["Content-Length"] = str(len(RAW))
        with (
            patch.object(self, "open", return_value=truncated),
            self.assertRaisesRegex(ValueError, "文件不完整"),
        ):
            ib.receive(
                truncated,
                2048,
                None,
                {"received": 0, "name": NAME},
                float("inf"),
                self.report,
                None,
            )

    def test_errors_and_unknown_length(self):
        for err, expected, count in [
            (socket.gaierror(-3, "DNS error"), "DNS", 3),
            (ssl.SSLCertVerificationError(), "TLS", 1),
            (TimeoutError(), "连接或等待响应超时", 3),
            (urllib.error.HTTPError(ROOT, 404, "missing", {}, None), "HTTP 404", 1),
            (urllib.error.HTTPError(ROOT, 503, "busy", {}, None), "HTTP 503", 3),
        ]:
            with (
                patch.object(self, "open", side_effect=err) as mock,
                self.assertRaisesRegex(ValueError, "sha256sums.*" + expected),
            ):
                ib.fetch(ROOT + "sha256sums", 200)
            self.assertEqual(mock.call_count, count)
        response = Response(RAW)
        response.headers.clear()
        with patch.object(self, "open", return_value=response):
            self.assertEqual(
                ib.fetch(ROOT + "profiles.json", 2048, report=self.report), RAW
            )
        self.assertIsNone(self.events[1]["total"])

    def test_logs_bounded_and_redacted(self):
        job = self.submit()
        self.builder.log(job, "x" * (worker.LOG_LIMIT * 3))
        self.builder.log(
            job, "https://admin:secret@example.test/path?key=secret\npassword=secret"
        )
        content = self.builder.logs(job["id"])["text"]
        self.assertNotIn("secret", content)
        self.assertLessEqual(len(content), worker.LOG_LIMIT)
        self.assertIn("example.test", content)

    def test_stale_parts_cleaned_on_prefix_resume(self):
        self.file.write_bytes(RAW[:10])
        parts = self.file.with_suffix(".parts")
        parts.mkdir()
        stale = parts / "0.part"
        stale.write_bytes(b"stale-data")
        digest = ib.parallel_download(ROOT + NAME, self.file, len(RAW), self.report)
        self.assertFalse(stale.exists())
        self.assertEqual(self.file.read_bytes(), RAW)
        self.assertEqual(digest, HASH)
