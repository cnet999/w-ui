export const providers = Object.freeze({
  openwrt: "OpenWrt",
  immortalwrt: "ImmortalWrt",
});
export const safe = (s) =>
  typeof s === "string" && /^[A-Za-z0-9_][A-Za-z0-9_,.-]*$/.test(s);
export const targetOK = (s) =>
  typeof s === "string" && /^[\w-]+\/[\w-]+$/.test(s);
export function urls(os, version) {
  if (!Object.hasOwn(providers, os) || (version && !safe(version)))
    throw Error("系统或版本无效");
  const downloads = `https://downloads.${os}.org`;
  return {
    asu: `https://sysupgrade.${os}.org`,
    downloads,
    release:
      downloads +
      (version === "SNAPSHOT" ? "/snapshots" : "/releases/" + version),
  };
}
export function versions(data) {
  const all = Object.values(data.branches || {})
    .filter((b) => b.enabled !== false)
    .flatMap((b) => b.versions || [])
    .filter(safe);
  const v = [...new Set(all)];
  const rank = (x) =>
    /^\d+\.\d+\.\d+$/.test(x) ? 0 : x.includes("SNAPSHOT") ? 2 : 1;
  v.sort(
    (a, b) => rank(a) - rank(b) || b.localeCompare(a, "en", { numeric: true }),
  );
  const latest = data.latest?.find((s) => v.includes(s) && !rank(s));
  if (!v.length) throw Error("未能取得官方支持的版本");
  return latest ? [latest, ...v.filter((s) => s !== latest)] : v;
}
function title(t) {
  return (
    [t.vendor, t.model, t.variant].filter(Boolean).join(" ") || t.title || ""
  );
}
export const compact = (s) =>
  s
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\s_.+/-]/g, "");
export function devices(data) {
  const out = new Map();
  for (const p of Object.values(data.profiles || {})) {
    if (!targetOK(p.target) || !safe(p.id)) continue;
    const key = p.target + ":" + p.id;
    const names = [
      ...new Set(
        [
          ...(out.get(key)?.names || []),
          ...(p.titles || []).map(title),
          p.title,
        ].filter(Boolean),
      ),
    ];
    const label = names[0] || p.id;
    out.set(key, {
      key,
      id: p.id,
      target: p.target,
      label,
      names,
      search: compact([p.id, p.target, ...names].join(" ")),
    });
  }
  if (!out.size) throw Error("官方目录中没有可用设备");
  return [...out.values()].sort(
    (a, b) =>
      a.label.localeCompare(b.label, "en", { numeric: true }) ||
      a.key.localeCompare(b.key),
  );
}
export function searchDevices(list, query, platform = "") {
  const parts = query.trim().split(/\s+/).map(compact);
  return list.filter(
    (d) =>
      (!platform || platform === d.target) &&
      parts.every((s) => d.search.includes(s)),
  );
}
export function profile(doc, d) {
  const p = doc.profiles?.[d.id];
  if (!p || doc.target !== d.target)
    throw Error("设备与官方平台配置不匹配，请重新选择");
  const base = new Set();
  for (const name of [
    ...(doc.default_packages || []),
    ...(p.device_packages || []),
  ]) {
    if (name.startsWith("-")) base.delete(name.slice(1));
    else base.add(name);
  }
  return {
    ...d,
    arch: doc.arch_packages,
    revision: doc.version_code,
    linux: doc.linux_kernel,
    base: [...base],
    images: p.images || [],
  };
}
export function feeds(release, p) {
  if (!safe(p.arch) || !targetOK(p.target)) return [];
  const root = release + "/targets/" + p.target;
  const paths = ["luci", "packages", "base", "routing", "telephony"].map(
    (n) => `${release}/packages/${p.arch}/${n}/index.json`,
  );
  paths.push(root + "/packages/index.json");
  const k = p.linux;
  if (k && [k.version, String(k.release), k.vermagic].every(safe))
    paths.push(
      `${root}/kmods/${k.version}-${k.release}-${k.vermagic}/index.json`,
    );
  return paths;
}
export const validPkg = (s) =>
  typeof s === "string" && /^[a-zA-Z0-9_][\w.,+-]*$/.test(s);
