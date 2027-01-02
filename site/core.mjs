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
export const PROTECTED_PACKAGES = new Set([
  "busybox",
  "base-files",
  "libc",
  "libgcc1",
  "kernel",
  "procd",
  "ubox",
  "ubus",
  "uci",
  "netifd",
  "opkg",
  "apk-mbedtls",
  "apk-openssl",
  "fstools",
  "mtd",
  "dropbear",
]);
export const PACKAGE_CONFLICTS = [
  { pkg: "dnsmasq-full", conflicts: ["dnsmasq"] },
  {
    pkg: "wpad-openssl",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  {
    pkg: "wpad-wolfssl",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  {
    pkg: "wpad-mbedtls",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  {
    pkg: "wpad-mesh-openssl",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  {
    pkg: "wpad-mesh-wolfssl",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  {
    pkg: "wpad-mesh-mbedtls",
    conflicts: [
      "wpad-basic-mbedtls",
      "wpad-basic-wolfssl",
      "wpad-basic-openssl",
      "wpad-basic",
      "wpad-mini",
    ],
  },
  { pkg: "odhcpd", conflicts: ["odhcpd-ipv6only"] },
];
export function detectConflicts(selected, base) {
  const sel = new Set(selected);
  const baseSet = new Set(base || []);
  const out = [];
  for (const rule of PACKAGE_CONFLICTS) {
    if (!sel.has(rule.pkg)) continue;
    for (const c of rule.conflicts) {
      if (baseSet.has(c) && !sel.has("-" + c)) {
        out.push({ selected: rule.pkg, conflict: c });
      }
    }
  }
  return out;
}
export const PROXY_DNSMASQ_APPS = new Set([
  "luci-app-passwall",
  "luci-app-passwall2",
  "luci-app-openclash",
  "luci-app-nikki",
]);
export function detectProxyHints(selected, base, available) {
  const sel = new Set(selected);
  const baseSet = new Set(base || []);
  const avail = new Set(available || []);
  if (!baseSet.has("dnsmasq") || sel.has("-dnsmasq") || sel.has("dnsmasq-full"))
    return [];
  const matched = [...PROXY_DNSMASQ_APPS].filter((p) => sel.has(p));
  if (!matched.length) return [];
  return [
    {
      apps: matched,
      canAddFull: avail.has("dnsmasq-full"),
    },
  ];
}
export function imageGuide(item) {
  const name = String(item?.name || "").toLowerCase();
  const type = String(item?.type || "").toLowerCase();
  const fs = String(item?.filesystem || "").toLowerCase();
  const text = `${type} ${name}`;
  const isSquash = fs === "squashfs" || text.includes("squashfs");
  const isExt4 = fs === "ext4" || text.includes("ext4");
  if (text.includes("combined-efi")) {
    if (isExt4)
      return {
        badge: "x86 UEFI 完整盘（EXT4）",
        recommended: false,
        rank: 1,
        detail:
          "适用于支持 UEFI 的软路由/虚拟机。EXT4 分区读写灵活、便于扩容装 Docker，但不支持一键恢复出厂设置。",
      };
    return {
      badge: "推荐 · x86 UEFI 完整盘",
      recommended: true,
      rank: 0,
      detail:
        "适用于大多数现代 x86 软路由与虚拟机（UEFI 启动）。SquashFS 只读底包，改错配置可一键恢复出厂，日常最稳妥。",
    };
  }
  if (text.includes("combined")) {
    if (isExt4)
      return {
        badge: "x86 传统 BIOS 完整盘（EXT4）",
        recommended: false,
        rank: 3,
        detail:
          "适用于仅支持传统 Legacy BIOS 启动的老主板；EXT4 便于扩容分区，不支持一键恢复出厂。",
      };
    return {
      badge: "x86 传统 BIOS 完整盘",
      recommended: false,
      rank: 2,
      detail:
        "适用于仅支持传统 Legacy BIOS 的老式 x86 主板；SquashFS 支持一键恢复出厂设置。",
    };
  }
  if (text.includes("sysupgrade")) {
    if (isExt4)
      return {
        badge: "升级 / 写盘镜像（EXT4）",
        recommended: false,
        rank: 1,
        detail:
          "适合 ARM 软路由（如 R5S/R4S）写盘或已有系统升级；EXT4 方便扩容根分区，不支持一键恢复出厂。",
      };
    return {
      badge: "推荐 · 升级刷机包",
      recommended: true,
      rank: 0,
      detail:
        "已安装 OpenWrt / ImmortalWrt 时在网页「备份与升级」直接上传（ARM/TF 卡设备也常用此包写盘）。SquashFS 支持恢复出厂。",
    };
  }
  if (text.includes("factory")) {
    return {
      badge: "首次刷机（原厂转刷）",
      recommended: false,
      rank: 2,
      detail:
        "路由器当前仍为厂商原厂固件、首次刷入 OpenWrt 时使用；如果已经是 OpenWrt/ImmortalWrt 请改选 sysupgrade。",
    };
  }
  if (text.includes("initramfs")) {
    return {
      badge: "内存临时镜像（仅过渡/救砖）",
      recommended: false,
      rank: 8,
      detail:
        "仅运行在内存中，断电重启会丢失全部配置！只用于首次过渡引导或救砖，日常使用请刷入 sysupgrade。",
    };
  }
  if (text.includes("rootfs")) {
    return {
      badge: "仅根文件系统（容器/高级）",
      recommended: false,
      rank: 9,
      detail:
        "不含内核与引导分区，仅用于 Docker 容器或手动制作磁盘镜像，常规路由器刷机请勿选此文件。",
    };
  }
  return {
    badge: isSquash ? "SquashFS 镜像" : isExt4 ? "EXT4 镜像" : "固件镜像",
    recommended: false,
    rank: 5,
    detail: "请结合该机型的官方安装文档核对启动方式与刷写步骤。",
  };
}
export function firmwareSelectionTips(items) {
  const texts = (items || []).map(
    (i) => `${i?.type || ""} ${i?.name || ""} ${i?.filesystem || ""}`.toLowerCase(),
  );
  const has = (kw) => texts.some((t) => t.includes(kw));
  const tips = [];
  if (has("combined-efi") || has("combined")) {
    tips.push(
      "x86 软路由 / 虚拟机新装：UEFI 主板选「combined-efi」（推荐），老式传统 BIOS 选「combined」。",
    );
  }
  if (has("sysupgrade")) {
    tips.push(
      "已有 OpenWrt / ImmortalWrt 升级：选「sysupgrade」直接在后台「系统 → 备份与升级」上传。",
    );
  }
  if (has("factory")) {
    tips.push(
      "从原厂固件首次刷机：优先选「factory」（部分机型需先刷 initramfs 过渡再升级 sysupgrade）。",
    );
  }
  if (has("squashfs") && has("ext4")) {
    tips.push(
      "SquashFS vs EXT4：日常稳定推荐 SquashFS（支持一键恢复出厂）；需要大空间装 Docker 或手动调整分区可选 EXT4。",
    );
  }
  if (has("initramfs") || has("rootfs")) {
    tips.push(
      "避坑提醒：「initramfs」重启不保存配置，「rootfs」不含内核引导，普通长期使用不要单独刷这两个。",
    );
  }
  return tips;
}
export function imagePurpose(name, type = "") {
  return imageGuide({ name, type }).badge;
}
export function validateExtraFile(path, content) {
  if (
    typeof path !== "string" ||
    !/^\/(?:etc|root|usr\/share|www)(?:\/[A-Za-z0-9._-]+)+$/.test(path) ||
    path.split("/").includes("..")
  )
    throw Error("文件路径须位于 /etc、/root、/usr/share 或 /www 下，不能包含 ..");
  if (typeof content !== "string" || content.includes("\0"))
    throw Error("文件内容须为纯文本且不能包含空字符");
  const size = new TextEncoder().encode(content).length;
  if (size > 64 * 1024) throw Error("单个注入文件不能超过 64 KiB");
  return { path, content: content.replaceAll("\r\n", "\n"), size };
}
export const validPkg = (s, allowRemove = false) => {
  if (typeof s !== "string") return false;
  if (allowRemove && s.startsWith("-")) {
    const bare = s.slice(1);
    return (
      /^[a-zA-Z0-9_][\w.,+-]*$/.test(bare) && !PROTECTED_PACKAGES.has(bare)
    );
  }
  return /^[a-zA-Z0-9_][\w.,+-]*$/.test(s);
};
export function buildRequest({
  version,
  device,
  packages,
  host,
  ip,
  size,
  filesystem,
  custom_script = "",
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
    client: "w-ui/1.4.0",
  };
  if (req.packages.some((p) => !validPkg(p, true)))
    throw Error("请检查软件包名称（不可移除核心系统包）");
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
  if (custom_script) {
    if (typeof custom_script !== "string" || custom_script.includes("\0"))
      throw Error("自定义启动脚本包含非法字符");
    const cleaned = custom_script.replaceAll("\r\n", "\n").trim();
    if (cleaned) lines.push(cleaned);
  }
  if (lines.length) {
    if (!server.allow_defaults) throw Error("当前构建服务未开放首次启动设置");
    const scriptText = lines.join("\n");
    req.defaults = /\bexit\s+\d+\s*$/m.test(scriptText)
      ? scriptText + "\n"
      : scriptText + "\nexit 0\n";
    if (
      server.max_defaults_length &&
      req.defaults.length > server.max_defaults_length
    )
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
      purpose: i.purpose || imagePurpose(i.name, i.type),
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
