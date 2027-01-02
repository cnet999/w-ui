import {
  providers,
  safe,
  targetOK,
  urls,
  versions,
  devices,
  searchDevices,
  profile,
  feeds,
  validPkg,
  buildRequest,
  privateScript,
  decodeBuild,
  files,
} from "./core.mjs";
import { icon, mountIcons } from "./icons.mjs";
import { initPanel } from "./panel.mjs";
let panel;
mountIcons();
const $ = (id) => document.getElementById(id),
  all = (s) => [...document.querySelectorAll(s)];
const esc = (s) =>
  String(s ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const text = (id, value) => ($(id).textContent = value);
const click = (id, fn) => ($(id).onclick = fn);
const option = (value, label = value) =>
  `<option value="${esc(value)}">${esc(label)}</option>`;
const empty = (s) => `<div class="empty">${esc(s)}</div>`;
const read = (key, fallback) => {
  try {
    return JSON.parse(localStorage.getItem("w-ui:" + key)) ?? fallback;
  } catch {
    return fallback;
  }
};
function save(k, v) {
  try {
    localStorage.setItem("w-ui:" + k, JSON.stringify(v));
  } catch {
    toast("浏览器存储不可用，本次记录仅在页面内有效");
  }
}
let timer;
function toast(s) {
  text("toast", s);
  $("toast").hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => ($("toast").hidden = true), 4400);
}
function modal(title, html) {
  text("dialogTitle", title);
  $("dialogBody").innerHTML = html;
  if (!$("dialog").open) $("dialog").showModal();
  $("dialog").scrollTop = 0;
}
const close = () => $("dialog").close();
click("close", close);
function theme(dark) {
  document.documentElement.classList.toggle("dark", dark);
  $("theme").innerHTML = icon(dark ? "sun" : "moon");
}
theme(read("dark", false));
click("theme", () => {
  const dark = !document.documentElement.classList.contains("dark");
  theme(dark);
  save("dark", dark);
});
if (document.querySelector('meta[name="w-ui-session"]')) {
  $("account").hidden = false;
  click("account", async () => {
    try {
      const res = await fetch("/logout", {
        method: "POST",
        headers: { "X-W-UI": "1" },
      });
      if (!res.ok) throw Error();
      location.reload();
    } catch {
      toast("退出失败，请重试");
    }
  });
}
function page(id) {
  for (const btn of all("[data-page]")) {
    const active = btn.dataset.page === id;
    $(btn.dataset.page).hidden = !active;
    btn.classList.toggle("active", active);
    if (active)
      text(
        "crumb",
        {
          custom: "定制固件",
          history: "构建记录",
          private: "本地配置",
          cache: "构建缓存",
          settings: "用户管理",
        }[id],
      );
  }
  $("sync").hidden = id !== "custom";
  if (id !== "private") $("privateForm").reset();
  if (id === "history") renderJobs();
  panel?.visit(id);
  window.scrollTo(0, 0);
}
for (const btn of all("[data-page]"))
  btn.onclick = () => page(btn.dataset.page);
click("new", () => page("custom"));
$("privateForm").onsubmit = (e) => {
  e.preventDefault();
  try {
    const script = privateScript({
      password: $("password").value,
      user: $("user").value,
      ppp: $("ppp").value,
    });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([script], { type: "text/plain" }));
    link.download = "w-ui-local.sh";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    e.target.reset();
  } catch (err) {
    toast(err.message);
  }
};
window.addEventListener("pagehide", () => $("privateForm").reset());

let os = "openwrt",
  version = "",
  catalog = [],
  info,
  device = null,
  seq = 0,
  selected = new Set(),
  available = new Set(),
  category = "推荐",
  limit = 12,
  loading = false,
  partial = false;
