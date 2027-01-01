#!/usr/bin/python3 -I
"""Install and manage the single loopback service on systemd Linux."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from server import SITE, fresh_login

ROOT = Path("/opt/w-ui")
CURRENT = ROOT / "current"
CONF = Path("/etc/w-ui")
LOGIN = CONF / "login"
UNIT = Path("/etc/systemd/system/w-ui.service")
CLI = Path("/usr/local/bin/w-ui")
STAMP = ROOT / ".w-ui-personal"
MARKER = "w-ui static 1"
FILES = [
    "server.py",
    "manage.py",
    "login.html",
    "w-ui.service",
    "install.sh",
    *("site/" + f for f in SITE),
]


def run(*args, check=True):
    return subprocess.run(["systemctl", *args], check=check)


def atomic(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    os.chmod(f.name, mode)
    os.replace(f.name, path)


def switch(dst):
    link = ROOT / ".next"
    link.unlink(missing_ok=True)
    link.symlink_to(dst, target_is_directory=True)
    link.replace(CURRENT)


def wait_ready():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(24):
        try:
            with opener.open("http://127.0.0.1:8877/", timeout=2) as response:
                if (
                    b'action="/login"' in response.read()
                    and run(
                        "is-active", "--quiet", "w-ui.service", check=False
                    ).returncode
                    == 0
                ):
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("面板健康检查失败，请检查 journalctl -u w-ui")


def guard(installed):
    for p in (ROOT, CONF, UNIT, STAMP, LOGIN):
        if p.is_symlink():
            raise RuntimeError(f"拒绝覆盖符号链接 {p}")
    if installed:
        if not (
            STAMP.is_file()
            and STAMP.read_text() == MARKER
            and LOGIN.is_file()
            and CURRENT.is_symlink()
            and CURRENT.resolve().parent == ROOT
            and CURRENT.resolve().name.startswith("release-")
            and CLI.is_symlink()
            and os.readlink(CLI) == str(CURRENT / "manage.py")
            and UNIT.is_file()
            and UNIT.read_bytes() == (CURRENT / "w-ui.service").read_bytes()
        ):
            raise RuntimeError("现有安装不匹配，已停止操作")
    else:
        for p in (ROOT, CONF, UNIT, CLI):
            if os.path.lexists(p):
                raise RuntimeError(f"路径已被占用，请检查 {p}")
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", 8877))
            probe.listen(1)


def show_login(pw):
    print("用户名 admin，初始密码仅在此显示一次：", pw)
    print("重置密码请执行 sudo w-ui reset")


def install(source):
    if len(source) not in (0, 2):
        raise ValueError("安装参数不正确")
    for f in FILES:
        if (HERE / f).is_symlink() or not (HERE / f).is_file():
            raise RuntimeError(f"缺少文件 {f}")
    updating = STAMP.is_file()
    guard(updating)
    old = CURRENT.resolve() if updating else None
    if not updating:
        ROOT.mkdir(parents=True, mode=0o755)
        os.chmod(ROOT, 0o755)
    stage = Path(tempfile.mkdtemp(prefix="release-", dir=ROOT))
    switched = False
    try:
        os.chmod(stage, 0o755)
        (stage / "site").mkdir()
        os.chmod(stage / "site", 0o755)
        for f in FILES:
            shutil.copyfile(HERE / f, stage / f)
            os.chmod(stage / f, 0o755 if f in ("manage.py", "install.sh") else 0o644)
        (stage / "origin.json").write_text(json.dumps(source))
        if not updating:
            CONF.mkdir(mode=0o700)
            pw, key = fresh_login()
            atomic(LOGIN, key, 0o600)
            STAMP.write_text(MARKER)
            CLI.parent.mkdir(parents=True, exist_ok=True)
            CLI.symlink_to(CURRENT / "manage.py")
        switch(stage)
        switched = True
        atomic(UNIT, (stage / "w-ui.service").read_bytes(), 0o644)
        run("daemon-reload")
        run("enable", "w-ui.service")
        run("restart", "w-ui.service")
        wait_ready()
    except BaseException:
        if old:
            if switched:
                switch(old)
                atomic(UNIT, (old / "w-ui.service").read_bytes(), 0o644)
                run("daemon-reload", check=False)
                run("restart", "w-ui.service", check=False)
        else:
            if UNIT.exists():
                run("disable", "--now", "w-ui.service", check=False)
                UNIT.unlink()
                run("daemon-reload", check=False)
            if CLI.is_symlink() and os.readlink(CLI) == str(CURRENT / "manage.py"):
                CLI.unlink()
            CURRENT.unlink(missing_ok=True)
            LOGIN.unlink(missing_ok=True)
            STAMP.unlink(missing_ok=True)
            if CONF.is_dir():
                CONF.rmdir()
        shutil.rmtree(stage)
        if not old:
            ROOT.rmdir()
        raise
    if old:
        shutil.rmtree(old)
    print("w-ui 1.0.0 已就绪，仅监听 http://127.0.0.1:8877")
    if not updating:
        show_login(pw)
    print("本地端口转发：ssh -N -L 8877:127.0.0.1:8877 -p SSH端口 用户名@服务器")
    print("管理命令：sudo w-ui")


def uninstall():
    if input("删除 w-ui 程序、服务和登录配置？输入 DELETE 确认：") != "DELETE":
        return
    current = CURRENT.resolve()
    run("disable", "--now", "w-ui.service")
    UNIT.unlink()
    run("daemon-reload")
    CLI.unlink()
    CURRENT.unlink()
    shutil.rmtree(current)
    STAMP.unlink()
    LOGIN.unlink()
    for p in (ROOT, CONF):
        try:
            p.rmdir()
        except OSError:
            print("保留包含其他文件的目录", p)
    print("w-ui 已卸载。浏览器中的构建记录可在本机单独清除。")


def main(args):
    if sys.platform != "linux" or os.geteuid() != 0 or sys.version_info < (3, 9):
        raise SystemExit("请在 Linux 上使用 root 和 Python 3.9+")
    if not Path("/run/systemd/system").is_dir():
        raise SystemExit("需要 systemd")
    if args and args[0] == "install":
        install(args[1:])
        return
    guard(True)
    if not args:
        print("w-ui 1.0.0\n1 状态   2 重启   3 升级   4 重置密码   5 卸载   0 退出")
        cmd = {
            "1": "status",
            "2": "restart",
            "3": "upgrade",
            "4": "reset",
            "5": "uninstall",
        }.get(input("请选择："))
        if not cmd:
            return
    else:
        cmd = args[0]
    if cmd in ("status", "start", "stop", "restart"):
        sys.exit(run("--no-pager", cmd, "w-ui.service", check=False).returncode)
    elif cmd == "upgrade":
        source = args[1:] or json.loads((CURRENT / "origin.json").read_text())
        if not source:
            sys.exit(
                "本地源码安装请在新源码目录运行 sudo bash install.sh，或执行 sudo w-ui upgrade OWNER/REPO main"
            )
        subprocess.run(["/bin/bash", str(CURRENT / "install.sh"), *source], check=True)
    elif cmd == "reset":
        pw, key = fresh_login()
        prev = LOGIN.read_bytes()
        atomic(LOGIN, key, 0o600)
        try:
            run("restart", "w-ui.service")
            wait_ready()
        except BaseException:
            atomic(LOGIN, prev, 0o600)
            run("restart", "w-ui.service", check=False)
            raise
        show_login(pw)
    elif cmd == "uninstall":
        uninstall()
    else:
        sys.exit(
            "w-ui status | start | stop | restart | upgrade [OWNER/REPO ref] | reset | uninstall"
        )


if __name__ == "__main__":
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    main(sys.argv[1:])
