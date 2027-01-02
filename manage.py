#!/usr/bin/python3 -I
"""Install and manage the w-ui service on systemd Linux."""

import json
import os
import platform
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
from server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    SITE,
    VERSION,
    address,
    endpoint,
    fresh_login,
)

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
    "worker.py",
    "imagebuilder.py",
    "w-ui-builder.service",
    "manage.py",
    "login.html",
    "w-ui.service",
    "install.sh",
    *("site/" + f for f in SITE),
]


def builder_unit():
    return UNIT.with_name("w-ui-builder.service")


def dependencies():
    if platform.machine() not in ("x86_64", "amd64"):
        print("本机不支持官方 Linux x86_64 ImageBuilder，仍可使用官方构建。")
        return
    packages = [
        "ca-certificates",
        "make",
        "gawk",
        "perl",
        "rsync",
        "unzip",
        "file",
        "zstd",
        "xz-utils",
        "bzip2",
        "tar",
        "patch",
        "wget",
        "curl",
        "gzip",
        "coreutils",
        "findutils",
        "diffutils",
        "util-linux",
        "debianutils",
        "libstdc++6",
        "python3",
        "python3-setuptools",
        "openssl",
        "libtinfo6",
    ]
    if not shutil.which("apt-get"):
        print("请用系统包管理器安装等价的构建依赖：", " ".join(packages))
        return

    def apt(*args):
        return (
            subprocess.run(
                ["apt-get", *args],
                check=False,
                env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
                stdin=subprocess.DEVNULL,
            ).returncode
            == 0
        )

    if not apt("update") or not apt(
        "install", "--no-install-recommends", "-y", *packages
    ):
        print(
            "构建依赖未装齐，面板仍可使用。请检查软件源后执行 sudo w-ui deps。",
            file=sys.stderr,
        )


def ensure_ipc_group():
    if sys.platform != "linux" or os.geteuid() != 0:
        return
    groupadd = shutil.which("groupadd")
    if groupadd:
        subprocess.run([groupadd, "-r", "-f", "w-ui-ipc"], check=False)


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


def read_listener():
    path = CONF / "listen.env"
    values = {}
    if path.exists():
        for line in path.read_text(encoding="ascii").splitlines():
            key, sep, value = line.partition("=")
            if sep and key in ("WUI_HOST", "WUI_PORT"):
                values[key] = value
    return endpoint(
        values.get("WUI_HOST", DEFAULT_HOST), values.get("WUI_PORT", DEFAULT_PORT)
    )


def save_listener(host, port):
    host, port = endpoint(host, port)
    atomic(CONF / "listen.env", f"WUI_HOST={host}\nWUI_PORT={port}\n".encode(), 0o600)


def builder_ready():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        s.connect("/run/w-ui-builder/control")
        s.sendall(b'{"action":"ping","data":{}}\n')
        with s.makefile("rb") as f:
            try:
                return json.loads(f.readline(128)) == {"ok": True}
            except ValueError:
                return False


def wait_ready(check_builder=False):
    host, port = read_listener()
    probe_host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    url = f"http://{address(probe_host, port)}/"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(24):
        try:
            with opener.open(url, timeout=2) as response:
                if (
                    b'action="/login"' in response.read()
                    and run(
                        "is-active", "--quiet", "w-ui.service", check=False
                    ).returncode
                    == 0
                    and (not check_builder or builder_ready())
                ):
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("服务健康检查失败，请检查 journalctl -u w-ui -u w-ui-builder")


def listen(args, interactive=False):
    current = read_listener()
    print("当前监听", address(*current))
    if interactive:
        print("输入本机网卡 IP，0.0.0.0 表示全部 IPv4 网卡，:: 表示 IPv6 通配地址。")
        args = [
            input(f"监听 IP [{current[0]}]：").strip() or current[0],
            input(f"监听端口 [{current[1]}]：").strip() or current[1],
        ]
    if not args:
        return
    if len(args) != 2:
        raise SystemExit("用法：sudo w-ui listen 监听IP 端口")
    requested = endpoint(*args)
    if requested == current:
        return
    if requested[0] in ("0.0.0.0", "::"):
        print("通配地址会在所有对应网卡上提供 HTTP 服务，请检查防火墙和代理设置。")
    save_listener(*requested)
    try:
        run("restart", "w-ui.service")
        wait_ready()
    except BaseException as exc:
        save_listener(*current)
        run("reset-failed", "w-ui.service", check=False)
        run("restart", "w-ui.service")
        wait_ready()
        raise SystemExit(
            f"新地址启动失败，已恢复 {address(*current)}。请检查本机网卡和端口占用。"
        ) from exc
    print("新监听地址", address(*requested))
    print("请在 Lucky 中把后端指向可达的服务器 IP 与该端口。")