export function buildRequest({
  version,
  device,
  packages,
  host,
  ip,
  size,
  filesystem,
  server,
}) {
  if (!safe(version) || !device || !targetOK(device.target) || !safe(device.id))
    throw Error("请先选择有效的系统和设备");
  const req = {
    version,
    target: device.target,
    profile: device.id,
    packages: [...new Set(packages)].sort(),
    diff_packages: false,
    client: "w-ui/1.2.0",
  };
  if (req.packages.some((p) => !validPkg(p))) throw Error("请检查软件包名称");
  if (size) {
    const max = server.max_custom_rootfs_size_mb;
    if (!max || !/^\d+$/.test(size) || Number(size) < 1 || Number(size) > max)
      throw Error(`根分区大小须为 1 至 ${max || 0} MB 的整数`);
    req.rootfs_size_mb = Number(size);
  }
  if (filesystem) {
    if (
      !device.images.some((i) => i.filesystem === filesystem) ||
      !safe(filesystem)
    )
      throw Error("该机型不提供此文件系统");
    req.filesystem = filesystem;
  }
  const lines = [];
  if (host) {
    if (!/^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$/.test(host))
      throw Error("主机名限 1 至 63 位字母、数字和中间的连字符");
    lines.push(
      `uci set system.@system[0].hostname='${host}'`,
      "uci commit system",
    );
  }
  if (ip) {
    const octets = ip.split(".");
    if (
      octets.length !== 4 ||
      octets.some((s) => !/^(0|[1-9]\d{0,2})$/.test(s) || +s > 255) ||
      ![10, 172, 192].includes(+octets[0]) ||
      (octets[0] === "172" && (+octets[1] < 16 || +octets[1] > 31)) ||
      (octets[0] === "192" && octets[1] !== "168") ||
      [0, 255].includes(+octets[3])
    )
      throw Error("请输入私有网段内的有效 LAN 主机地址");
    lines.push(`uci set network.lan.ipaddr='${ip}'`, "uci commit network");
  }
  if (lines.length) {
    if (!server.allow_defaults) throw Error("当前构建服务未开放首次启动设置");
    req.defaults = lines.concat("exit 0", "").join("\n");
    if (req.defaults.length > server.max_defaults_length)
      throw Error("超出官方脚本长度限制");
  }
  return req;
}
export function decodeBuild(status, data) {
  if (
    status === 202 &&
    typeof data.request_hash === "string" &&
    /^[\da-f]{8,128}$/i.test(data.request_hash)
  ) {
    return {
      state: "pending",
      hash: data.request_hash,
      position: data.queue_position,
      stage: data.imagebuilder_status || data.detail || "",
    };
  }
  if (status === 200 && data.bin_dir && data.images?.length) {
    const dir = String(data.bin_dir).replace(/\/+$/, "");
    if (!dir.split("/").every(safe)) throw Error("构建服务返回的下载目录无效");
    return { state: "done", dir, images: data.images };
  }
  const reason =
    typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail);
  throw Error(
    [reason || `官方服务返回 HTTP ${status}`, data.stderr?.slice(-1200)]
      .filter(Boolean)
      .join("\n"),
  );
}
export function files(os, version, target, images, dir = null) {
  const root = urls(os, version);
  if (
    !targetOK(target) ||
    !Array.isArray(images) ||
    (dir !== null && !dir.split("/").every(safe))
  )
    return [];
  const base =
    dir === null
      ? root.release + "/targets/" + target
      : root.asu + "/store/" + dir;
  return images
    .filter(
      (i) =>
        i && typeof i.name === "string" && /^[\w][\w+.,@~-]*$/.test(i.name),
    )
    .map((i) => ({
      ...i,
      url: base + "/" + encodeURIComponent(i.name),
      sha256: /^[\da-f]{64}$/i.test(i.sha256) ? i.sha256 : "",
    }));
}
// Generated only in memory for the local device. No credentials enter the ASU payload.
export function privateScript({ password, user, ppp }) {
  if (!password && !user && !ppp) throw Error("请填写需要设置的密码或拨号信息");
  if (!!user !== !!ppp) throw Error("请同时填写宽带账号和密码");
  if (password && password.length < 8) throw Error("管理密码至少需要 8 位");
  const quote = (value) => {
    if (/[\r\n\0]/.test(value)) throw Error("凭据中不能包含换行或空字符");
    return "'" + value.replaceAll("'", "'\\''") + "'";
  };
  const lines = ["#!/bin/sh", "set -eu", "umask 077"];
  if (password)
    lines.push(
      `printf '%s\\n' ${quote(password)} ${quote(password)} | passwd root`,
    );
  if (user)
    lines.push(
      "uci -q get network.wan >/dev/null || { echo 'WAN interface missing' >&2; exit 1; }",
      "uci set network.wan.proto='pppoe'",
      `uci set network.wan.username=${quote(user)}`,
      `uci set network.wan.password=${quote(ppp)}`,
      "uci commit network",
    );
  return lines.join("\n") + "\n";
}