const kinds = ["推荐", "全部", "LuCI", "驱动", "已选"];
const picks = {
  luci: ["LuCI 管理界面", "panel"],
  "luci-i18n-base-zh-cn": ["简体中文", "translate"],
  "luci-app-ddns": ["动态 DNS", "globe"],
  "luci-app-ttyd": ["网页终端", "terminal"],
  "luci-app-upnp": ["UPnP 端口映射", "network"],
  "luci-app-sqm": ["智能队列管理", "sliders"],
  "luci-app-nlbwmon": ["流量统计", "chart"],
  "luci-app-adblock": ["广告过滤", "shield"],
  "luci-app-smartdns": ["SmartDNS", "zap"],
  "luci-app-samba4": ["文件共享", "drive"],
  "luci-app-attendedsysupgrade": ["在线升级", "sync"],
  "luci-app-dockerman": ["容器管理", "box"],
  "luci-app-wol": ["网络唤醒", "zap"],
  "luci-app-statistics": ["系统统计", "chart"],
  "luci-app-watchcat": ["网络看门狗", "shield"],
  "luci-app-opkg": ["软件包管理", "box"],
};
async function json(url, refresh = false) {
  const res = await fetch(url, {
    cache: refresh ? "reload" : "default",
    credentials: "omit",
    signal: AbortSignal.timeout(25000),
  });
  if (!res.ok)
    throw Error(`官方目录响应 ${res.status}（${new URL(url).hostname}）`);
  return res.json();
}
function status(message, ok = false) {
  text("status", message);
  $("status").className = "badge" + (ok ? " ready" : "");
}
function error(err) {
  status("目录暂不可用");
  $("error").hidden = false;
  text("error", `${err.message}。请检查网络后刷新目录，或切换版本、平台重试。`);
}
function reset() {
  device = null;
  panel?.syncMode();
  selected = new Set();
  available = new Set();
  loading = false;
  partial = false;
  category = "推荐";
  limit = 12;
  $("packageQuery").value = "";
  $("packageName").value = "";
  $("size").value = "";
  $("fs").innerHTML = option("", "设备默认");
  $("error").hidden = true;
  text("meta", "");
  text("queue", "");
  for (const id of [
    "build",
    "base",
    "download",
    "packageQuery",
    "packageName",
    "fs",
    "size",
    "host",
    "ip",
  ])
    $(id).disabled = true;
  $("manual").querySelector("button").disabled = true;
  text("model", "搜索品牌、型号或目标平台");
  text("selected", "等待选择设备");
  text("osTag", providers[os]);
  text("target", "—");
  text("vOut", version || "—");
  summarize();
  renderPackages();
}
async function load(next, ver = "", keep = device?.key, refresh = false) {
  const n = ++seq;
  os = next;
  version = ver;
  catalog = [];
  reset();
  text("count", "");
  $("choose").disabled = true;
  $("version").disabled = true;
  for (const b of all("[data-os]"))
    b.setAttribute("aria-pressed", String(os === b.dataset.os));
  status("正在同步官方目录");
  if (!ver) $("version").innerHTML = option("", "正在加载…");
  try {
    const meta = await json(urls(os).asu + "/api/v1/overview", refresh);
    if (n !== seq) return;
    info = meta;
    const vs = versions(info);
    version = vs.includes(ver) ? ver : vs[0];
    $("version").innerHTML = vs
      .map((v, i) => option(v, i ? v : v + " · 推荐"))
      .join("");
    $("version").value = version;
    $("version").disabled = false;
    text("vOut", version);
    const data = await json(
      urls(os, version).release + "/.overview.json",
      refresh,
    );
    if (n !== seq) return;
    if (
      data.release &&
      data.release !== version &&
      !version.includes("SNAPSHOT")
    )
      throw Error("官方目录版本不一致");
    catalog = devices(data);
    text("count", `${catalog.length.toLocaleString("en")} 个设备配置`);
    $("choose").disabled = false;
    const d = catalog.find((d) => d.key === (keep || "x86/64:generic"));
    if (d) await choose(d, refresh);
    else {
      status("官方目录已连接", true);
      text("model", "此版本没有原设备，请重新选择");
      openPicker();
    }
  } catch (err) {
    if (n === seq) {
      error(err);
      if (!$("version").value) $("version").innerHTML = option("", "加载失败");
    }
  }
}
for (const b of all("[data-os]"))
  b.onclick = () => {
    if (b.dataset.os !== os) load(b.dataset.os);
  };
