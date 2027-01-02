import { providers } from "./core.mjs";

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
}) {
  let session,
    mode = "official",
    view = "custom",
    local = [],
    caches = [],
    issue = "正在连接构建服务…",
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
    $("previewNote").hidden = !data.preview;
    if (view !== "settings" || !$("loginName").value)
      $("loginName").value = session.username;
  }
  async function identify() {
    const current = session;
    try {
      const data = await api("session");
      if (session !== current) return;
      showUser(data);
      if (session.preview) {
        issue = "本地构建需要 Linux 服务器。当前为临时预览模式。";
        syncMode();
      } else if (!current) refresh();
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

  function renderLocal() {
    $("localJobs").innerHTML = local
      .map((j) => {
        const pre = j.kind === "preload",
          ok = j.state === "done";
        const title = pre ? "提前下载" : "本地构建";
        const state = active(j)
          ? j.stage
          : ok
            ? pre
              ? "工具已校验"
              : "已完成"
            : "失败";
        const date = new Date(j.time).toLocaleString("zh-CN", {
          hour12: false,
        });
        return `<article class="job" data-local="${esc(j.id)}">
      <div class="line"><h2><span class="tag">${title}</span>${esc(j.request.profile)}</h2><span class="state ${active(j) ? "pending" : esc(j.state)}">${esc(state)}</span></div>
      <p>${esc(providers[j.request.os])} ${esc(j.request.version)} · ${esc(j.request.target)}${pre ? "" : " · 选装 " + j.request.packages.length + " 个软件包"}</p>
      <div class="dim">${esc(date)}${j.finished ? " · 耗时 " + Math.max(1, Math.round((j.finished - j.time) / 1000)) + " 秒" : ""}${j.images.length ? " · " + j.images.length + " 个镜像 · " + bytes(sizeOf(j)) : ""}</div>
      ${j.error ? `<div class="alert">${esc(j.error)}</div>` : ""}
      <div class="actions">
      ${j.images.length ? '<button class="primary" data-local-do="get">下载固件</button>' : ""}
      ${j.state === "failed" ? '<button class="outline" data-local-do="retry">重试</button>' : ""}
      ${j.state === "failed" && !pre ? '<button class="outline" data-local-do="switch">切换到官方构建</button>' : ""}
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
            url: "./api/download/" + job.id + "/" + i,
          })),
          true,
        );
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
    loading = true;
    try {
      const result = await api(full ? "status" : "status?jobs");
      if (counter !== n) return;
      issue = result.reason || "";
      local = result.jobs;
      if (result.caches) {
        caches = result.caches;
        drawCache(result);
      }
      renderLocal();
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
      <p>${preload ? "仅下载并校验该平台的 ImageBuilder。软件包会在构建时按需下载。" : "在 w-ui 服务器后台构建，不提交到官方队列。关闭页面后任务会继续。"}</p>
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
  setInterval(() => {
    if (
      !loading &&
      !document.hidden &&
      (local.some(active) || view === "history" || view === "cache" || issue)
    )
      refresh(view === "cache");
  }, 4000);
  identify();
  return {
    syncMode,
    changeMode,
    confirmLocal,
    isLocal: () => mode === "local",
    count: () => local.length,
    visit(id) {
      view = id;
      if (id !== "settings") resetForm();
      if (id === "settings") {
        identify();
        return;
      }
      if (id === "cache" || id === "history" || id === "custom") refresh();
    },
  };
}
