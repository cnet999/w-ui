import test from "node:test";
import assert from "node:assert/strict";
import {
  versions,
  devices,
  searchDevices,
  profile,
  feeds,
  urls,
  buildRequest,
  files,
  decodeBuild,
  privateScript,
  detectConflicts,
  detectProxyHints,
  imageGuide,
  firmwareSelectionTips,
  imagePurpose,
  validateExtraFile,
} from "../site/core.mjs";
const entries = devices({
  profiles: [
    { target: "x86/64", id: "generic", titles: [{ model: "PC" }] },
    {
      target: "mediatek/filogic",
      id: "generic",
      titles: [
        { model: "Model 1", vendor: "Vendor" },
        { model: "Alternate V2" },
      ],
    },
    {
      target: "mediatek/filogic",
      id: "new_board",
      titles: [{ vendor: "New", model: "Future", variant: "R3" }],
    },
    { target: "../x", id: "oops" },
  ],
});
const device = profile(
  {
    target: "x86/64",
    arch_packages: "x86_64",
    default_packages: ["base-files", "legacy"],
    profiles: {
      generic: {
        images: [{ filesystem: "ext4" }],
        device_packages: ["kmod-driver", "-legacy"],
      },
    },
  },
  entries.find((x) => x.target === "x86/64"),
);
const options = {
  device,
  version: "25.12.7",
  packages: ["luci"],
  server: {
    allow_defaults: true,
    max_defaults_length: 2000,
    max_custom_rootfs_size_mb: 1024,
  },
};
test("catalog includes new models, aliases, hardware revisions and non-unique IDs", () => {
  assert.equal(entries.length, 3);
  assert.equal(searchDevices(entries, "alternative").length, 0);
  assert.equal(
    searchDevices(entries, "alternate-v2")[0].label,
    "Vendor Model 1",
  );
  assert.equal(
    searchDevices(entries, "new R3", "mediatek/filogic")[0].id,
    "new_board",
  );
  assert.equal(searchDevices(entries, "generic").length, 2);
  assert.equal(searchDevices(entries, "generic", "x86/64").length, 1);
});
test("version defaults come from enabled branches", () => {
  assert.deepEqual(
    versions({
      latest: ["26.01.0"],
      branches: {
        a: { versions: ["SNAPSHOT", "24.10.8", "26.01.0"] },
        b: { enabled: false, versions: ["25.12.7"] },
      },
    }),
    ["26.01.0", "24.10.8", "SNAPSHOT"],
  );
  assert.equal(
    urls("immortalwrt", "SNAPSHOT").release,
    "https://downloads.immortalwrt.org/snapshots",
  );
  assert.throws(() => urls("bad", "x"));
});
test("profiles preserve platform defaults and device drivers", () => {
  assert.deepEqual(device.base, ["base-files", "kmod-driver"]);
  assert.ok(
    feeds("https://example.test", device).includes(
      "https://example.test/packages/x86_64/luci/index.json",
    ),
  );
  assert.throws(() => profile({ target: "different" }, device));
});
test("public requests include only selected additions, not personal credentials", () => {
  const req = buildRequest({
    ...options,
    size: "512",
    ip: "192.168.20.1",
    host: "router-1",
    filesystem: "ext4",
    password: "sample",
    user: "secret",
    ppp: "private",
  });
  assert.equal(req.rootfs_size_mb, 512);
  assert.equal(req.diff_packages, false);
  assert.deepEqual(req.packages, ["luci"]);
  assert.match(req.defaults, /router-1/);
  assert.doesNotMatch(JSON.stringify(req), /sample|secret|private/);
  assert.ok(!Object.hasOwn(buildRequest(options), "defaults"));
});
test("validation applies official limits and rejects invalid settings", () => {
  for (const arg of [
    { host: "a';echo" },
    { ip: "10.255.0.256" },
    { ip: "192.168.0.0" },
    { ip: "127.0.0.1" },
    { size: "0" },
    { size: "1025" },
    { filesystem: "squashfs" },
    { packages: ["-busybox"] },
    { host: "foo", server: { allow_defaults: false } },
  ]) {
    assert.throws(() => buildRequest({ ...options, ...arg }));
  }
});
test("ASU states and link origin", () => {
  const data = decodeBuild(202, {
    request_hash: "1".repeat(64),
    queue_position: 5,
  });
  assert.equal(data.position, 5);
  assert.equal(data.state, "pending");
  assert.throws(
    () => decodeBuild(500, { detail: "invalid package" }),
    /invalid package/,
  );
  const ok = decodeBuild(200, {
    bin_dir: "a4/bb",
    images: [{ name: "test.img.gz" }, { name: "../../oops" }],
  });
  const list = files("openwrt", "25.12.7", "x86/64", ok.images, ok.dir);
  assert.equal(list.length, 1);
  assert.equal(
    list[0].url,
    "https://sysupgrade.openwrt.org/store/a4/bb/test.img.gz",
  );
  assert.equal(
    files("openwrt", "25.12.7", "x86/64", ok.images)[0].url,
    "https://downloads.openwrt.org/releases/25.12.7/targets/x86/64/test.img.gz",
  );
  assert.throws(() =>
    decodeBuild(200, { bin_dir: "../outside", images: ok.images }),
  );
});
test("local setup script quotes input and requires complete credentials", () => {
  assert.throws(() => privateScript({ user: "user" }));
  assert.throws(() => privateScript({ ppp: "x", user: "a\nb" }));
  const script = privateScript({
    password: "abcdefgh'",
    user: "a'b",
    ppp: "abc$def",
  });
  assert.ok(script.includes("'a'\\''b'"));
  assert.ok(script.includes("'abc$def'"));
  assert.ok(!script.includes("https:"));
});
test("supports safe package exclusions, conflict detection, custom scripts, extra files and image purpose", () => {
  const req = buildRequest({
    ...options,
    packages: ["-dnsmasq", "dnsmasq-full", "luci"],
    custom_script: "uci set system.@system[0].zonename='Asia/Shanghai'\nuci commit system",
  });
  assert.deepEqual(req.packages, ["-dnsmasq", "dnsmasq-full", "luci"]);
  assert.match(req.defaults, /Asia\/Shanghai/);
  assert.match(req.defaults, /exit 0\n$/);
  const conflicts = detectConflicts(["dnsmasq-full"], ["base-files", "dnsmasq"]);
  assert.equal(conflicts.length, 1);
  assert.equal(conflicts[0].conflict, "dnsmasq");
  assert.equal(
    detectConflicts(["dnsmasq-full", "-dnsmasq"], ["base-files", "dnsmasq"]).length,
    0,
  );
  assert.match(imagePurpose("openwrt-25.12.7-x86-64-generic-ext4-combined-efi.img.gz"), /UEFI/);
  assert.match(imagePurpose("openwrt-sysupgrade.bin"), /升级刷机/);
  assert.equal(validateExtraFile("/etc/banner", "hello").path, "/etc/banner");
  assert.throws(() => validateExtraFile("/etc/../passwd", "x"));
  assert.throws(() => validateExtraFile("/tmp/evil", "x"));
  const hints = detectProxyHints(
    ["luci-app-passwall2"],
    ["base-files", "dnsmasq"],
    ["dnsmasq-full"],
  );
  assert.equal(hints.length, 1);
  assert.equal(hints[0].canAddFull, true);
  const g1 = imageGuide({ name: "openwrt-x86-64-generic-squashfs-combined-efi.img.gz", type: "combined-efi", filesystem: "squashfs" });
  assert.equal(g1.recommended, true);
  assert.match(g1.detail, /UEFI/);
  const tips = firmwareSelectionTips([
    { name: "openwrt-squashfs-sysupgrade.bin", type: "sysupgrade", filesystem: "squashfs" },
    { name: "openwrt-ext4-sysupgrade.bin", type: "sysupgrade", filesystem: "ext4" },
    { name: "openwrt-squashfs-factory.bin", type: "factory", filesystem: "squashfs" },
  ]);
  assert.ok(tips.some((t) => t.includes("SquashFS vs EXT4")));
  assert.ok(tips.some((t) => t.includes("factory")));
});