$("version").onchange = (e) => load(os, e.target.value);
click("sync", () => load(os, version, device?.key, true));
function openPicker() {
  const targets = [...new Set(catalog.map((d) => d.target))].sort();
  modal(
    "选择设备",
    `<div class="search">${icon("search")}<input type="search" id="q" aria-label="搜索设备" placeholder="输入品牌、型号、平台或设备 ID"></div>
  <select id="platform" aria-label="筛选平台">${option("", "全部目标平台") + targets.map((t) => option(t)).join("")}</select>
  <p id="hits"></p><div class="items" id="items"></div>`,
  );
  let results = [],
    end = 0;
  function append() {
    const start = end;
    end = Math.min(start + 60, results.length);
    $("items").insertAdjacentHTML(
      "beforeend",
      results
        .slice(start, end)
        .map(
          (d, i) =>
            `<button class="item" data-index="${start + i}"><span class="copy"><b>${esc(d.names.join(" / ") || d.label)}</b><small>${esc(d.target)} · ${esc(d.id)}</small></span>${d.key === device?.key ? icon("check") : ""}</button>`,
        )
        .join(""),
    );
  }
  function filter() {
    results = searchDevices(catalog, $("q").value, $("platform").value);
    end = 0;
    text(
      "hits",
      `找到 ${results.length} 个设备配置，请核对硬件版本和闪存布局。`,
    );
    $("items").innerHTML = results.length
      ? ""
      : empty("无匹配设备，请更换关键词或固件版本");
    $("items").scrollTop = 0;
    append();
  }
  $("items").onscroll = ({ target: t }) => {
    if (
      end < results.length &&
      t.scrollTop + t.clientHeight >= t.scrollHeight - 120
    )
      append();
  };
  $("items").onclick = (e) => {
    const b = e.target.closest("[data-index]");
    if (!b) return;
    const d = results[+b.dataset.index];
    close();
    if (device?.key !== d.key) choose(d);
  };
  $("q").oninput = filter;
  $("platform").onchange = filter;
  $("q").onkeydown = (e) => {
    if (e.key === "Enter" && results.length === 1)
      $("items").firstElementChild.click();
    if (e.key === "ArrowDown") $("items").querySelector("button")?.focus();
  };
  filter();
  $("q").focus();
}
click("choose", openPicker);
async function choose(d, refresh = false) {
  const n = ++seq;
  reset();
  text("model", d.label);
  text("selected", d.label);
  text("target", d.target);
  status("正在载入设备");
  const { asu, release } = urls(os, version);
  json(asu + "/api/v1/stats", true)
    .then((s) => {
      if (n === seq && Number.isInteger(s.queue_length))
        text("queue", `官方构建队列 · ${s.queue_length} 个任务`);
    })
    .catch(() => {});
  try {
    const doc = await json(
      `${release}/targets/${d.target}/profiles.json`,
      refresh,
    );
    if (n !== seq) return;
    if (
      doc.version_number &&
      doc.version_number !== version &&
      !version.includes("SNAPSHOT")
    )
      throw Error("官方镜像版本与选择不符");
    device = profile(doc, d);
    status("官方目录已连接", true);
    $("meta").innerHTML =
      `<code>${esc(device.arch)}</code><span>${esc(device.id)}</span><span>${esc(device.revision)}</span>`;
    $("fs").innerHTML =
      option("", "设备默认") +
      [...new Set(device.images.map((i) => i.filesystem))]
        .filter((f) =>
          [
            "ext4",
            "squashfs",
            "ubifs",
            "jffs2",
            "jffs2-nand",
            "erofs",
            "targz",
            "cpiogz",
          ].includes(f),
        )
        .map((f) => option(f))
        .join("");
    for (const id of ["build", "base", "fs", "packageQuery", "packageName"])
      $(id).disabled = false;
    $("manual").querySelector("button").disabled = false;
    $("download").disabled = !device.images.length;
    syncOptions();
    panel?.syncMode();
    // Keep the device's packages intact. LuCI is a selectable addition.
    if (!device.base.includes("luci") && !device.base.includes("luci-ssl"))
      selected.add("luci");
    loading = true;
    summarize();
    renderPackages();
    const results = await Promise.allSettled(
      feeds(release, device).map(async (url) => {
        const data = await json(url, refresh);
        if (n !== seq) return;
        const pkgs = Object.keys(data.packages || {}).filter(validPkg);
        if (!pkgs.length) throw Error("无索引");
        for (const name of pkgs)
          if (!device.base.includes(name)) available.add(name);
        renderPackages();
      }),
    );
    if (n !== seq) return;
    loading = false;
    partial = !results.length || results.some((r) => r.status === "rejected");
    renderPackages();
  } catch (err) {
    if (n === seq) error(err);
  }
}
function syncOptions() {
  if (!device) return;
  const local = panel?.isLocal();
  const srv = info.server || {};
  const max = local ? 4096 : srv.max_custom_rootfs_size_mb;
  $("size").disabled = !max && !$("size").value;
  $("size").max = String(max || 0);
  $("size").placeholder = max ? "默认 · 最高 " + max + " MB" : "不支持调整";
  for (const id of ["host", "ip"])
    $(id).disabled = !local && !srv.allow_defaults && !$(id).value;
  text(
    "optionsNote",
    local
      ? "网络设置只发送到你的 w-ui 服务器。路由器密码请在本地配置页单独处理。"
      : "网络设置将随请求提交给官方构建服务。密码请在本地配置页单独处理。",
  );
}

