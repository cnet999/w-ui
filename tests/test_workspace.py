"""Reproduce the R5S metadata failure without needing a server or a public build."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import imagebuilder as ib

PROFILE = "friendlyarm_nanopi-r5s"
REQ = {"profile": PROFILE, "size": 0}
MAKE = """.profiles.mk: .targetinfo
\t@$(SCRIPT_DIR)/target-metadata.pl profile_mk $< '$(BOARD)/$(SUBTARGET)' > $@
"""


class Workspace(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.work = Path(root.name) / "state"
        self.other = self.work.parent / "private"
        self.work.mkdir()
        self.other.mkdir()
        self.log = self.work / "build.log"
        self.messages = []
        self.output = "PROFILE_NAMES = DEVICE_other DEVICE_" + PROFILE
        self.unpack = []
        self.deny = False
        for p in [
            patch.object(ib, "PRIVATE_TEMP_DIRS", (self.other,)),
            patch.object(ib, "execute", side_effect=self.execute),
            patch.object(ib, "check_execution"),
            patch.object(ib.os, "access", return_value=True),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def execute(self, args, src, limit, log, report):
        if args[0] == "tar":
            self.unpack.append(src)
            (src / "Makefile").write_text(MAKE)
            (src / "scripts").mkdir()
            (src / "scripts/target-metadata.pl").write_bytes(b"")
            return
        self.assertTrue((src / "tmp").is_dir())
        self.assertEqual(args, ["make", "-s", ".profiles.mk"])
        if self.deny and src.parent.parent == self.work:
            raise ib.ExecutionDenied("target-metadata.pl: Permission denied")
        (src / ".profiles.mk").write_text(self.output)

    def context(self):
        return ib.tool_directory(
            self.work,
            "test.tar",
            REQ,
            self.log,
            self.messages.append,
            self.messages.append,
        )

    def test_noexec_falls_back_before_unpack(self):
        ib.check_execution.side_effect = [ib.ExecutionDenied("noexec"), None]
        with self.context() as src:
            self.assertEqual(src.parent.parent, self.other)
            self.assertEqual(self.unpack, [src])
        self.assertFalse(src.exists())
        log = "\n".join(self.messages)
        self.assertIn("noexec", log)
        self.assertIn("机型清单校验通过", log)

    def test_metadata_denied_reextracts_in_fresh_directory(self):
        self.deny = True
        with self.context() as src:
            self.assertEqual(src.parent.parent, self.other)
            self.assertEqual(len(self.unpack), 2)
            self.assertFalse(self.unpack[0].exists())
        self.assertFalse(src.exists())
        self.assertIn("Permission denied", "\n".join(self.messages))

    def test_all_blocked(self):
        ib.check_execution.side_effect = ib.ExecutionDenied("noexec")
        with self.assertRaisesRegex(ValueError, "挂载选项"), self.context():
            self.fail("must not run make")
        self.assertFalse(self.unpack)
        self.assertFalse(list(self.work.iterdir()))
        self.assertFalse(list(self.other.iterdir()))

    def test_empty_and_missing_profile_are_not_mount_errors(self):
        for self.output, error in [
            ("", "未生成机型清单"),
            ("PROFILE_NAMES = DEVICE_other", "其中没有"),
        ]:
            self.unpack.clear()
            with self.assertRaisesRegex(ValueError, error), self.context():
                self.fail("must not start firmware build")
            self.assertEqual(len(self.unpack), 1)

    def test_later_build_error_does_not_replay(self):
        with self.assertRaises(PermissionError), self.context():
            raise PermissionError("output")
        self.assertEqual(len(self.unpack), 1)

    def test_erofs_falls_back_to_next_directory(self):
        ib.check_execution.side_effect = [OSError(30, "Read-only file system"), None]
        with self.context() as src:
            self.assertEqual(src.parent.parent, self.other)
            self.assertEqual(self.unpack, [src])


class Commands(unittest.TestCase):
    def test_make_permission_denied_precedes_profile_warning(self):
        def launch(*args, **kwargs):
            self.assertEqual(kwargs["env"]["TMPDIR"], str(src / "tmp"))
            kwargs["stdout"].write(
                b"bash: line 1: /var/lib/private/w-ui-builder/work/tmp/builder/scripts/target-metadata.pl: Permission denied\n"
                b'Profile "friendlyarm_nanopi-r5s" does not exist!\n'
            )
            kwargs["stdout"].flush()
            return Mock(returncode=2)

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(ib.subprocess, "Popen", side_effect=launch),
        ):
            src = Path(root)
            with self.assertRaisesRegex(ib.ExecutionDenied, "target-metadata.pl"):
                ib.execute(["make", "-s", ".profiles.mk"], src, 10, src / "build.log")

    def test_mount_flags(self):
        with (
            patch.object(ib.os, "statvfs", create=True, return_value=Mock(f_flag=8)),
            patch.object(ib.os, "ST_NOEXEC", 8, create=True),
            self.assertRaisesRegex(ib.ExecutionDenied, "noexec"),
        ):
            ib.check_execution(Path("unused"))
