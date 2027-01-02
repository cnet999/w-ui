"""Build a single job with verified upstream ImageBuilder files. No shell input from the web."""

import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MIB = 1024**2
RESERVE = 512 * MIB
ALLOWED = {
    "os": r"openwrt|immortalwrt",
    "version": r"SNAPSHOT|\d{2}\.\d{2}(?:\.\d+(?:-rc\d+)?|-rc\d+|-SNAPSHOT)",
    "target": r"[a-z0-9_][a-z0-9_-]{0,47}/[a-z0-9_][a-z0-9_-]{0,47}",
    "profile": r"[a-zA-Z0-9_][a-zA-Z0-9_.,+-]{0,159}",
    "filesystem": r"ext4|squashfs|ubifs|jffs2|jffs2-nand|erofs|targz|cpiogz|",
    "host": r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?|",
    "ip": r"[0-9.]{0,15}",
}
FILENAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.,+-]{0,239}")


def validate(data):
    if not isinstance(data, dict) or set(data) - set(ALLOWED) - {"size", "packages"}:
        raise ValueError("构建参数无效")
    req = {}
    for key, pattern in ALLOWED.items():
        value = data.get(key, "")
        if not isinstance(value, str) or not re.fullmatch(pattern, value, re.ASCII):
            raise ValueError("无效的构建参数：" + key)
        req[key] = value
    if req["ip"]:
        try:
            addr = ipaddress.IPv4Address(req["ip"])
            if not any(
                addr in ipaddress.ip_network(n)
                for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
            ) or addr.packed[-1] in (0, 255):
                raise ValueError
        except ValueError:
            raise ValueError("请输入有效的内网 LAN 地址") from None
    size = data.get("size", 0)
    if type(size) is not int or not 0 <= size <= 4096:
        raise ValueError("自定义根分区须为 1 至 4096 MB")
    pkgs = data.get("packages", [])
    if (
        not isinstance(pkgs, list)
        or len(pkgs) > 512
        or any(
            not isinstance(p, str)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.,+-]{0,127}", p)
            for p in pkgs
        )
    ):
        raise ValueError("软件包名称无效或数量超过 512 个")
    return dict(req, size=size, packages=sorted(set(pkgs)))


def cache_key(req):
    return "-".join((req["os"], req["version"], req["target"].replace("/", "-")))


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(MIB), b""):
            h.update(block)
    return h.hexdigest()


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def space(path, needed=0):
    if shutil.disk_usage(path).free < RESERVE + needed:
        raise ValueError("可用空间不足。请手动清理缓存或旧固件后重试，已有固件会保留。")


def environment():
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "amd64"):
        return "官方 ImageBuilder 需要 x86_64 Linux 服务器"
    missing = [
        x
        for x in (
            "make",
            "tar",
            "zstd",
            "xz",
            "gawk",
            "bash",
            "perl",
            "rsync",
            "unzip",
            "file",
            "patch",
            "which",
            "bzip2",
            "wget",
        )
        if not shutil.which(x)
    ]
    if missing:
        return "缺少 " + ", ".join(missing) + "，请在服务器运行 sudo w-ui deps"
    return ""


class HTTPSOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError("官方源返回了非 HTTPS 跳转")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, limit, output=None):
    opener = urllib.request.build_opener(HTTPSOnly)
    start = time.monotonic()
    try:
        with opener.open(url, timeout=45) as f:
            if output is None:
                data = f.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("官方索引超出大小限制")
                return data
            digest = hashlib.sha256()
            with output.open("wb") as out:
                for chunk in iter(lambda: f.read(MIB), b""):
                    if (
                        out.tell() + len(chunk) > limit
                        or time.monotonic() - start > 900
                    ):
                        raise ValueError("工具包过大或下载超时")
                    space(output.parent, len(chunk))
                    digest.update(chunk)
                    out.write(chunk)
            return digest.hexdigest()
    except urllib.error.HTTPError as exc:
        raise ValueError(
            f"官方源 HTTP {exc.code}，无法下载 {url.rsplit('/', 1)[-1]}"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise ValueError("连接官方下载源失败，请检查服务器网络、DNS 和证书") from exc


def prepare(req, folder, stage):
    folder.mkdir(parents=True, exist_ok=True)
    version = req["version"]
    osname = req["os"]
    target = req["target"]
    branch = "snapshots" if version == "SNAPSHOT" else "releases/" + version
    root = f"https://downloads.{osname}.org/{branch}/targets/{target}/"
    meta = folder / "source.json"
    stage("检查官方构建工具与机型")
    # Snapshots are mutable. Never reuse their archive without checking the new digest.
    source = read(meta) if meta.is_file() and "SNAPSHOT" not in version else None
    if not source:
        sums = {}
        for line in fetch(root + "sha256sums", 8 * MIB).decode("utf8").splitlines():
            match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(?:\./)?([^\s/]+)", line)
            if match:
                sums[match[2]] = match[1].lower()
        filenames = [
            f
            for f in sums
            if re.fullmatch(
                osname
                + r"-imagebuilder-[A-Za-z0-9_.+-]+\.Linux-x86_64\.tar\.(?:zst|xz|gz)",
                f,
            )
        ]
        if len(filenames) != 1:
            raise ValueError("这个版本和平台没有可核验的 x86_64 Linux ImageBuilder")
        filename = filenames[0]
        raw = fetch(root + "profiles.json", 24 * MIB)
        if (
            "profiles.json" in sums
            and hashlib.sha256(raw).hexdigest() != sums["profiles.json"]
        ):
            raise ValueError("官方设备索引校验失败，请稍后重试")
        doc = json.loads(raw)
        if doc.get("target") != target or (
            "SNAPSHOT" not in version and doc.get("version_number") != version
        ):
            raise ValueError("官方设备索引与所选平台或版本不符")
        source = {
            "name": filename,
            "hash": sums[filename],
            "os": osname,
            "version": version,
            "target": target,
            "profiles": {
                name: [
                    img["name"] for img in profile.get("images", []) if "name" in img
                ]
                for name, profile in doc["profiles"].items()
            },
        }
    if req["profile"] not in source["profiles"]:
        raise ValueError("此版本的设备索引不包含所选机型")
    if not FILENAME.fullmatch(source["name"]) or any(
        source[k] != req[k] for k in ("os", "version", "target")
    ):
        raise ValueError("缓存标识不匹配，请清理此平台缓存")
    archive = folder / source["name"]
    if not archive.is_file() or sha256(archive) != source["hash"]:
        stage("下载并校验 ImageBuilder")
        tmp = folder / "download.part"
        try:
            if fetch(root + source["name"], 1024 * MIB, tmp) != source["hash"]:
                raise ValueError("ImageBuilder SHA-256 校验失败，已阻止解包")
            tmp.replace(archive)
        finally:
            tmp.unlink(missing_ok=True)
    else:
        stage("复用已校验的 ImageBuilder")
    save(meta, source)
    return archive, source["profiles"][req["profile"]]


def execute(args, cwd, limit, log):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "LANG": "C",
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    with log.open("wb") as out:
        proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        deadline = time.monotonic() + limit
        try:
            while proc.poll() is None:
                space(cwd)
                if time.monotonic() > deadline:
                    raise ValueError("构建超时，请检查网络或减少软件包")
                time.sleep(0.6)
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
    if proc.returncode:
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - 2400))
            tail = f.read().decode("utf8", "replace")
        raise ValueError("工具执行失败，请核对所选插件、机型与系统依赖。\n" + tail)