function localRequest(preload = false) {
  if (!device) throw Error("请先选择设备");
  const p = { os, version, target: device.target, profile: device.id };
  if (preload) return p;
  const host = $("host").value.trim(),
    ip = $("ip").value.trim(),
    filesystem = $("fs").value,
    size = $("size").value;
  buildRequest({
    version,
    device,
    packages: selected,
    server: { allow_defaults: true, max_custom_rootfs_size_mb: 4096 },
    host,
    ip,
    filesystem,
    size,
  });
  return {
    ...p,
    packages: [...selected].sort(),
    host,
    ip,
    filesystem,
    size: Number(size),
  };
}

async function restoreOfficial(req) {
  const key = req.target + ":" + req.profile;
  if (os !== req.os || version !== req.version || device?.key !== key)
    await load(req.os, req.version, key);
  if (os !== req.os || version !== req.version || device?.key !== key)
    throw Error("官方目录未找到原设备或版本，请检查构建记录中的参数");
  selected = new Set(req.packages);
  $("host").value = req.host;
  $("ip").value = req.ip;
  $("size").value = req.size || "";
  $("fs").value = req.filesystem;
  updatePkgs();
  if (req.filesystem && $("fs").value !== req.filesystem)
    throw Error("官方目录不再支持原文件系统，请手动选择");
  panel.changeMode("official");
  page("custom");
  $("build").click();
}

