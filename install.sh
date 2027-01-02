#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if ((EUID != 0)); then
  echo '请用 sudo bash 或 root 运行安装程序。' >&2
  exit 1
fi
if [[ ! -d /run/systemd/system ]] || ! command -v python3 > /dev/null; then
  echo '需要 systemd 和 Python 3.9+。' >&2
  exit 1
fi
if (($# == 0)); then
  if [[ -z "${BASH_SOURCE[0]:-}" ]]; then
    echo '请指定 GitHub 用户名/仓库名 和分支。' >&2
    exit 1
  fi
  cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
  exec python3 -I manage.py install
fi
exec python3 -I - "$@" << 'PY'
import io, pathlib, re, subprocess, sys, tarfile, tempfile, urllib.request
repo = sys.argv[1]
ref = sys.argv[2] if len(sys.argv)>2 else "main"
if (len(sys.argv)>3 or not re.fullmatch(r"[A-Za-z0-9][\w.-]*/[A-Za-z0-9_][\w.-]*",repo,re.ASCII)
        or not re.fullmatch(r"[\w][\w.-]*",ref,re.ASCII) or ".." in repo+ref):
    sys.exit("用法：bash install.sh OWNER/REPO [main 或标签或提交 SHA]")
url = f"https://codeload.github.com/{repo}/tar.gz/{ref}"
print("正在获取", url, flush=True)
limit = 16*1024*1024
with urllib.request.urlopen(url,timeout=60) as src:
    data = src.read(limit+1)
if len(data)>limit:
    sys.exit("仓库包超过 16 MiB，请下载源码后运行 bash install.sh")
with tempfile.TemporaryDirectory(prefix="w-ui-") as tmp:
    base=pathlib.Path(tmp)
    files={"server.py","login.html","manage.py","w-ui.service","install.sh",
           "imagebuilder.py","worker.py","w-ui-builder.service",
           "site/index.html","site/app.mjs","site/panel.mjs","site/core.mjs","site/icons.mjs",
           "site/style.css","site/device.svg","site/logo.svg"}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for item in archive:
            name=item.name.partition("/")[2]
            if name not in files or not item.isfile() or item.size>2*1024*1024:
                continue
            f=base/name
            f.parent.mkdir(exist_ok=True)
            f.write_bytes(archive.extractfile(item).read())
            files.remove(name)
    if files:
        sys.exit("下载不完整，缺少 "+", ".join(sorted(files)))
    subprocess.run([sys.executable,"-I",str(base/"manage.py"),"install",repo,ref],check=True)
PY