def command(req, src, out):
    cmd = ["make", "image", "PROFILE=" + req["profile"], "BIN_DIR=" + str(out)]
    if req["packages"]:
        cmd.append("PACKAGES=" + " ".join(req["packages"]))
    if req["size"]:
        cmd.append("ROOTFS_PARTSIZE=" + str(req["size"]))
    if req["filesystem"]:
        if "ROOTFS_FILESYSTEM" not in (src / "Makefile").read_text(encoding="utf8"):
            raise ValueError("该版本不支持指定文件系统，请选择设备默认")
        cmd.append("ROOTFS_FILESYSTEM=" + req["filesystem"])
    lines = []
    if req["host"]:
        lines.extend(
            [
                "uci set system.@system[0].hostname='" + req["host"] + "'",
                "uci commit system",
            ]
        )
    if req["ip"]:
        lines.extend(
            ["uci set network.lan.ipaddr='" + req["ip"] + "'", "uci commit network"]
        )
    if lines:
        files = src / "wui-files"
        scripts = files / "etc/uci-defaults"
        scripts.mkdir(parents=True)
        script = scripts / "99-w-ui"
        script.write_text(
            "#!/bin/sh\n" + "\n".join(lines) + "\nexit 0\n", encoding="ascii"
        )
        script.chmod(0o755)
        cmd.append("FILES=" + str(files))
    return cmd


def collect(req, out, official):
    images = []
    profiles = out / "profiles.json"
    if profiles.is_file():
        doc = read(profiles)
        if doc.get("target") != req["target"] or req["profile"] not in doc.get(
            "profiles", {}
        ):
            raise ValueError("构建输出中的设备或平台不匹配")
        images = doc["profiles"][req["profile"]].get("images", [])
    if not images:
        images = [{"name": n} for n in official]
    result = []
    for item in images:
        name = item.get("name", "")
        if not FILENAME.fullmatch(name):
            continue
        path = out / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            continue
        digest = sha256(path)
        if item.get("sha256") and digest != item["sha256"]:
            raise ValueError("本地镜像校验失败：" + name)
        result.append(
            {
                "name": name,
                "sha256": digest,
                "size": path.stat().st_size,
                "type": item.get("type", "固件"),
                "filesystem": item.get("filesystem", ""),
            }
        )
    if not result:
        raise ValueError("没有生成匹配的镜像，可能超出设备闪存限制。请减少插件后重试。")
    return result


def build(req, folder, work, destination, stage, preload=False):
    req = validate(req)
    reason = environment()
    if reason:
        raise ValueError(reason)
    space(work, 128 * MIB if preload else (1024 + req["size"]) * MIB)
    archive, official = prepare(req, folder, stage)
    if preload:
        return []
    with tempfile.TemporaryDirectory(dir=work) as staging:
        tmp = Path(staging)
        src = tmp / "builder"
        out = tmp / "output"
        log = tmp / "build.log"
        src.mkdir()
        out.mkdir()
        stage("解包官方构建工具")
        execute(
            ["tar", "--no-same-owner", "--strip-components=1", "-xf", str(archive)],
            src,
            180,
            log,
        )
        # Keep dl outside the workspace. Never run 'make clean' against a shared dl.
        cache = folder / "dl"
        cache.mkdir(exist_ok=True)
        dl = src / "dl"
        if dl.is_symlink():
            dl.unlink()
        elif dl.exists():
            shutil.copytree(dl, cache, dirs_exist_ok=True)
            shutil.rmtree(dl)
        dl.symlink_to(cache, target_is_directory=True)
        stage("安装软件包并生成镜像")
        execute(command(req, src, out), src, 2400, log)
        stage("核对设备并计算 SHA-256")
        images = collect(req, out, official)
        finished = tmp / "finished"
        finished.mkdir()
        for image in images:
            (out / image["name"]).replace(finished / image["name"])
        save(finished / "images.json", images)
        finished.rename(destination)
        return images
