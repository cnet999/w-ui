import { providers, imagePurpose } from "./core.mjs";

function bytes(n) {
  if (!Number.isFinite(n)) return "—";
  for (const unit of ["B", "KiB", "MiB", "GiB", "TiB"]) {
    if (n < 1024 || unit === "TiB")
      return n.toFixed(n >= 100 || unit === "B" ? 0 : 1) + " " + unit;
    n /= 1024;
  }
}
const active = (j) => ["queued", "running"].includes(j.state);
const sizeOf = (j) => j.images.reduce((n, image) => n + image.size, 0);
function label(req) {
  return [providers[req.os], req.version, req.target, req.profile].join(" · ");
}

export function initPanel({
  $,
  all,
  text,
  esc,
  icon,
  toast,
  modal,
  close,
  page,
  localRequest,
  syncOptions,
  restoreOfficial,
  downloadList,
  renderJobs,
  onFeedsUpdated,
}) {
  let session,
    mode = "official",
    view = "custom",
    local = [],
    caches = [],
    serverSettings = {},
    customFeeds = [],
    localPkgs = [],
    issue = "正在连接构建服务…",
    serverTime = 0,
    counter = 0,
    loading = false;
  const error = (id, s) => {
    text(id, s);
    $(id).hidden = !s;
  };
  async function api(name, data) {
    const response = await fetch("./api/" + name, {
      method: data ? "POST" : "GET",
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(24000),
      ...(data
        ? {
            headers: {
              "Content-Type": "application/json",
              "X-WUI-CSRF": session?.csrf || "",
            },
            body: JSON.stringify(data),
          }
        : {}),
    });
    if (response.status === 401) {
      location.reload();
      throw Error("登录已过期");
    }
    const result = await response
      .json()
      .catch(() => ({ error: "面板接口响应异常 · HTTP " + response.status }));
    if (!response.ok || result.error) throw Error(result.error || "请求失败");
    return result;
  }

  function showUser(data) {
    session = data;
    text("identity", data.username);
    if (data.version && $("verTag")) text("verTag", "v" + data.version);
    $("previewNote").hidden = !data.preview;
    $("serverSettingsWrap").hidden = !!data.preview;
    if ($("openFeeds")) $("openFeeds").hidden = !!data.preview;
    if (view !== "settings" || !$("loginName").value)
      $("loginName").value = session.username;
  }
  function bindMirrorPreset(selectId, inputId) {
    const sel = $(selectId),
      inp = $(inputId);
    if (!sel || !inp) return;
    sel.onchange = () => {
      if (sel.value === "__custom__") {
        inp.hidden = false;
        inp.focus();
      } else {
        inp.value = sel.value;
        inp.hidden = true;
      }
    };
  }
  function applyMirrorValue(selectId, inputId, val) {
    const sel = $(selectId),
      inp = $(inputId);
    if (!sel || !inp) return;
    const opts = [...sel.options].map((o) => o.value);
    if (opts.includes(val || "")) {
      sel.value = val || "";
      inp.value = val || "";
      inp.hidden = true;
    } else {
      sel.value = "__custom__";
      inp.value = val || "";
      inp.hidden = false;
    }
  }
  bindMirrorPreset("mirrorOpenwrtPreset", "mirrorOpenwrt");
  bindMirrorPreset("mirrorImmortalwrtPreset", "mirrorImmortalwrt");

  async function loadServerSettings() {
    if (!session || session.preview) return;
    try {
      const cfg = await api("settings");
      if (cfg && !cfg.preview) {
        serverSettings = cfg;
        applyMirrorValue("mirrorOpenwrtPreset", "mirrorOpenwrt", cfg.mirror_openwrt || "");
        applyMirrorValue(
          "mirrorImmortalwrtPreset",
          "mirrorImmortalwrt",
          cfg.mirror_immortalwrt || "",
        );
        $("proxyUrl").value = cfg.proxy || "";
        $("catalogProxy").checked = !!cfg.catalog_proxy;
        $("verifyGpg").checked = !!cfg.verify_gpg;
        $("webhookUrl").value = cfg.webhook_url || "";
        $("keepJobs").value = String(cfg.keep_jobs || 0);
        $("keepDays").value = String(cfg.keep_days || 0);
        $("allowUnsignedFeeds").checked = cfg.allow_unsigned_feeds !== false;
        customFeeds = Array.isArray(cfg.custom_feeds) ? [...cfg.custom_feeds] : [];
        renderCustomFeeds();
      }
    } catch {}
  }

  const FEED_PRESETS = {
    passwall: [
      {
        name: "passwall_packages",
        url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{release}/{arch}/passwall_packages",
        os: "",
        key_url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub",
        enabled: true,
      },
      {
        name: "passwall_luci",
        url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{release}/{arch}/passwall_luci",
        os: "",
        key_url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub",
        enabled: true,
      },
    ],
    passwall2: [
      {
        name: "passwall_packages",
        url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{release}/{arch}/passwall_packages",
        os: "",
        key_url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub",
        enabled: true,
      },
      {
        name: "passwall2",
        url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{release}/{arch}/passwall2",
        os: "",
        key_url: "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub",
        enabled: true,
      },
    ],
    nikki: [
      {
        name: "nikki",
        url: "https://nikkinikki.pages.dev/openwrt-{release}/{arch}/nikki",
        os: "",
        key_url: "",
        enabled: true,
      },
    ],
  };

  async function saveFeedsNow(nextFeeds, allowUnsigned = $("allowUnsignedFeeds").checked) {
    const saved = await api("settings", {
      custom_feeds: nextFeeds,
      allow_unsigned_feeds: allowUnsigned,
    });
    serverSettings = saved;
    customFeeds = Array.isArray(saved.custom_feeds) ? [...saved.custom_feeds] : [];
    renderCustomFeeds();
    onFeedsUpdated?.();
  }

  function renderCustomFeeds() {
    const el = $("customFeedsList");
    if (!el) return;
    el.innerHTML =
      customFeeds
        .map(
          (f, i) => `<div class="feed-row">
        <div class="copy"><b>${esc(f.name)} ${f.enabled ? '<span class="purpose rec">已启用</span>' : '<span class="purpose">已停用</span>'}${f.os ? ` <span class="tag">${esc(providers[f.os] || f.os)}</span>` : ""}</b>
        <small>${esc(f.url)}</small></div>
        <div class="actions">
          <button type="button" class="outline" data-feed-toggle="${i}">${f.enabled ? "停用" : "启用"}</button>
          <button type="button" class="plain" data-feed-del="${i}" aria-label="删除软件源">${icon("trash")}</button>
        </div></div>`,
        )
        .join("") || '<div class="dim" style="margin-top:8px">暂未配置第三方软件源，可点击上方快捷模板一键添加。</div>';
  }

  $("feedPresets").onclick = async (e) => {
    const presetKey = e.target.closest("[data-feed-preset]")?.dataset.feedPreset;
    if (!presetKey) return;
    const toAdd = FEED_PRESETS[presetKey] || [];
    const next = [...customFeeds];
    let added = 0;
    for (const item of toAdd) {
      if (!next.some((x) => x.name === item.name)) {
        next.push({ ...item });
        added++;
      }
    }
    if (!added) return toast("该预设软件源已在列表中");
    try {
      await saveFeedsNow(next);
      toast(`已添加 ${added} 个第三方软件源并同步索引`);
    } catch (err) {
      toast(err.message);
    }
  };
  $("addCustomFeed").onclick = () => {
    modal(
      "添加自定义第三方软件源",
      `<form id="addFeedForm">
        <p>仅支持 HTTPS 地址，可使用 <code>{release}</code>（如 24.10）、<code>{version}</code>（如 24.10.1）、<code>{arch}</code>（如 x86_64 / aarch64_generic）变量。</p>
        <label for="cfName">软件源名称（字母/数字/下划线/连字符）</label>
        <input id="cfName" pattern="[A-Za-z0-9][A-Za-z0-9_-]{0,31}" placeholder="例如 my_feed" required />
        <label for="cfUrl">软件源地址（HTTPS）</label>
        <input id="cfUrl" type="url" placeholder="https://example.com/packages-{release}/{arch}/feed" required />
        <label for="cfOs">适用系统</label>
        <select id="cfOs">
          <option value="">OpenWrt 与 ImmortalWrt 通用</option>
          <option value="openwrt">仅 OpenWrt</option>
          <option value="immortalwrt">仅 ImmortalWrt</option>
        </select>
        <label for="cfKey">公钥地址（可选，HTTPS）</label>
        <input id="cfKey" type="url" placeholder="留空则在允许未签名源时自动跳过签名检查" />
        <p role="alert" id="cfErr"></p>
        <button type="submit" class="primary block">保存并添加</button>
      </form>`,
    );
    $("cfName").focus();
    $("addFeedForm").onsubmit = async (e) => {
      e.preventDefault();
      const entry = {
        name: $("cfName").value.trim(),
        url: $("cfUrl").value.trim(),
        os: $("cfOs").value,
        key_url: $("cfKey").value.trim(),
        enabled: true,
      };
      try {
        await saveFeedsNow([...customFeeds, entry]);
        close();
        toast("已添加第三方软件源：" + entry.name);
      } catch (err) {
        text("cfErr", err.message);
      }
    };
  };
  $("customFeedsList").onclick = async (e) => {
    const toggleIdx = e.target.closest("[data-feed-toggle]")?.dataset.feedToggle;
    if (toggleIdx != null) {
      const next = customFeeds.map((f, i) =>
        i === Number(toggleIdx) ? { ...f, enabled: !f.enabled } : f,
      );
      try {
        await saveFeedsNow(next);
        toast("软件源状态已更新");
      } catch (err) {
        toast(err.message);
      }
      return;
    }
    const delIdx = e.target.closest("[data-feed-del]")?.dataset.feedDel;
    if (delIdx != null) {
      const next = customFeeds.filter((_, i) => i !== Number(delIdx));
      try {
        await saveFeedsNow(next);
        toast("已删除软件源");
      } catch (err) {
        toast(err.message);
      }
    }
  };
  $("allowUnsignedFeeds").onchange = async () => {
    try {
      await saveFeedsNow(customFeeds, $("allowUnsignedFeeds").checked);
      toast("已更新签名策略");
    } catch (err) {
      toast(err.message);
    }
  };

  async function loadLocalPackages() {
    if (!session || session.preview) return;
    try {
      const res = await api("packages");
      localPkgs = Array.isArray(res.packages) ? res.packages : [];
      renderLocalPackages();
    } catch {}
  }
  function renderLocalPackages() {
    const el = $("localPkgList");
    if (!el) return;
    el.innerHTML =
      localPkgs
        .map(
          (p) => `<div class="feed-row">
        <div class="copy"><b>${esc(p.pkg || p.name)} <span class="tag">${esc(p.format)}</span>${p.version ? ` <span class="dim">${esc(p.version)}</span>` : ""}</b>
        <small>${esc(p.name)} · ${bytes(p.size)}${p.arch ? " · " + esc(p.arch) : ""}</small></div>
        <button type="button" class="plain" data-pkg-del="${esc(p.name)}" aria-label="删除插件包">${icon("trash")}</button></div>`,
        )
        .join("") || '<div class="dim" style="margin-top:8px">暂未上传本地 .ipk / .apk 插件包。</div>';
  }
  $("uploadPkgBtn").onclick = () => $("uploadPkgFile").click();
  $("uploadPkgFile").onchange = async (e) => {
    const fileList = [...(e.target.files || [])];
    e.target.value = "";
    if (!fileList.length) return;
    $("uploadPkgBtn").disabled = true;
    let ok = 0;
    try {
      for (const file of fileList) {
        const resp = await fetch("./api/packages/upload", {
          method: "POST",
          cache: "no-store",
          headers: {
            "Content-Type": "application/octet-stream",
            "X-WUI-CSRF": session?.csrf || "",
            "X-WUI-Filename": encodeURIComponent(file.name),
          },
          body: file,
        });
        const data = await resp.json().catch(() => ({ error: "上传响应异常" }));
        if (!resp.ok || data.error) throw Error(file.name + "：" + (data.error || "上传失败"));
        ok++;
      }
      await loadLocalPackages();
      onFeedsUpdated?.();
      toast(`已上传 ${ok} 个插件包，可在「定制固件 → 第三方/本地」中勾选`);
    } catch (err) {
      toast(err.message);
    } finally {
      $("uploadPkgBtn").disabled = false;
    }
  };
  $("fetchPkgForm").onsubmit = async (e) => {
    e.preventDefault();
    const url = $("fetchPkgUrl").value.trim();
    if (!url) return;
    $("fetchPkgBtn").disabled = true;
    try {
      const meta = await api("packages/fetch", { url });
      $("fetchPkgUrl").value = "";
      await loadLocalPackages();
      onFeedsUpdated?.();
      toast(`已拉取插件包：${meta.pkg || meta.name}`);
    } catch (err) {
      toast(err.message);
    } finally {
      $("fetchPkgBtn").disabled = false;
    }
  };
  $("localPkgList").onclick = async (e) => {
    const name = e.target.closest("[data-pkg-del]")?.dataset.pkgDel;
    if (!name) return;
    if (!confirm("删除本地插件包 " + name + "？")) return;
    try {
      await api("packages/delete", { name });
      await loadLocalPackages();
      onFeedsUpdated?.();
      toast("已删除本地插件包");
    } catch (err) {
      toast(err.message);
    }
  };
  async function loadDiagnostics() {
    if (!session) return;
    try {
      const info = await api("system");
      const mem = info.mem_total
        ? ` · 内存 ${bytes(info.mem_available)} / ${bytes(info.mem_total)} 可用`
        : "";
      text(
        "diagSummary",
        `w-ui v${info.version || "1.3.0"} · ${info.system || ""} ${info.machine || ""} · ${info.cpu_count || 1} 核${mem}`,
      );
      const tools = Object.entries(info.tools || {});
      $("diagTools").innerHTML = tools
        .map(
          ([k, ok]) =>
            `<span class="tool-pill ${ok ? "ok" : "miss"}">${ok ? "✓" : "✗"} ${esc(k)}</span>`,
        )
        .join("");
      $("diagDirs").innerHTML = (info.dirs || [])
        .map(
          (d) => `<div class="dir-row"><code>${esc(d.path)}</code>
          <span>${!d.exists ? "不存在" : d.exec === false ? "noexec（不可执行）" : d.exec === true ? "可执行" : "已就绪"} · 可用 ${bytes(d.free)}</span></div>`,
        )
        .join("");
    } catch (err) {
      text("diagSummary", "读取诊断信息失败：" + err.message);
    }
  }
  $("serverSettingsForm").onsubmit = async (e) => {
    e.preventDefault();
    error("settingsIssue", "");
    $("saveSettings").disabled = true;
    try {
      const payload = {
        mirror_openwrt: $("mirrorOpenwrt").value.trim(),
        mirror_immortalwrt: $("mirrorImmortalwrt").value.trim(),
        proxy: $("proxyUrl").value.trim(),
        catalog_proxy: $("catalogProxy").checked,
        verify_gpg: $("verifyGpg").checked,
        webhook_url: $("webhookUrl").value.trim(),
        keep_jobs: Number($("keepJobs").value || 0),
        keep_days: Number($("keepDays").value || 0),
      };
      serverSettings = await api("settings", payload);
      toast("构建设置已保存");
    } catch (err) {
      error("settingsIssue", err.message);
    } finally {
      $("saveSettings").disabled = false;
    }
  };
  $("testWebhook").onclick = async () => {
    error("settingsIssue", "");
    $("testWebhook").disabled = true;
    try {
      await api("webhook-test", {
        webhook_url: $("webhookUrl").value.trim(),
        proxy: $("proxyUrl").value.trim(),
      });
      toast("测试通知已发送");
    } catch (err) {
      error("settingsIssue", err.message);
    } finally {
      $("testWebhook").disabled = false;
    }
  };
  $("runCleanup").onclick = async () => {
    if (!confirm("按当前保留数量和天数策略清理旧的已完成固件？缓存与进行中任务不受影响。"))
      return;
    $("runCleanup").disabled = true;
    try {
      const res = await api("cleanup", {});
      await refresh(true);
      toast(
        res.removed
          ? `已清理 ${res.removed} 条旧固件记录，释放 ${bytes(res.freed)}`
          : "没有符合清理条件的旧固件",
      );
    } catch (err) {
      toast(err.message);
    } finally {
      $("runCleanup").disabled = false;
    }
  };
  $("refreshDiag").onclick = () => loadDiagnostics();
  $("checkUpdate").onclick = async () => {
    $("checkUpdate").disabled = true;
    const box = $("updateStatus");
    box.hidden = false;
    box.textContent = "正在检查 GitHub 最新版本…";
    try {
      const res = await api("update-check");
      if (res.has_update) {
        box.innerHTML = `发现新版本 <b>${esc(res.latest)}</b>（当前 v${esc(res.current)}）· <a class="link" target="_blank" rel="noopener noreferrer" href="${esc(res.url)}">查看发布页</a><br/>升级命令：<code>${esc(res.upgrade_cmd)}</code>`;
      } else {
        box.textContent = `当前 v${res.current} 已是最新版本（GitHub 最新：${res.latest}）。`;
      }
    } catch (err) {
      box.textContent = err.message;
    } finally {
      $("checkUpdate").disabled = false;
    }
  };

  async function identify() {
    const current = session;
    try {
      const data = await api("session");
      if (session !== current) return;
      showUser(data);
      if (session.preview) {
        issue = "本地构建需要 Linux 服务器。当前为临时预览模式。";
        syncMode();
      } else if (!current) {
        refresh();
        loadServerSettings();
        loadLocalPackages();
      }
    } catch (err) {
      if (!current) {
        issue = err.message;
        syncMode();
        error("accountIssue", issue);
      }
    }
  }
  function resetForm() {
    $("accountForm").reset();
    $("loginName").value = session?.username || "";
    error("accountIssue", "");
  }
  $("accountForm").onsubmit = async (e) => {
    e.preventDefault();
    const fields = {
      username: $("loginName").value.trim(),
      current: $("oldPassword").value,
      password: $("newPassword").value,
      confirm: $("confirmPassword").value,
    };
    if (fields.password !== fields.confirm)
      return error("accountIssue", "两次输入的新密码不一致");
    $("saveAccount").disabled = true;
    try {
      showUser(await api("account", fields));
      resetForm();
      toast("已保存，其他设备需要重新登录");
    } catch (err) {
      error("accountIssue", err.message);
    } finally {
      $("saveAccount").disabled = false;
    }
  };
  window.addEventListener("pagehide", resetForm);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      identify();
      refresh();
    }
  });
  setInterval(() => {
    if (!document.hidden) identify();
  }, 30000);
  for (const b of all('[data-page="cache"],[data-page="settings"]'))
    b.hidden = false;
  $("builderChoice").hidden = false;

  function syncMode() {
    const here = mode === "local";
    for (const b of all("[data-mode]"))
      b.setAttribute("aria-pressed", String(mode === b.dataset.mode));
    $("prepare").hidden = !here;
    $("queue").hidden = here;
    let req;
    try {
      req = localRequest(true);
    } catch {}
    const key =
      req && [req.os, req.version, req.target.replace("/", "-")].join("-");
    const cache = caches.find((c) => c.key === key);
    const available = !!cache?.ready;
    $("prepare").disabled = !req || !!issue || !!cache?.busy;
    $("prepare").innerHTML =
      icon(available ? "sync" : "download") +
      (available ? "检查工具缓存" : "提前下载工具");
    $("modeInfo").classList.toggle("warning", here && !!issue);
    text(
      "modeInfo",
      !here
        ? "提交到所选系统的官方队列，完成后从官方服务下载。"
        : issue ||
            (available
              ? "已缓存本平台的构建工具。缺少的软件包会在构建时下载。"
              : "由这台服务器生成固件，首次构建自动下载官方工具和软件包。"),
    );
    $("fallback").hidden = !here || !issue;
    $("build").disabled = !req || (here && !!issue);
    $("build").innerHTML =
      icon("hammer") + (here ? "开始本地构建" : "开始构建");
  }
  function changeMode(value) {
    mode = value;
    syncOptions();
    syncMode();
  }
  for (const b of all("[data-mode]"))
    b.onclick = () => changeMode(b.dataset.mode);
  $("fallback").onclick = () => changeMode("official");
  $("choosePreload").onclick = () => {
    page("custom");
    changeMode("local");
    $("choose").focus();
  };
  $("refreshCache").onclick = () => refresh(true);

  function drawCache(status) {
    const stored = local.reduce((n, j) => n + sizeOf(j), 0);
    text("diskTotal", "总容量 " + bytes(status.total));
    text("diskFree", bytes(status.free));
    text("diskCache", bytes(caches.reduce((n, c) => n + c.size, 0)));
    text("diskImages", bytes(stored));
    $("cacheList").innerHTML =
      caches
        .map(
          (c, i) => `
      <div class="cache-row"><span class="symbol">${icon("drive")}</span>
      <div class="copy"><b>${esc(c.key)}</b><small>${bytes(c.size)} · ${c.busy ? "正在使用" : c.ready ? "工具已缓存" : "等待重新下载"}</small></div>
      <button class="outline" data-clear="${i}" ${c.busy ? "disabled" : ""}>清理</button></div>`,
        )
        .join("") || '<div class="empty">暂无平台缓存</div>';
  }
  $("cacheList").onclick = async (e) => {
    const btn = e.target.closest("[data-clear]");
    if (!btn) return;
    const entry = caches[btn.dataset.clear];
    if (
      !confirm(
        "清理 " +
          entry.key +
          " 的工具和软件包（" +
          bytes(entry.size) +
          "）？已生成的固件将保留。",
      )
    )
      return;
    btn.disabled = true;
    try {
      await api("clear", { key: entry.key });
      await refresh(true);
      toast("缓存已清理");
    } catch (err) {
      toast(err.message);
      btn.disabled = false;
    }
  };

  function transfer(j) {
    const p = j.progress;
    if (!p || (!active(j) && p.phase !== "paused")) return "";
    const known = p.total > 0 && p.received <= p.total;
    const percent = known
      ? Math.floor((p.received / p.total) * 1000) / 10
      : null;
    const idle = Math.floor((serverTime - p.updated) / 1000);
    const mode =
      p.threads != null
        ? p.threads
          ? p.threads + " 线程"
          : "分段完成"
        : "单线程 · 第 " + (p.attempt || 1) + "/3 次";
    const status =
      p.phase === "merging"
        ? "正在合并"
        : p.phase === "retry"
          ? "等待重试"
          : p.phase === "complete"
            ? "下载完成"
            : p.phase === "connecting"
              ? p.received
                ? "正在连接，准备续传"
                : "正在连接下载源"
              : idle >= 5
                ? "已 " + idle + " 秒没有新数据"
                : p.rate > 0
                  ? bytes(p.rate) + "/s"
                  : "接收数据中";
    return `<div class="transfer">
      <div class="line"><strong>${known ? percent + "%" : "大小未知"}</strong>
      <span>${bytes(p.received)}${known ? " / " + bytes(p.total) : " 已下载"}</span>
      <span class="transfer-status">${p.phase === "paused" ? "下载中断 · 重试时尝试续传" : status + " · " + mode}</span></div>
      <progress aria-label="文件下载进度" ${known ? 'value="' + p.received + '" max="' + p.total + '"' : ""}></progress>
      <div class="dim">${esc(p.name)}</div></div>`;
  }

  function openLog(job) {
    modal(
      "任务日志",
      `<div class="log-title">${esc(label(job.request))}</div>
      <div id="logStage" class="dim"></div><div id="logTransfer"></div>
      <pre id="logText" tabindex="0" aria-label="任务输出">正在读取日志…</pre>
      <div class="line log-tools"><span class="dim">最近 64 KiB · UTC 时间</span>
      <button class="outline" id="saveLog" disabled>${icon("download")}下载日志</button></div>`,
    );
    const content = $("logText"),
      save = $("saveLog");
    save.onclick = () => {
      const link = document.createElement("a");
      link.href = URL.createObjectURL(
        new Blob([content.textContent], { type: "text/plain;charset=utf-8" }),
      );
      link.download = "w-ui-" + job.id + ".log";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 5000);
    };
    const visible = () => content.isConnected && $("dialog").open;
    async function poll() {
      if (!visible()) return;
      if (document.hidden) return setTimeout(poll, 2000);
      try {
        const data = await api("log/" + job.id);
        if (!visible()) return;
        const follow =
          save.disabled ||
          content.scrollHeight - content.clientHeight - content.scrollTop < 24;
        if (data.text !== content.textContent) {
          content.textContent = data.text;
          if (follow) content.scrollTop = content.scrollHeight;
        }
        save.disabled = false;
        text(
          "logStage",
          data.state === "failed"
            ? "失败 · " + data.stage
            : data.stage + (active(data) ? " · 自动刷新" : ""),
        );
        $("logTransfer").innerHTML = active(data)
          ? transfer(local.find((j) => j.id === job.id) || job)
          : "";
        if (!active(data)) return;
      } catch (e) {
        if (!visible()) return;
        text("logStage", "读取失败 · " + e.message + " · 稍后重试");
        if (save.disabled) content.textContent = "";
      }
      setTimeout(poll, 2000);
    }
    poll();
  }

  function renderLocal() {
    $("localJobs").innerHTML = local
      .map((j) => {
        const pre = j.kind === "preload",
          ok = j.state === "done",
          cancelled = j.state === "cancelled";
        const title = pre ? "提前下载" : "本地构建";
        const state = active(j)
          ? j.stage
          : ok
            ? pre
              ? "工具已校验"
              : "已完成"
            : cancelled
              ? "已取消"
              : "失败";
        const date = new Date(j.time).toLocaleString("zh-CN", {
          hour12: false,
        });
        return `<article class="job" data-local="${esc(j.id)}">
      <div class="line"><h2><span class="tag">${title}</span>${esc(j.request.profile)}</h2><span class="state ${active(j) ? "pending" : esc(j.state)}">${esc(state)}</span></div>
      <p>${esc(providers[j.request.os])} ${esc(j.request.version)} · ${esc(j.request.target)}${pre ? "" : " · 选装 " + j.request.packages.length + " 个软件包"}</p>
      <div class="dim">${esc(date)}${j.finished ? " · 耗时 " + Math.max(1, Math.round((j.finished - j.time) / 1000)) + " 秒" : ""}${j.images.length ? " · " + j.images.length + " 个镜像 · " + bytes(sizeOf(j)) : ""}</div>
      ${transfer(j)}
      ${j.error ? `<div class="alert">${esc(j.error)}</div>` : ""}
      <div class="actions">
      ${j.images.length ? '<button class="primary" data-local-do="get">下载固件</button>' : ""}
      ${active(j) ? '<button class="outline" data-local-do="cancel">' + icon("stop") + "取消任务</button>" : ""}
      ${j.state === "failed" || cancelled ? '<button class="outline" data-local-do="retry">重试</button>' : ""}
      ${(j.state === "failed" || cancelled) && !pre ? '<button class="outline" data-local-do="switch">切换到官方构建</button>' : ""}
      <button class="outline" data-local-do="log">${icon("terminal")}任务日志</button>
      <button class="outline" data-local-do="params">任务详情</button>
      ${!active(j) ? '<button class="plain" data-local-do="delete">' + icon("trash") + (j.images.length ? "删除固件" : "移除记录") + "</button>" : ""}
      </div></article>`;
      })
      .join("");
    renderJobs();
  }
  $("localJobs").onclick = async (e) => {
    const action = e.target.closest("[data-local-do]")?.dataset.localDo;
    if (!action) return;
    const job = local.find(
      (j) => j.id === e.target.closest("[data-local]").dataset.local,
    );
    if (!job) return;
    try {
      if (action === "get")
        downloadList(
          "下载本地固件",
          job.images.map((img, i) => ({
            ...img,
            purpose: img.purpose || imagePurpose(img.name, img.type),
            url: "./api/download/" + job.id + "/" + i,
          })),
          true,
        );
      if (action === "cancel") {
        if (confirm("取消当前本地任务？已下载的分段将保留以便后续重试。")) {
          await api("cancel", { id: job.id });
          toast("已发送取消请求");
          await refresh();
        }
      }
      if (action === "log") openLog(job);
      if (action === "params")
        modal(
          "本地任务详情",
          "<pre>" + esc(JSON.stringify(job.request, null, 2)) + "</pre>",
        );
      if (action === "retry") confirmLocal(job.kind === "preload", job.request);
      if (action === "switch") await restoreOfficial(job.request);
      if (action === "delete") {
        const question = job.images.length
          ? "永久删除这次构建的 " +
            job.images.length +
            " 个镜像（" +
            bytes(sizeOf(job)) +
            "）及记录？\n" +
            job.images.map((i) => i.name).join("\n")
          : "移除这条任务记录？缓存将保留。";
        if (confirm(question)) {
          await api("delete", { id: job.id });
          await refresh();
        }
      }
    } catch (err) {
      toast(err.message);
    }
  };
  async function refresh(full = view === "cache" || view === "custom") {
    if (!session || session.preview) {
      error("cacheIssue", issue);
      return;
    }
    const n = ++counter;
    lastRefresh = Date.now();
    loading = true;
    try {
      const result = await api(full ? "status" : "status?jobs");
      if (counter !== n) return;
      const wasActive = local.some(active);
      issue = result.reason || "";
      serverTime = result.now || Date.now();
      local = result.jobs;
      if (result.caches) {
        caches = result.caches;
        drawCache(result);
      }
      renderLocal();
      if (wasActive && !local.some(active) && !result.caches) {
        refresh(true);
      }
    } catch (e) {
      if (counter === n) issue = e.message;
    } finally {
      if (counter === n) {
        loading = false;
        error("jobIssue", issue);
        error("cacheIssue", issue);
        syncMode();
      }
    }
  }

  function confirmLocal(preload, req = localRequest(preload)) {
    const title = preload ? "提前下载工具" : "确认本地构建";
    modal(
      title,
      `<h3>${esc(label(req))}</h3>
      <p>${preload ? "下载并校验该平台的 ImageBuilder。支持分段时最多使用 4 个线程，重试时会复用已下载的片段。软件包在构建时按需下载。" : "在 w-ui 服务器后台构建，不提交到官方队列。可在构建记录中查看进度和日志，关闭页面后任务会继续。"}</p>
      ${preload ? "" : "<pre>" + esc(JSON.stringify(req, null, 2)) + "</pre>"}
      <div class="alert" id="submitIssue" hidden></div>
      <button id="submitLocal" class="primary block">${preload ? "开始下载" : "提交本地构建"}</button>
      <button id="switchLocal" class="outline block" hidden>切换到官方构建</button>`,
    );
    const submit = $("submitLocal"),
      fallback = $("switchLocal"),
      msg = $("submitIssue");
    submit.onclick = async () => {
      submit.disabled = true;
      try {
        await api(preload ? "preload" : "build", req);
        if (submit.isConnected && $("dialog").open) {
          close();
          page("history");
        } else refresh();
      } catch (e) {
        msg.hidden = false;
        msg.textContent = e.message;
        submit.disabled = false;
        fallback.hidden = preload;
        fallback.onclick = () => {
          close();
          restoreOfficial(req).catch((err) => toast(err.message));
        };
      }
    };
  }
  $("prepare").onclick = () => confirmLocal(true);
  let lastRefresh = 0;
  setInterval(() => {
    if (
      !loading &&
      (local.some(active) || Date.now() - lastRefresh >= 4000) &&
      !document.hidden &&
      (local.some(active) || view === "history" || view === "cache" || issue)
    )
      refresh(view === "cache");
  }, 2000);
  identify();
  return {
    syncMode,
    changeMode,
    confirmLocal,
    isLocal: () => mode === "local",
    useCatalogProxy: () => !!serverSettings.catalog_proxy,
    canCatalogProxy: () => !!session && !session.preview,
    async fetchThirdParty(osname, ver, arch, force = false) {
      if (!session || session.preview || !arch) return null;
      return api(
        "feed-packages?os=" +
          encodeURIComponent(osname) +
          "&version=" +
          encodeURIComponent(ver) +
          "&arch=" +
          encodeURIComponent(arch) +
          (force ? "&refresh=1" : ""),
      );
    },
    count: () => local.length,
    visit(id) {
      view = id;
      if (id !== "settings") resetForm();
      if (id === "settings") {
        identify();
        loadServerSettings();
        loadLocalPackages();
        loadDiagnostics();
        return;
      }
      if (id === "cache" || id === "history" || id === "custom") refresh();
    },
  };
}
