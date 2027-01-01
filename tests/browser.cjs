// Optional end-to-end check. Live mode performs read-only catalog requests; all builds are intercepted.
const { chromium } = require("playwright-core");
const fs = require("node:fs"),
  assert = require("node:assert/strict"),
  { spawn } = require("node:child_process");
const { once } = require("node:events");
(async () => {
  const child = spawn(
    process.env.PYTHON || "python",
    ["server.py", "--preview", "--port", "0"],
    { stdio: ["ignore", "pipe", "inherit"] },
  );
  let browser;
  try {
    const [base, user, pw] = (await once(child.stdout, "data"))[0]
      .toString()
      .trim()
      .split(/\s+/);
    assert.equal(user, "admin");
    const errors = [];
    const params = { headless: true, channel: process.env.CHANNEL || "msedge" };
    browser = await chromium.launch(params);
    const page = await browser.newPage({
      viewport: { width: 1440, height: 980 },
      acceptDownloads: true,
    });
    page.setDefaultTimeout(15000);
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("console", (m) => {
      if (m.type() === "error") console.log(m.text().slice(0, 250));
    });
    let sent = 0,
      polled = 0,
      request;
    await page.route("https://**/*", async (r) => {
      const u = new URL(r.request().url());
      if (u.pathname.startsWith("/api/v1/build")) {
        if (r.request().method() === "POST") {
          sent++;
          request = r.request().postDataJSON();
          return r.fulfill({
            status: 202,
            json: { request_hash: "a".repeat(64), queue_position: 2 },
          });
        }
        polled++;
        return r.fulfill({
          status: 200,
          json: {
            images: [
              {
                name: "test.img.gz",
                filesystem: "ext4",
                type: "combined-efi",
                sha256: "3".repeat(64),
              },
            ],
            bin_dir: u.pathname.endsWith("b".repeat(64))
              ? "b".repeat(64)
              : "f4/ea/demo",
            version_number: request.version,
            target: request.target,
            id: request.profile,
          },
        });
      }
      if (r.request().method() !== "GET") return r.abort();
      if (!process.env.FIXTURES) return r.continue();
      const name =
        u.hostname.split(".")[1] +
        "-" +
        u.pathname.replace(/^\/(releases\/[^/]+\/)?/, "").replaceAll("/", "-") +
        ".json";
      const path = ".local/" + name;
      return r.fulfill({
        contentType: "application/json",
        body: fs.existsSync(path) ? fs.readFileSync(path) : '{"packages":{}}',
      });
    });
    await page.goto(base);
    await page.fill("#secret", pw);
    await page.click("button[type=submit]");
    await page.waitForSelector("#build:enabled", { timeout: 75000 });
    await page.waitForSelector('[data-pkg="luci-app-ddns"]', {
      timeout: 50000,
    });
    console.log(
      "OpenWrt",
      await page.innerText("#count"),
      await page.innerText("#target"),
    );
    fs.mkdirSync(".local", { recursive: true });
    await page.screenshot({ path: ".local/main.png", animations: "disabled" });
    await page.click("#download");
    const url = await page.locator(".file a").first().getAttribute("href");
    assert.match(
      url,
      /^https:\/\/downloads\.openwrt\.org\/releases\/.*\/targets\/x86\/64\//,
    );
    await page.click("#close");
    await page.click("#choose");
    await page.fill("#q", "ax3000t");
    await page
      .locator(".item")
      .filter({ hasText: "xiaomi_mi-router-ax3000t" })
      .first()
      .click();
    await page.waitForSelector("#build:enabled", { timeout: 45000 });
    assert.equal(await page.innerText("#target"), "mediatek/filogic");
    await page.click("[data-os=immortalwrt]");
    await page.waitForSelector("#build:enabled", { timeout: 75000 });
    console.log(
      "ImmortalWrt",
      await page.innerText("#count"),
      await page.innerText("#target"),
    );
    await page.click("#choose");
    await page.fill("#q", "NanoPi R4S");
    await page.locator(".item").first().click();
    await page.waitForSelector("#build:enabled", { timeout: 45000 });
    await page.fill("#ip", "192.168.19.1");
    await page.fill("#host", "router-01");
    await page.click("summary");
    await page.fill("#packageName", "luci-app-ddns");
    await page.click("#manual button");
    await page.click("#build");
    await page.click("#submit");
    await page.waitForSelector(".pending");
    assert.equal(sent, 1);
    assert.equal(request.target, "rockchip/armv8");
    assert.match(request.profile, /nanopi-r4s/);
    assert.ok(request.packages.includes("luci-app-ddns"));
    assert.match(request.defaults, /192\.168\.19\.1/);
    await page.reload();
    await page.click("[data-page=history]");
    await page.waitForSelector(".done");
    assert.equal(polled, 1);
    await page.click("[data-do=get]");
    assert.equal(
      await page.getAttribute(".file a", "href"),
      "https://sysupgrade.immortalwrt.org/store/f4/ea/demo/test.img.gz",
    );
    await page.click("#close");
    await page.click("#recover");
    await page.fill(
      "#taskLink",
      "https://example.org/api/v1/build/" + "b".repeat(64),
    );
    await page.click("#recoverForm button");
    assert.match(await page.innerText("#linkError"), /官方任务地址/);
    await page.fill(
      "#taskLink",
      "https://sysupgrade.immortalwrt.org/api/v1/build/" + "b".repeat(64),
    );
    await page.click("#recoverForm button");
    await page.waitForSelector('[data-job="0"] .done');
    assert.equal(polled, 2);
    assert.equal(sent, 1);
    await page.locator('[data-job="0"] [data-do="get"]').click();
    assert.ok(
      (await page.getAttribute(".file a", "href")).includes("b".repeat(64)),
    );
    await page.click("#close");
    await page.click("[data-page=private]");
    await page.fill("#password", "sample-test-only");
    const download = page.waitForEvent("download");
    await page.click("#privateForm button");
    await (await download).delete();
    assert.equal(sent, 1);
    assert.ok(
      !(await page.evaluate(() =>
        JSON.stringify(localStorage).includes("sample-test-only"),
      )),
    );
    await page.click("[data-page=custom]");
    await page.waitForSelector("#build:enabled", { timeout: 60000 });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForSelector('[data-pkg="luci-app-ddns"]', {
      timeout: 50000,
    });
    await page.screenshot({
      path: ".local/mobile.png",
      animations: "disabled",
    });
    for (const width of [320, 390, 750, 900, 1080, 1280]) {
      await page.setViewportSize({ width, height: 820 });
      assert.ok(
        await page.evaluate(() => document.body.scrollWidth <= innerWidth),
        "overflow: " + width,
      );
    }
    await page.click("#theme");
    await page.screenshot({ path: ".local/dark.png", animations: "disabled" });
    await page.click("#account");
    await page.waitForSelector("#secret");
    assert.deepEqual(errors, []);
    console.log("Browser checks passed, no external builds submitted.");
  } finally {
    if (browser) await browser.close();
    child.kill();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