function summarize() {
  text("fOut", $("fs").value || "设备默认");
  text("sOut", $("size").value ? $("size").value + " MB" : "设备默认");
  text("extraCount", `选装软件包 · ${selected.size}`);
  $("clear").hidden = !selected.size;
  $("chosen").innerHTML =
    [...selected]
      .map(
        (p) =>
          `<button class="chip" data-remove="${esc(p)}" title="移除 ${esc(p)}">${esc(p)}${icon("close")}</button>`,
      )
      .join("") || '<span class="dim">保留设备默认配置</span>';
}
$("fs").onchange = $("size").oninput = summarize;
function renderPackages() {
  $("categories").innerHTML = kinds
    .map(
      (k) =>
        `<button data-kind="${k}" aria-pressed="${category === k}">${k}${k === "已选" ? ` (${selected.size})` : ""}</button>`,
    )
    .join("");
  const q = $("packageQuery").value.toLowerCase().trim();
  let names =
    category === "已选"
      ? [...selected]
      : category === "推荐"
        ? Object.keys(picks).filter((p) => available.has(p))
        : [...available].sort();
  names = names.filter(
    (p) =>
      (category !== "驱动" || p.startsWith("kmod-")) &&
      (category !== "LuCI" || p === "luci" || p.startsWith("luci-")) &&
      (p + " " + (picks[p]?.[0] || "")).toLowerCase().includes(q),
  );
  $("packageList").innerHTML =
    names
      .slice(0, limit)
      .map((p) => {
        const [name, symbol] = picks[p] || [
          p,
          p.startsWith("kmod-") ? "cpu" : "box",
        ];
        return `<button class="pkg" data-pkg="${esc(p)}" aria-pressed="${selected.has(p)}"><span class="symbol">${icon(symbol)}</span><span class="copy"><b>${esc(name)}</b><small>${esc(name === p ? (available.has(p) ? "官方索引" : "手动选装") : p)}</small></span><span class="tick">${icon("check")}</span></button>`;
      })
      .join("") ||
    empty(
      !device
        ? "请选择设备以加载软件包"
        : loading
          ? "正在同步官方软件包索引…"
          : "没有匹配的软件包",
    );
  $("more").hidden = names.length <= limit;
  text(
    "packageHint",
    device
      ? `${available.size.toLocaleString("en")} 个可选包${loading ? " · 同步中…" : partial ? " · 部分索引不可用，可手动添加" : " · 来自官方索引"}`
      : "",
  );
}
function updatePkgs() {
  renderPackages();
  summarize();
}
$("categories").onclick = (e) => {
  if (e.target.dataset.kind) {
    category = e.target.dataset.kind;
    limit = 12;
    renderPackages();
  }
};
$("packageQuery").oninput = () => {
  category = $("packageQuery").value ? "全部" : "推荐";
  limit = 12;
  renderPackages();
};
$("packageList").onclick = (e) => {
  const name = e.target.closest("[data-pkg]")?.dataset.pkg;
  if (name) {
    if (!selected.delete(name)) selected.add(name);
    updatePkgs();
  }
};
$("chosen").onclick = (e) => {
  const name = e.target.closest("[data-remove]")?.dataset.remove;
  if (name) {
    selected.delete(name);
    updatePkgs();
  }
};
click("clear", () => {
  selected.clear();
  updatePkgs();
});
click("more", () => {
  limit += 36;
  renderPackages();
});
$("manual").onsubmit = (e) => {
  e.preventDefault();
  if (!device) return;
  const raw = $("packageName").value.trim();
  if (!raw) return;
  const names = raw.split(/\s+/);
  if (!names.every(validPkg))
    return toast("请用空格分隔有效包名，不能移除设备默认包");
  let added = 0;
  names.forEach((name) => {
    if (!device.base.includes(name)) {
      selected.add(name);
      added++;
    }
  });
  $("packageName").value = "";
  $("packageQuery").value = "";
  if (!added) return toast("所填软件包已包含在设备默认包中");
  category = "已选";
  updatePkgs();
};
click("base", () =>
  modal(
    `设备默认包 · ${device.base.length}`,
    `<p>保留系统基础包和设备驱动。选装包会追加到此列表。</p><pre>${esc(device.base.join("\n"))}</pre>`,
  ),
);

