// Exercise panel interactions in a real browser with an isolated local queue and catalog.
const { chromium } = require("playwright-core");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const assert = require("node:assert/strict");
const fs = require("node:fs");
(async () => {
  const proc = spawn(
    process.env.PYTHON || "python",
    ["server.py", "--preview", "--port", "0"],
    { stdio: ["ignore", "pipe", "inherit"] },
  );
  let browser;
  try {
    const [base, , pw] = (await once(proc.stdout, "data"))[0]
      .toString()
      .trim()
      .split(/\s+/);
    browser = await chromium.launch({
      headless: true,
      channel: process.env.CHANNEL || "msedge",
    });
    const page = await browser.newPage({
      viewport: { width: 1380, height: 884 },
    });
    page.setDefaultTimeout(11000);
    const jobs = [],
      errors = [],
      posts = [];
    let cache = [],
      builds = 0,
      log = "第 1/3 次请求 · sha256sums\nHTTP 206 · <script>test</script>";
    const image = {
      name: "test-image.img.gz",
      type: "combined-efi",
      size: 20500000,
      sha256: "a".repeat(64),
      filesystem: "ext4",
    };
    const device = {
      target: "x86/64",
      id: "generic",
      titles: [{ model: "Generic x86/64" }],
      images: [image],
    };
    const info = {
      version_number: "25.12.7",
      target: "x86/64",
      profiles: { generic: device },
      arch_packages: "x86_64",
    };
    page.on("pageerror", (err) => errors.push(err.message));
    page.on("dialog", (dialog) => dialog.accept());
    await page.route("**/*", async (route) => {
      const req = route.request(),
        url = new URL(req.url()),
        path = url.pathname;
      if (url.origin !== base) {
        if (req.method() !== "GET") {
          posts.push(path);
          return route.abort();
        }
        let json = {
          packages: { "luci-app-ddns": {}, "luci-app-ttyd": {}, luci: {} },
        };
        if (path.endsWith("/overview"))
          json = {
            branches: { stable: { versions: ["25.12.7"] } },
            server: { allow_defaults: true, max_custom_rootfs_size_mb: 1024 },
          };
        if (path.endsWith("overview.json") || path.endsWith("profiles.json"))
          json = info;
        if (path.endsWith("/stats")) json = { queue_length: 30 };
        return route.fulfill({ json });
      }
      if (path === "/api/session") {
        const response = await route.fetch(),
          data = await response.json();
        return route.fulfill({ response, json: { ...data, preview: false } });
      }
      if (!path.startsWith("/api/") || path === "/api/account")
        return route.continue();
      if (path === "/api/status")
        return route.fulfill({
          json: {
            jobs,
            caches: cache,
            free: 31000000000,
            total: 42000000000,
            reason: "",
          },
        });
      if (path === "/api/settings") {
        if (req.method() === "GET")
          return route.fulfill({
            json: {
              mirror_openwrt: "",
              mirror_immortalwrt: "",
              proxy: "",
              catalog_proxy: false,
              verify_gpg: false,
              webhook_url: "",
              keep_jobs: 0,
              keep_days: 0,
            },
          });
        return route.fulfill({ json: req.postDataJSON() });
      }
      if (path === "/api/system")
        return route.fulfill({
          json: {
            version: "1.3.0",
            system: "Linux",
            machine: "x86_64",
            cpu_count: 4,
            mem_total: 8 * 1024 ** 3,
            mem_available: 4 * 1024 ** 3,
            tools: { make: true, tar: true, zstd: true, gpg: true },
            dirs: [{ path: "/var/lib/w-ui-builder/work", exists: true, exec: true, free: 31000000000 }],
          },
        });
      if (path === "/api/cancel") {
        const d = req.postDataJSON();
        const target = jobs.find((j) => j.id === d.id);
        if (target) target.state = "cancelled";
        return route.fulfill({ json: { id: d.id, state: "cancelled" } });
      }
      if (path === "/api/cleanup")
        return route.fulfill({ json: { removed: 0, freed: 0 } });
      if (path === "/api/webhook-test")
        return route.fulfill({ json: { ok: true } });
      if (path === "/api/update-check")
        return route.fulfill({
          json: { current: "1.4.0", latest: "v1.4.0", has_update: false, url: "https://github.com/cnet999/w-ui/releases" },
        });
      if (path === "/api/packages")
        return route.fulfill({ json: { packages: [] } });
      if (path === "/api/feed-packages")
        return route.fulfill({ json: { feeds: [], packages: {}, local_files: [] } });
      if (path.startsWith("/api/log/")) {
        const current = jobs.find((j) => path.endsWith(j.id));
        return route.fulfill({
          json: { text: log, state: current.state, stage: current.stage },
        });
      }
      const data = req.postDataJSON();
      if (!req.headers()["x-wui-csrf"]) errors.push("no csrf");
      const id = String(jobs.length + 1).repeat(32);
      const job = {
        id,
        time: Date.now(),
        request: { packages: [], ...data },
        state: "done",
        images: [],
        kind: path.slice(5),
      };
      if (path === "/api/preload") {
        job.state = "running";
        job.stage = "下载 ImageBuilder";
        job.progress = {
          name: "openwrt-imagebuilder-25.12.7-x86-64.Linux-x86_64.tar.zst",
          total: 40 * 1024 ** 2,
          received: 15 * 1024 ** 2,
          threads: 4,
          rate: 2 * 1024 ** 2,
          updated: Date.now(),
          phase: "reading",
        };
        cache = [
          {
            key: "openwrt-25.12.7-x86-64",
            size: 39793978,
            busy: false,
            ready: true,
          },
        ];
        jobs.unshift(job);
      } else if (path === "/api/build") {
        builds++;
        if (builds === 1) {
          job.state = "failed";
          job.error = "未找到匹配的构建工具";
        } else job.images = [image];
        jobs.unshift(job);
      } else if (path === "/api/clear") cache = [];
      else if (path === "/api/delete")
        jobs.splice(
          jobs.findIndex((j) => j.id === data.id),
          1,
        );
      else errors.push("unexpected call: " + path);
      return route.fulfill({ json: { id } });
    });
    await page.goto(base);
    await page.fill("#secret", pw);
    await page.click('button[type="submit"]');
    await page.click('[data-mode="local"]');
    await page.click("#prepare");
    await page.click("#submitLocal");
    fs.mkdirSync(".local", { recursive: true });
    await page.waitForSelector("#localJobs progress");
    assert.match(
      await page.innerText(".transfer"),
      /37\.5%[\s\S]*15.0 MiB[\s\S]*2.0 MiB\/s[\s\S]*4 线程/,
    );
    await page.screenshot({
      animations: "disabled",
      path: ".local/transfer.png",
    });
    await page.click('[data-local-do="log"]');
    await page.waitForSelector("#saveLog:enabled");
    assert.equal(await page.innerText("#logText"), log);
    assert.equal(await page.locator("#logText script").count(), 0);
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      page.click("#saveLog"),
    ]);
    assert.equal(fs.readFileSync(await download.path(), "utf8"), log);
    await page.setViewportSize({ width: 340, height: 720 });
    assert.ok(
      await page.evaluate(
        () =>
          document.body.scrollWidth <= innerWidth &&
          document.querySelector("dialog").scrollWidth <= innerWidth,
      ),
    );
    log += "\n单段重试";
    jobs[0].progress = {
      ...jobs[0].progress,
      total: null,
      threads: 1,
      received: 20 * 1024 ** 2,
    };
    await page.waitForFunction(() =>
      document.getElementById("logText").textContent.endsWith("单段重试"),
    );
    await page.waitForSelector("#localJobs progress:not([value])");
    await page.waitForSelector("#logTransfer progress:not([value])");
    await page.screenshot({
      animations: "disabled",
      path: ".local/log-mobile.png",
    });
    jobs[0].state = "done";
    jobs[0].stage = "已完成";
    log += "\nSHA-256 校验通过";
    await page.waitForFunction(() =>
      document.getElementById("logText").textContent.endsWith("校验通过"),
    );
    await page.click("#close");
    await page.setViewportSize({ width: 1380, height: 884 });
    await page.waitForSelector("#localJobs .done");
    await page.click('[data-page="cache"]');
    await page.waitForSelector("[data-clear]");
    fs.mkdirSync(".local", { recursive: true });
    await page.screenshot({ animations: "disabled", path: ".local/cache.png" });
    await page.click("[data-page=custom]");
    await page.click('[data-pkg="luci-app-ddns"]');
    await page.fill("#host", "router-02");
    await page.fill("#ip", "192.168.8.1");
    await page.selectOption("#fs", "ext4");
    await page.fill("#size", "512");
    await page.click("#build");
    await page.click("#submitLocal");
    await page.waitForSelector("#localJobs .failed");
    await page.click('[data-local-do="switch"]');
    await page.waitForSelector("#submit");
    assert.equal(await page.inputValue("#host"), "router-02");
    assert.equal(await page.inputValue("#ip"), "192.168.8.1");
    assert.equal(await page.inputValue("#size"), "512");
    assert.match(await page.innerText("#dialogBody"), /luci-app-ddns/);
    await page.click("#close");
    await page.click("[data-mode=local]");
    await page.click("#build");
    await page.click("#submitLocal");
    await page.click('[data-local-do="get"]');
    assert.equal(
      await page.getAttribute(".file a", "href"),
      "./api/download/" + "3".repeat(32) + "/0",
    );
    await page.click("#close");
    await page.click("[data-page=cache]");
    await page.click("[data-clear]");
    await page.waitForSelector("#cacheList .empty");
    assert.equal(jobs[0].images.length, 1);
    await page.reload();
    await page.click("[data-page=history]");
    await page.waitForSelector('[data-local-do="get"]');
    await page.screenshot({
      animations: "disabled",
      path: ".local/history.png",
    });
    await page.locator("[data-local-do=delete]").first().click();
    await page.waitForSelector('[data-local-do="get"]', { state: "detached" });
    assert.equal(jobs.length, 2);
    await page.click("[data-page=settings]");
    await page.screenshot({
      animations: "disabled",
      path: ".local/settings.png",
    });
    for (const width of [320, 390, 610, 761, 835, 1050, 1270]) {
      await page.setViewportSize({ width, height: 850 });
      for (const view of ["cache", "history", "settings"]) {
        await page.click("[data-page=" + view + "]");
        assert.ok(
          await page.evaluate(() => document.body.scrollWidth <= innerWidth),
          "overflow in " + view + " at " + width,
        );
      }
    }
    await page.fill("#loginName", "panel-owner");
    await page.fill("#oldPassword", pw);
    await page.fill("#newPassword", "local-browser-test");
    await page.fill("#confirmPassword", "local-browser-test");
    await page.click("#saveAccount");
    await page.waitForFunction(
      () => document.getElementById("identity").textContent === "panel-owner",
    );
    await page.reload();
    await page.waitForSelector("#account");
    await page.click("#account");
    await page.waitForSelector("#secret");
    await page.fill("#name", "panel-owner");
    await page.fill("#secret", "local-browser-test");
    await page.click("button[type=submit]");
    await page.waitForSelector("#account");
    assert.deepEqual(posts, []);
    assert.deepEqual(errors, []);
    console.log(
      "PASS: preload, local build, manual fallback with settings, download links, cache/firmware deletion, responsive layout, rename and new login",
    );
  } finally {
    if (browser) await browser.close();
    proc.kill();
  }
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
