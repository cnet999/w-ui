// Playwright intercepts all browser requests. The only network hop is to the local test panel.
const http = require("node:http");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const assert = require("node:assert/strict");
const { chromium } = require("playwright-core");

async function testProxy(
  browser,
  origin,
  backend,
  password,
  preserveHost,
  withProto,
) {
  const page = await browser.newPage();
  page.setDefaultTimeout(18000);
  const actions = [];
  if (process.env.DEBUG_PROXY) {
    page.on("requestfailed", (r) =>
      console.log("failed", r.url(), r.failure()?.errorText),
    );
    page.on("framenavigated", (f) => console.log("navigation", f.url()));
  }
  await page.route("**/*", async (route) => {
    const r = route.request(),
      url = new URL(r.url());
    if (url.origin !== origin) return route.abort();
    const incoming = await r.allHeaders();
    const headers = { host: preserveHost ? url.host : backend.host };
    for (const key of [
      "content-type",
      "origin",
      "cookie",
      "sec-fetch-site",
      "x-w-ui",
      "x-wui-csrf",
    ]) {
      if (incoming[key]) headers[key] = incoming[key];
    }
    if (withProto) headers["x-forwarded-proto"] = url.protocol.slice(0, -1);
    const body = r.postDataBuffer();
    if (body) headers["content-length"] = String(body.length);
    const result = await new Promise((resolve, reject) => {
      const req = http.request(
        {
          hostname: "127.0.0.1",
          port: backend.port,
          path: url.pathname,
          headers,
          method: r.method(),
        },
        (res) => {
          const chunks = [];
          res.on("data", (c) => chunks.push(c));
          res.on("end", () =>
            resolve({
              status: res.statusCode,
              body: Buffer.concat(chunks),
              headers: Object.fromEntries(
                Object.entries(res.headers).map(([k, v]) => [
                  k,
                  Array.isArray(v) ? v[0] : v,
                ]),
              ),
            }),
          );
        },
      );
      req.on("error", reject);
      req.end(body);
    });
    if (r.method() === "POST") actions.push([url.pathname, result.status]);
    if (process.env.DEBUG_PROXY)
      console.log(r.method(), url.pathname, result.status, !!headers.cookie);
    return route.fulfill(result);
  });
  try {
    await page.goto(origin + "/");
    await page.fill("#secret", password);
    await page.click('button[type="submit"]', { noWaitAfter: true });
    await page.waitForSelector("#account");
    assert.equal(new URL(page.url()).origin, origin);
    const session = (await page.context().cookies()).find(
      (c) => c.name === "wui_session",
    );
    assert.ok(session?.httpOnly);
    assert.equal(session.secure, origin.startsWith("https:"));
    await page.click('[data-page="settings"]');
    await page.fill("#oldPassword", password);
    await page.fill("#newPassword", password);
    await page.fill("#confirmPassword", password);
    await page.click("#saveAccount");
    await page.waitForSelector("#toast");
    assert.match(await page.innerText("#toast"), /已保存/);
    const rotated = (await page.context().cookies()).find(
      (c) => c.name === "wui_session",
    );
    assert.notEqual(rotated.value, session.value);
    assert.equal(new URL(page.url()).origin, origin);
    await page.reload();
    await page.click("#account");
    await page.waitForSelector("#secret");
    assert.deepEqual(actions, [
      ["/login", 303],
      ["/api/account", 200],
      ["/logout", 204],
    ]);
    console.log(
      "PASS",
      origin,
      preserveHost ? "preserve Host" : "rewrite Host",
      withProto ? "with proto" : "no proto",
    );
  } finally {
    await page.close();
  }
}
(async () => {
  const child = spawn(
    process.env.PYTHON || "python",
    ["server.py", "--preview", "--port", "0"],
    { stdio: ["ignore", "pipe", "inherit"] },
  );
  let browser;
  try {
    const [address, , password] = (await once(child.stdout, "data"))[0]
      .toString()
      .trim()
      .split(/\s+/);
    const backend = new URL(address);
    assert.equal(backend.hostname, "127.0.0.1");
    browser = await chromium.launch({
      channel: process.env.CHANNEL || "msedge",
      headless: true,
    });
    const urls = [
      ["https://panel.example.test:8888", true, true],
      ["https://another.example.test:12345", false, false],
      ["http://127.0.0.1:8090", false, true],
    ];
    for (const args of urls) {
      await testProxy(browser, args[0], backend, password, ...args.slice(1));
      await new Promise((resolve) => setTimeout(resolve, 1050));
    }
  } finally {
    if (browser) await browser.close();
    child.kill();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