function downloadList(title, items, custom) {
  modal(
    title,
    `<p>${custom ? "以下是本次构建返回的镜像。" : "官方预编译镜像，不含本页的选装包和定制设置。"}请核对硬件版本、启动方式及安装说明。</p>` +
      (items
        .map(
          (i, index) =>
            `<div class="file"><div><b>${esc(i.type)} · ${esc(i.filesystem || "默认")}${i.size ? ` · ${(i.size / 1048576).toFixed(1)} MB` : ""}</b><div class="dim">${esc(i.name)}</div>${i.sha256 ? `<button class="link" data-hash="${index}">${icon("copy")}复制 SHA-256</button><details><summary>查看校验值</summary><code>${i.sha256}</code></details>` : ""}</div><a class="outline" target="_blank" rel="noopener noreferrer" href="${esc(i.url)}">${icon("download")}下载</a></div>`,
        )
        .join("") || empty("没有可用的下载文件")),
  );
  all("[data-hash]").forEach(
    (b) =>
      (b.onclick = async () => {
        const hash = items[b.dataset.hash].sha256;
        try {
          await navigator.clipboard.writeText(hash);
          b.textContent = "已复制";
        } catch {
          b.nextElementSibling.open = true;
        }
      }),
  );
}
click("download", () =>
  downloadList(
    "下载官方原版",
    files(os, version, device.target, device.images),
    false,
  ),
);
const states = {
  pending: "构建中",
  done: "已完成",
  failed: "构建失败",
  paused: "查询暂停",
  sending: "正在提交",
};
const savedJobs = read("jobs", []);
const jobs = (Array.isArray(savedJobs) ? savedJobs : [])
  .filter(
    (j) =>
      j &&
      Object.hasOwn(providers, j.os) &&
      Array.isArray(j.request?.packages) &&
      j.label &&
      Object.hasOwn(states, j.state),
  )
  .slice(0, 30);
const active = new Set(),
  scheduled = new Map();
