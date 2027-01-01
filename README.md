# w-ui 1.1.0

个人使用的 OpenWrt / ImmortalWrt 固件工作台。按官方目录搜索机型，选择软件包和启动配置，查看公共构建队列并下载镜像。提供中文界面、深浅主题和移动端布局。

![工作台预览](docs/preview.png)

## 在本机试用

需要 Python 3.9 或以上版本。Windows 双击 **本地预览.cmd**，其他系统在仓库根目录执行以下命令。

```sh
python3 server.py --preview
```

打开 [本地面板](http://127.0.0.1:8877)，使用终端里的 `admin` 和临时密码登录。关闭终端即停止服务。可追加 `--host 本机IP --port 8878` 指定监听网卡和端口。预览凭据每次启动都会变化。

## 一键部署

适用于运行 systemd 247+ 的 Linux，例如 Debian 12/13、Ubuntu 22.04/24.04。服务器需要 Bash、Python 3.9+ 和可用的监听端口。在线安装还需要 curl、有效 CA 证书和 GitHub 访问能力。程序只用 Python 标准库，不需要 Docker、Node、数据库或本地 ImageBuilder。

### 从旧版升级

仓库发布标签 `v1.1.0` 后，已安装用户执行以下命令。旧版直接执行 `w-ui upgrade` 会继续获取原先固定的版本，请明确传入新标签。

```bash
sudo w-ui upgrade cnet999/w-ui v1.1.0
```

若只推送了 main 分支，请确认分支已包含新版，然后使用 `sudo w-ui upgrade cnet999/w-ui main`。升级保留管理员密码，重启时旧登录会话失效。升级后重新加载登录页再登录。

### 一键部署命令（推荐）

在 Linux 服务器上直接复制以下任意一行命令执行即可完成安装（默认锁定 `v1.1.0` 发布版本，也可以跟随 `main` 分支）：

**安装稳定版 `v1.1.0`：**

```bash
curl -fsSL https://raw.githubusercontent.com/cnet999/w-ui/v1.1.0/install.sh | sudo bash -s -- cnet999/w-ui v1.1.0
```

**安装最新 `main` 分支：**

```bash
curl -fsSL https://raw.githubusercontent.com/cnet999/w-ui/main/install.sh | sudo bash -s -- cnet999/w-ui main
```

直接使用 root 用户时可去掉 `sudo`。如需自定义仓库或版本（标签 / 分支 / 完整提交 SHA），可使用：

```bash
REPO=cnet999/w-ui; REF=v1.1.0; curl -fsSL "https://raw.githubusercontent.com/$REPO/$REF/install.sh" | sudo bash -s -- "$REPO" "$REF"
```

线上安装仅从指定仓库的压缩包中读取运行所需文件，上限 16 MiB。分支、标签请使用不包含斜杠的名称。你也可以在 **Actions → 检查与部署命令 → 成功运行的摘要** 复制对应提交的安装命令。

### 私有仓库或本地压缩包

使用服务器已有的仓库授权克隆私有仓库，或上传源码压缩包并解压。进入包含 `install.sh` 的目录，执行一次即可。

```bash
sudo bash install.sh
```

首次成功安装会显示随机生成的管理员密码。终端不会再次显示原密码，遗失后可运行 `sudo w-ui reset`。升级时保持原登录配置，服务重启后需要重新登录。安装流程遇到同名目录或端口占用会停止。新版本健康检查失败会尝试恢复先前版本。

### 访问面板

浏览器登录不限制域名、IP、协议或外部端口。后端监听 IP 与端口可以自己设置，与 Lucky 的外部域名、端口相互独立。

执行 `sudo w-ui`，选择 **6 修改监听地址和端口**，也可直接执行下列命令之一。设置会写入 `/etc/w-ui/listen.env`。请填写服务器实际拥有的 IP，端口范围 1 至 65535。切换后服务会重启，健康检查失败时尝试恢复原设置。

```bash
sudo w-ui listen                         # 查看当前设置
sudo w-ui listen 192.168.1.10 8877       # 示例，替换成服务器实际网卡 IP
sudo w-ui listen 0.0.0.0 8877            # 监听全部 IPv4 网卡
sudo w-ui listen :: 8877                 # IPv6 通配地址
sudo w-ui listen 127.0.0.1 8877          # 仅本机访问
```

首次安装默认使用 `127.0.0.1:8877`，也可以通过环境变量自己指定，例如 `sudo env WUI_HOST=192.168.1.10 WUI_PORT=8877 bash install.sh`。从 v1.0.0 升级时保留原默认值，后续升级沿用自己的设置。监听全部网卡可能使后端 HTTP 端口被外部直接访问，建议通过防火墙仅允许可信来源连接。

如果选择 SSH 转发，在自己的电脑上执行下列命令，将端口、用户和主机替换成实际值。

```sh
ssh -N -L 127.0.0.1:8877:127.0.0.1:8877 -p 22 user@server
```

保持该窗口开启，浏览器访问 [http://127.0.0.1:8877](http://127.0.0.1:8877)。服务器端不需要新增公网端口，安装器不会修改原有网站、防火墙或 SSH 配置。

### Lucky 反向代理

v1.1.0 不设登录域名、IP 和前端端口白名单。浏览器可以通过自定义域名、IP 和非标准端口登录。更换外部域名或端口时，只需调整 Lucky 对应的规则与证书。

- 在 Lucky 的 Web 服务中添加反向代理子规则，前端域名只填域名，监听端口由 Lucky 配置。建议使用 HTTPS，确保证书覆盖该域名。
- 将整个域名的根路径 `/` 转发到 `http://可达的服务器IP:实际监听端口`。同机同网络空间可直接使用回环地址。Lucky 在另一台主机或容器中时，请选择可达的内网 IP 并配置相应监听。不要把 `0.0.0.0` 当作代理目标。
- 支持保留原始 Host 或将 Host 改写为上游地址。不需要手动伪造 Origin、Referer 或 Cookie。HTTPS 入口建议由 Lucky 设置 `X-Forwarded-Proto: https`。
- 请关闭登录页和面板的代理缓存，保留 Cookie、Set-Cookie、POST 表单及相对重定向。表单令牌与当前浏览器绑定，30 分钟后过期。提示过期时请重新加载页面。
- 外部登录地址与后端监听地址独立。升级不会主动改变监听范围，也不会修改 Lucky。对外提供管理面板时，请使用 HTTPS 和强密码。
- 排查 403 时，可先在服务器执行 `curl -sSI http://127.0.0.1:8877/ -H 'Host: panel.example.org:8888'`（按实际监听设置替换 IP 和端口），预期为 HTTP 200 和 `Server: w-ui/1.1.0`。如果代理仍返回其他页面，请核对规则、端口、访问控制、证书与代理日志。

## 使用

1. 选择 OpenWrt 或 ImmortalWrt 和版本，打开“设备型号”。输入型号、别名、硬件版本或设备 ID，也可以按目标平台筛选。设备目录由官方动态提供，数量随版本变化。务必核对准确的硬件修订、闪存布局及安装方式。
2. **下载官方原版** 直接使用该型号的官方预编译镜像，忽略表单中的定制选项。可查看或复制官方返回的 SHA-256。
3. **开始构建** 会先显示完整请求。默认保留设备基础包与驱动，缺少 LuCI 时预选 LuCI，可在选装列表中移除。软件包列表按设备架构读取，索引缺失时可以手动添加官方包名。文件系统、根分区大小、主机名和 LAN 地址都是可选项。体积、依赖和设备兼容性最终由官方构建服务判断。没有开放任意第三方软件源。
4. **构建记录** 收到任务标识后定时查询进度，刷新页面可继续。最多保存 30 条本机记录，移除记录不会撤销公共服务的任务。在“构建参数”中可保存官方任务状态链接，换浏览器后通过“找回任务”粘贴该链接继续查询。恢复时不会重新提交构建。官方缓存可能过期，完成后请及时下载并校验文件。不要把不同机型、启动模式或安装用途的镜像混用。
5. **本地配置** 可选生成路由器管理员密码和 PPPoE 设置脚本。脚本在浏览器内生成，需在刷机后自行检查并在路由器上执行。它不会直接修改固件镜像。下载文件含明文凭据，使用后请删除，切勿提交到仓库。

### 数据流

- 浏览器直连 [OpenWrt 构建服务](https://sysupgrade.openwrt.org/docs) 或 [ImmortalWrt 构建服务](https://sysupgrade.immortalwrt.org/docs)。本机网络需要能访问对应的 sysupgrade 和 downloads 域名。
- 系统通过 `/api/v1/overview` 读取版本和服务限制，再从所选版本的 `.overview.json` 和目标平台的 `profiles.json` 读取设备、镜像及基础包。检索使用目标平台和设备 ID 的组合，兼容多型号别名。
- 请求经 `POST /api/v1/build` 提交，按 `GET /api/v1/build/{request_hash}` 查询。公共服务可能排队、限制请求、拒绝缺包组合或暂时不可用。提交前请检查参数。主机名、LAN 地址会发送给构建服务，密码和拨号凭据只用于本地脚本。
- 服务器只管理登录和页面。主题、请求参数和下载记录保存在当前浏览器的本地存储，退出登录不会删除记录。请在个人设备使用，切换电脑或浏览器不会同步。
- `site/` 是可单独托管的静态页面。直接托管该目录不会启用管理员登录。需要登录请使用上面的一键部署方式。

## 管理

```bash
sudo w-ui                      # 交互菜单
sudo w-ui status               # 服务状态
sudo w-ui listen               # 显示当前监听 IP 和端口
sudo w-ui restart              # 重启
sudo w-ui reset                # 重置登录密码
sudo w-ui upgrade              # 按在线安装时的仓库和版本重新获取
sudo w-ui upgrade cnet999/w-ui main
sudo w-ui uninstall            # 输入 DELETE 确认后移除程序及登录配置
sudo journalctl -u w-ui -n 50 --no-pager
```

如果安装时固定了提交 SHA，升级时需要指定新版本或分支。私有仓库和本地安装请在更新后的源码目录重新执行 `sudo bash install.sh`。

运行文件位于 `/opt/w-ui`，密码校验数据位于 `/etc/w-ui/login`，systemd 使用 `w-ui.service`。机器上不存储固件、路由器密码或构建记录。卸载面板不影响浏览器已下载的内容。

## 测试

```sh
node --test tests/core.test.mjs
python3 -m unittest discover -s tests -v
bash -n install.sh
```

可选的浏览器检查依赖本机安装的 Edge 和 `playwright-core`，在项目目录执行 `npm install --no-save --no-package-lock playwright-core`，然后运行 `node tests/browser.cjs`。可用环境变量 `CHANNEL=chrome` 指定 Chrome，或 `PYTHON=python3` 指定 Python。测试会读取在线目录并拦截构建请求，不占用官方构建队列。

反向代理回归可以运行 `node tests/proxy.cjs`。测试在本机拦截浏览器请求，模拟保留或改写 Host、不同前端端口和缺少协议头时的登录与退出。