def guard(installed):
    for p in (ROOT, CONF, UNIT, builder_unit(), STAMP, LOGIN, CONF / "listen.env"):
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
            and (
                not builder_unit().exists()
                or (
                    (CURRENT / builder_unit().name).is_file()
                    and builder_unit().read_bytes()
                    == (CURRENT / builder_unit().name).read_bytes()
                )
            )
            and UNIT.read_bytes() == (CURRENT / "w-ui.service").read_bytes()
        ):
            raise RuntimeError("现有安装不匹配，已停止操作")
    else:
        for p in (ROOT, CONF, UNIT, builder_unit(), CLI):
            if os.path.lexists(p):
                raise RuntimeError(f"路径已被占用，请检查 {p}")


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
    if updating:
        host, port = read_listener()
    else:
        host, port = endpoint(
            os.environ.get("WUI_HOST", DEFAULT_HOST),
            os.environ.get("WUI_PORT", DEFAULT_PORT),
        )
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
            probe.listen(1)
    old = CURRENT.resolve() if updating else None
    if not updating:
        ROOT.mkdir(parents=True, mode=0o755)
        os.chmod(ROOT, 0o755)
    stage = Path(tempfile.mkdtemp(prefix="release-", dir=ROOT))
    switched = False
    previous_builder = builder_unit().read_bytes() if builder_unit().is_file() else None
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
            save_listener(host, port)
            pw, key = fresh_login()
            atomic(LOGIN, key, 0o600)
            STAMP.write_text(MARKER)
            CLI.parent.mkdir(parents=True, exist_ok=True)
            CLI.symlink_to(CURRENT / "manage.py")
        switch(stage)
        switched = True
        ensure_ipc_group()
        atomic(UNIT, (stage / "w-ui.service").read_bytes(), 0o644)
        atomic(builder_unit(), (stage / builder_unit().name).read_bytes(), 0o644)
        run("daemon-reload")
        run("restart", builder_unit().name)
        run("enable", "w-ui.service")
        run("restart", "w-ui.service")
        wait_ready(check_builder=True)
    except BaseException:
        if switched:
            run("stop", builder_unit().name, check=False)
            if previous_builder is not None:
                atomic(builder_unit(), previous_builder, 0o644)
            else:
                builder_unit().unlink(missing_ok=True)
        if old:
            if switched:
                switch(old)
                atomic(UNIT, (old / "w-ui.service").read_bytes(), 0o644)
                run("daemon-reload", check=False)
                if previous_builder is not None:
                    run("restart", builder_unit().name, check=False)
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
            (CONF / "listen.env").unlink(missing_ok=True)
            STAMP.unlink(missing_ok=True)
            if CONF.is_dir():
                CONF.rmdir()
        shutil.rmtree(stage)
        if not old:
            ROOT.rmdir()
        raise
    if old:
        shutil.rmtree(old)
    print(f"w-ui {VERSION} 已就绪，当前监听", address(host, port))
    if not updating:
        show_login(pw)
    print("管理命令：sudo w-ui，选择 6 可修改监听地址和端口")


def uninstall():
    if input("删除 w-ui 程序、服务和登录配置？输入 DELETE 确认：") != "DELETE":
        return
    current = CURRENT.resolve()
    run("disable", "--now", "w-ui.service")
    run("stop", builder_unit().name, check=False)
    run("clean", "--what=state", "w-ui.service", check=False)
    UNIT.unlink()
    builder_unit().unlink(missing_ok=True)
    run("daemon-reload")
    CLI.unlink()
    CURRENT.unlink()
    shutil.rmtree(current)
    STAMP.unlink()
    LOGIN.unlink()
    (CONF / "listen.env").unlink(missing_ok=True)
    for p in (ROOT, CONF):
        try:
            p.rmdir()
        except OSError:
            print("保留包含其他文件的目录", p)
    print(
        "w-ui 已卸载。构建记录、固件及缓存保留在 /var/lib/w-ui-builder，重装后可管理。"
    )


def main(args):
    if sys.platform != "linux" or os.geteuid() != 0 or sys.version_info < (3, 9):
        raise SystemExit("请在 Linux 上使用 root 和 Python 3.9+")
    if not Path("/run/systemd/system").is_dir():
        raise SystemExit("需要 systemd")
    if args and args[0] == "install":
        # v1.0/1.1 extract a fixed subset. Re-run the downloaded installer once
        # to fetch the entire runtime before touching the running installation.
        if len(args) == 3 and not (HERE / "worker.py").is_file():
            if os.environ.get("WUI_RELOAD_INSTALLER"):
                sys.exit("升级包不完整，原有服务保持不变")
            os.execve(
                "/bin/bash",
                ["bash", str(HERE / "install.sh"), *args[1:]],
                {**os.environ, "WUI_RELOAD_INSTALLER": "1"},
            )
        if os.environ.get("WUI_SKIP_DEPS") != "1" and not builder_unit().exists():
            dependencies()
        install(args[1:])
        return
    guard(True)
    if not args:
        print(f"w-ui {VERSION}  当前监听", address(*read_listener()))
        print(
            "1 状态   2 重启   3 升级   4 重置密码   5 卸载   6 修改监听地址和端口   7 安装构建依赖   0 退出"
        )
        cmd = {
            "1": "status",
            "2": "restart",
            "3": "upgrade",
            "4": "reset",
            "5": "uninstall",
            "6": "listen",
            "7": "deps",
        }.get(input("请选择："))
        if not cmd:
            return
    else:
        cmd = args[0]
    if cmd == "deps":
        dependencies()
    elif cmd == "listen":
        listen(args[1:], interactive=not args)
    elif cmd in ("status", "start", "stop", "restart"):
        if cmd == "status":
            print("当前监听", address(*read_listener()), flush=True)
        units = ["w-ui.service"]
        if cmd in ("status", "stop", "start"):
            units.append(builder_unit().name)
        sys.exit(run("--no-pager", cmd, *units, check=False).returncode)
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
            "w-ui deps | status | start | stop | restart | listen [IP PORT] | upgrade [OWNER/REPO ref] | reset | uninstall"
        )


if __name__ == "__main__":
    os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    try:
        main(sys.argv[1:])
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