function jobStatus(j) {
  if (j.state !== "pending") return states[j.state];
  if (j.stage === "queued") {
    return Number(j.position) > 0
      ? "排队中 · 前方 " + Number(j.position) + " 个任务"
      : "排队中 · 等待构建节点";
  }
  return (
    {
      init: "初始化构建环境",
      started: "正在构建",
      validate_manifest: "正在检查软件包",
      building_image: "正在生成镜像",
      signing_images: "正在签名",
    }[j.stage] || "构建中"
  );
}
function renderJobs() {
  text("jobCount", jobs.length + (panel?.count() || 0) || "");
  $("jobs").hidden = !jobs.length && !!panel?.count();
  $("jobs").innerHTML =
    jobs
      .map(
        (j, i) => `<article class="job" data-job="${i}">
   <div class="line"><h2>${esc(j.label)}</h2><span class="state ${esc(j.state)}">${esc(jobStatus(j))}</span></div>
   <p>官方构建 · ${providers[j.os]} ${[j.request.version, j.request.target, j.request.profile].filter(Boolean).map(esc).join(" · ")}</p>
   <div class="dim">${esc(new Date(j.time).toLocaleString("zh-CN", { hour12: false }))} · ${j.recovered ? "从官方任务地址恢复" : "选装 " + j.request.packages.length + " 个软件包"}</div>
   ${j.error ? `<div class="alert">${esc(j.error)}</div>` : ""}
   <div class="actions">${j.state === "done" ? '<button class="primary" data-do="get">下载固件</button>' : ""}
   ${["pending", "paused"].includes(j.state) ? '<button class="outline" data-do="poll">查询进度</button>' : ""}
   <button class="outline" data-do="details">${j.recovered ? "任务详情" : "构建参数"}</button>
   <button class="plain" aria-label="移除记录" data-do="remove">${icon("trash")}移除记录</button></div>
  </article>`,
      )
      .join("") ||
    `<article class="empty">${icon("history")}<h3>还没有构建记录</h3><p>提交定制请求后，可以在这里查看进度和下载镜像。</p></article>`;
}
function persist() {
  save(
    "jobs",
    jobs.filter((j) => j.state !== "sending"),
  );
  renderJobs();
}
function schedule(j, delay) {
  clearTimeout(scheduled.get(j));
  scheduled.set(
    j,
    setTimeout(() => {
      scheduled.delete(j);
      if (jobs.includes(j)) run(j, false);
    }, delay),
  );
}
click("recover", () => {
  modal(
    "找回任务",
    `<form id="recoverForm">
    <p>粘贴自己在另一浏览器保存的官方任务地址。只查询已有任务，不会重新构建。</p>
    <label for="taskLink">官方任务地址</label><input type="url" id="taskLink" placeholder="https://sysupgrade.…/api/v1/build/…" required>
    <p role="alert" id="linkError"></p><button class="primary block">查询并加入记录</button></form>`,
  );
  $("taskLink").focus();
  $("recoverForm").onsubmit = (e) => {
    e.preventDefault();
    const match =
      /^https:\/\/sysupgrade\.(openwrt|immortalwrt)\.org\/api\/v1\/build\/([a-f0-9]{64})\/?$/i.exec(
        $("taskLink").value.trim(),
      );
    if (!match)
      return text(
        "linkError",
        "请使用 OpenWrt 或 ImmortalWrt 的官方任务地址。",
      );
    const [, provider, hash] = match.map((s) => s.toLowerCase());
    if (
      jobs.some((j) => j.os === provider && (j.hash === hash || j.dir === hash))
    )
      return text("linkError", "任务已在本机记录中。");
    if (jobs.length >= 30) return text("linkError", "请先移除一条旧记录。");
    const job = {
      os: provider,
      hash,
      recovered: true,
      label: "官方任务 · " + hash.slice(0, 10),
      request: { packages: [] },
      state: "pending",
      time: Date.now(),
    };
    close();
    jobs.unshift(job);
    persist();
    run(job, false);
  };
});
async function run(j, submit) {
  if (active.has(j)) return;
  active.add(j);
  clearTimeout(scheduled.get(j));
  let code = 0;
  try {
    if (!submit && !/^[a-f0-9]{8,128}$/i.test(j.hash))
      throw Error("任务标识异常，请移除此记录");
    const url = urls(j.os).asu + "/api/v1/build" + (submit ? "" : "/" + j.hash);
    const res = await fetch(url, {
      method: submit ? "POST" : "GET",
      cache: "no-store",
      redirect: "error",
      credentials: "omit",
      signal: AbortSignal.timeout(30000),
      ...(submit
        ? {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(j.request),
          }
        : {}),
    });
    code = res.status;
    const data = await res
      .json()
      .catch(() => ({ detail: "官方服务响应异常 · HTTP " + code }));
    const out = decodeBuild(code, data);
    if (
      !submit &&
      ((data.request_hash && data.request_hash !== j.hash) ||
        (out.state === "done" && j.recovered && out.dir !== j.hash))
    ) {
      throw Error("官方返回的任务编号不匹配");
    }
    if (j.recovered && out.state === "done") {
      if (
        !safe(data.version_number) ||
        !safe(data.id) ||
        !targetOK(data.target)
      )
        throw Error("无法确认该任务的版本或设备，请查看官方任务状态");
      Object.assign(j.request, {
        version: data.version_number,
        target: data.target,
        profile: data.id,
      });
      j.label = data.id;
    }
    if (
      out.state === "done" &&
      ((data.target && data.target !== j.request.target) ||
        (data.id && data.id !== j.request.profile) ||
        (data.version_number &&
          !j.request.version.includes("SNAPSHOT") &&
          data.version_number !== j.request.version))
    ) {
      throw Error("官方返回的型号或版本与本次请求不一致，已阻止下载");
    }
    if (!jobs.includes(j)) return;
    Object.assign(j, out, { error: "", attempts: 0 });
    if (j.state === "pending") schedule(j, document.hidden ? 30000 : 8000);
    else if (
      !files(j.os, j.request.version, j.request.target, j.images, j.dir).length
    )
      throw Error("没有可用的镜像文件");
  } catch (err) {
    if (!jobs.includes(j)) return;
    const retry = !submit && (!code || [429, 502, 503, 504].includes(code));
    j.attempts = (j.attempts || 0) + 1;
    j.state = retry ? (j.attempts < 4 ? "pending" : "paused") : "failed";
    j.error =
      (!code ? "网络连接异常，请检查网络。" : "") +
      err.message +
      (j.state === "pending" ? " · 稍后自动重试" : "");
    if (j.state === "pending") schedule(j, 15000 * j.attempts);
  } finally {
    active.delete(j);
    persist();
  }
}
$("jobs").onclick = (e) => {
  const act = e.target.closest("[data-do]")?.dataset.do;
  if (!act) return;
  const i = Number(e.target.closest("[data-job]").dataset.job),
    j = jobs[i];
  if (act === "get")
    downloadList(
      "下载定制固件",
      files(j.os, j.request.version, j.request.target, j.images, j.dir),
      true,
    );
  if (act === "details")
    modal(
      j.recovered ? "任务详情" : "本次构建参数",
      (j.recovered
        ? "<p>通过链接恢复的记录不包含原始定制参数。</p>"
        : `<pre>${esc(JSON.stringify(j.request, null, 2))}</pre>`) +
        (/^[0-9a-f]{8,128}$/i.test(j.hash || j.dir)
          ? `<p>官方任务编号</p><code>${esc(j.hash || j.dir)}</code><a class="outline block" target="_blank" rel="noopener noreferrer" href="${urls(j.os).asu}/api/v1/build/${j.hash || j.dir}">查看官方任务状态 ${icon("external")}</a>`
          : ""),
    );
  if (act === "poll") {
    j.attempts = 0;
    run(j, false);
  }
  if (
    act === "remove" &&
    confirm("移除此浏览器的记录？此操作无法取消官方服务器上的构建。")
  ) {
    clearTimeout(scheduled.get(j));
    scheduled.delete(j);
    jobs.splice(i, 1);
    persist();
  }
};
click("build", () => {
  try {
    if (panel?.isLocal()) return panel.confirmLocal(false);
    const request = buildRequest({
      version,
      device,
      packages: selected,
      server: info.server,
      host: $("host").value.trim(),
      ip: $("ip").value.trim(),
      size: $("size").value,
      filesystem: $("fs").value,
    });
    const j = {
      os,
      request,
      label: device.label,
      time: Date.now(),
      state: "sending",
    };
    if (
      jobs.some(
        (k) =>
          ["pending", "sending", "paused"].includes(k.state) &&
          k.os === os &&
          JSON.stringify(k.request) === JSON.stringify(request),
      )
    ) {
      page("history");
      return toast("已有相同任务，请在记录中查看");
    }
    modal(
      "确认提交构建",
      `<h3>${esc(j.label)}</h3><p>${providers[os]} ${esc(version)} · ${esc(device.target)} · ${esc(device.id)}</p>
    <p>保留设备默认包，额外安装 ${selected.size} 个软件包。</p>
    <pre>${esc(JSON.stringify(request, null, 2))}</pre><p>以上参数会发送至 ${esc(new URL(urls(os).asu).hostname)}。公共服务可能缓存镜像，请确保没有私人凭据。</p>
    <button class="primary block" id="submit">提交至官方构建服务</button>`,
    );
    click("submit", () => {
      if (jobs.length >= 30) {
        const last = jobs.findLastIndex((k) =>
          ["done", "failed"].includes(k.state),
        );
        if (last < 0) {
          close();
          return toast("请先清理已有任务记录");
        }
        jobs.splice(last, 1);
      }
      $("submit").disabled = true;
      close();
      jobs.unshift(j);
      page("history");
      run(j, true);
    });
  } catch (err) {
    toast(err.message);
  }
});
if (document.querySelector('meta[name="w-ui-session"]'))
  panel = initPanel({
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
  });
renderJobs();
jobs
  .filter((j) => j.state === "pending")
  .forEach((j, i) => schedule(j, 1000 + 1500 * i));
load(os);
