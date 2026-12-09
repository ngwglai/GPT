import { test, expect } from "@playwright/test";
import { MAP_PLAYLISTS } from "../src/data/audio";
import { expectPreparedTrack } from "./preparedMusic";
test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });
test.setTimeout(90000);
test("关键图片校验失败阻止进入，原地仅重试失败资源", async ({ page }) => {
  let bad = true,
    attempts = 0;
  await page.route("**/assets/ui/world.webp*", async (route) => {
    attempts++;
    if (bad)
      await route.fulfill({ body: "broken webp", contentType: "image/webp" });
    else await route.continue();
  });
  await page.goto("/");
  await expect(page.locator("#startup button")).toBeVisible();
  expect(attempts).toBe(2);
  expect(await page.locator("progress").evaluate((p) => p.value < p.max)).toBe(
    true,
  );
  await expect(page.locator(".shell")).toHaveCount(0);
  const before = await page.evaluate(() => performance.timeOrigin);
  const repeated: string[] = [];
  page.on("request", (req) => {
    if (/^https?:.*\.(webp|mp3)\?/.test(req.url()))
      repeated.push(new URL(req.url()).pathname);
  });
  bad = false;
  await page.locator("#startup button").click();
  await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
  expect(await page.evaluate(() => performance.timeOrigin)).toBe(before);
  expect(repeated).toEqual(["/assets/ui/world.webp"]);
});
test("可玩包不含长音乐；两入口的首战不再首次请求美术或音效", async ({
  page,
}) => {
  const read = () =>
    page.evaluate(() => {
      const resources = (
        performance.getEntriesByType("resource") as PerformanceResourceTiming[]
      ).filter(
        (r) => /^https?:/.test(r.name) && /\.(webp|mp3)\?v=/.test(r.name),
      );
      return {
        count: resources.length,
        bytes: resources.reduce((n, r) => n + r.transferSize, 0),
        ms: performance.getEntriesByName("startup-ready")[0].startTime,
      };
    });
  await page.goto("/");
  await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
  const cold = await read();
  await page.reload();
  await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
  const warm = await read();
  console.log("资源冷/热缓存", { cold, warm });
  expect(cold.count).toBe(152);
  expect(cold.bytes).toBeLessThan(12 * 1024 * 1024);
  expect(warm.bytes).toBeLessThan(cold.bytes);
  for (const target of ["/", "/ai.html"]) {
    await page.goto(target);
    await expect(page.locator("#startup")).toHaveCount(0);
    const late: string[] = [];
    const observe = (r: import("@playwright/test").Request) => {
      if (
        /^https?:.*\.(webp|mp3)(?:\?|$)/.test(r.url()) &&
        !/\/audio\/battle-\d+\.mp3/.test(r.url())
      )
        late.push(r.url());
    };
    page.on("request", observe);
    if (target === "/") {
      await page.getByRole("button", { name: "开启远征" }).click();
      await page.locator('[data-action="launch"]').click();
      await expect(page.locator("#clock")).toBeVisible();
    } else {
      await page.locator("#start").click();
      await expect(page.locator("#pause")).toBeEnabled();
    }
    page.off("request", observe);
    expect(late).toEqual([]);
  }
});

test("音乐播放器未获交互也可进菜单，断网后用准备好的曲目开局", async ({
  page,
  context,
}) => {
  await page.addInitScript(() => {
    const w = window as any;
    w.musicProbes = 0;
    w.musicPlayers = 0;
    const load = HTMLMediaElement.prototype.load;
    HTMLAudioElement.prototype.load = function () {
      // Simulate a mobile browser that does not dispatch loadeddata before input.
      if (document.querySelector("#startup") && this.hasAttribute("src")) {
        w.musicProbes++;
        return;
      }
      return load.call(this);
    };
    const Native = window.Audio;
    w.Audio = function (src: string) {
      w.musicPlayers++;
      return (w.battleAudio = new Native(src));
    };
  });
  await page.goto("/");
  await expect(page.locator("#startup")).toHaveCount(0);
  expect(await page.evaluate(() => (window as any).musicProbes)).toBe(0);
  await page.locator("offline-music summary").click();
  await page.getByRole("button", { name: "下载剩余音乐" }).click();
  await expect(page.locator("offline-music [role=status]")).toContainText(
    "已保存 12/12",
    { timeout: 30000 },
  );
  await context.setOffline(true);
  await page.getByRole("button", { name: "开启远征" }).click();
  await page.locator('[data-action="map-cavern"]').click();
  expect(await page.evaluate(() => (window as any).musicPlayers)).toBe(0);
  await page.locator('[data-action="launch"]').click();
  await expect(page.locator("#clock")).toBeVisible();
  await expectPreparedTrack(page, MAP_PLAYLISTS.cavern[0]);
  expect(await page.evaluate(() => (window as any).musicPlayers)).toBe(1);
  await expect
    .poll(() =>
      page.evaluate(() => (window as any).battleAudio?.currentTime || 0),
    )
    .toBeGreaterThan(0.1);
});

test("图片字节已下载但解码尚未结束时，游戏继续等待", async ({ page }) => {
  await page.addInitScript(() => {
    const decode = HTMLImageElement.prototype.decode;
    HTMLImageElement.prototype.decode = async function () {
      await decode.call(this);
      if (this.src.endsWith("/ui/world.webp"))
        await new Promise<void>((resolve) => {
          (window as any).finishDecode = resolve;
        });
    };
  });
  await page.goto("/");
  await page.waitForFunction(
    () => typeof (window as any).finishDecode === "function",
  );
  await expect(page.locator("#startup")).toBeVisible();
  expect(await page.locator("progress").evaluate((p) => p.value < p.max)).toBe(
    true,
  );
  await page.evaluate(() => (window as any).finishDecode());
  await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
});

test("保留上一版 HTTP 缓存时，仅替换内容变更的资源", async ({ page }) => {
  const { createServer } = await import("node:http");
  const { readFile } = await import("node:fs/promises");
  const { createHash } = await import("node:crypto");
  const { resolve, sep } = await import("node:path");
  const root = resolve("dist");
  const path = "/assets/ui/world.webp";
  const oldImage = await readFile(resolve(root, "assets/cards/lucky.webp"));
  const image = await readFile(resolve(root, "assets/ui/world.webp"));
  const hash = (bytes: Buffer) =>
    createHash("sha256").update(bytes).digest("base64");
  const keys: string[] = [];
  let old = true;
  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url!, "http://localhost");
      const pathname = url.pathname.replace(
        /^\/(legacy|current)(?=\/assets\/)/,
        "",
      );
      const file = resolve(
        root,
        "." + (pathname === "/" ? "/index.html" : pathname),
      );
      if (!file.startsWith(root + sep)) {
        res.writeHead(404).end();
        return;
      }
      let data = await readFile(file);
      if (url.pathname === path) {
        const key = url.searchParams.get("v")!;
        keys.push(key);
        if (key === hash(oldImage)) data = oldImage;
      }
      // Vite gives changed modules new URLs on a real deployment. Keep the
      // document and all media URLs stable, but isolate each release's modules.
      if (file.endsWith(".html")) {
        const prefix = old ? "legacy" : "current";
        data = Buffer.from(
          data
            .toString()
            .replace(
              /((?:src|href)="\.\/)(assets\/[^"]+\.js")/g,
              `$1${prefix}/$2`,
            ),
        );
      }
      if (file.endsWith(".js") && url.pathname.startsWith("/legacy/"))
        data = Buffer.from(
          data.toString().replaceAll(hash(image), hash(oldImage)),
        );
      const ext = file.split(".").pop()!;
      const types: Record<string, string> = {
        html: "text/html",
        js: "application/javascript",
        css: "text/css",
        webp: "image/webp",
        mp3: "audio/mpeg",
      };
      res
        .writeHead(200, {
          "Content-Type": types[ext] || "application/octet-stream",
          "Cache-Control": url.search ? "public, max-age=86400" : "no-store",
        })
        .end(data);
    } catch {
      res.writeHead(404).end();
    }
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  const displayedWorld = () =>
    page.evaluate(async () => {
      const css = getComputedStyle(document.documentElement).getPropertyValue(
        "--world-image",
      );
      const match = /url\(["']?(blob:[^"'\)]+)["']?\)/.exec(css);
      if (!match) throw new Error("菜单没有使用已准备的背景：" + css);
      const body = await (await fetch(match[1].split("#")[0])).arrayBuffer();
      const digest = await crypto.subtle.digest("SHA-256", body);
      return btoa(String.fromCharCode(...new Uint8Array(digest)));
    });
  try {
    const { port } = server.address() as import("node:net").AddressInfo;
    await page.goto("http://127.0.0.1:" + port + "/");
    await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
    expect(await displayedWorld()).toBe(hash(oldImage));
    old = false;
    await page.reload();
    await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
    expect(await displayedWorld()).toBe(hash(image));
    expect(keys).toEqual([hash(oldImage), hash(image)]);
  } finally {
    server.closeAllConnections();
    await new Promise<void>((r) => server.close(() => r()));
  }
});

test("子路径服务：慢网同样先出可玩包，离线音乐可取消、断点续存并支持 Range", async ({
  page,
  context,
}) => {
  const { mediaFixture } = await import("./mediaFixture");
  const { readFile } = await import("node:fs/promises");
  let block = false;
  const site = await mediaFixture(async (u) => {
    if (u.pathname.endsWith("/world.webp"))
      await new Promise((r) => setTimeout(r, 450));
    if (/\/audio\/battle-/.test(u.pathname)) {
      if (block) return 503;
      await new Promise((r) => setTimeout(r, 140));
    }
  });
  try {
    await page.goto(site.base);
    await expect(page.getByRole("button", { name: "开启远征" })).toBeVisible();
    const musicCalls = () =>
      site.requests.filter((r) => r.path.startsWith("audio/battle-"));
    expect(musicCalls()).toHaveLength(0);
    const cold = site.requests.filter((r) => /\.(webp|mp3)$/.test(r.path));
    expect(cold).toHaveLength(152);
    await page.reload();
    await expect(page.locator("#startup")).toHaveCount(0);
    expect(
      site.requests.filter((r) => /\.(webp|mp3)$/.test(r.path)),
    ).toHaveLength(152);
    await page.locator("offline-music summary").click();
    await page.getByRole("button", { name: "下载剩余音乐" }).click();
    const status = page.locator("offline-music [role=status]");
    await expect(status).toContainText(/已保存 [1-9]\/12/);
    await page.getByRole("button", { name: "取消下载" }).click();
    await expect(status).toContainText("已停止");
    const before = musicCalls().length;
    expect(before).toBeLessThan(12);
    await page.getByRole("button", { name: "下载剩余音乐" }).click();
    await expect(status).toContainText("12/12");
    expect(musicCalls()).toHaveLength(12);
    block = true;
    const real = await readFile("dist/audio/battle-2.mp3");
    const ranges = await page.evaluate(async () => {
      const cache = await caches.open(
        "rogue-music-v1:" + new URL("./", location.href).href,
      );
      const url = (await cache.keys()).find((x) =>
        x.url.includes("battle-2.mp3"),
      )!.url;
      const run = async (range: string) => {
        const r = await fetch(url, { headers: { Range: range } });
        return [
          r.status,
          r.headers.get("Content-Range"),
          Array.from(new Uint8Array(await r.arrayBuffer())),
        ];
      };
      const head = await fetch(url, { method: "HEAD" });
      return {
        first: await run("bytes=0-1"),
        last: await run("bytes=-2"),
        bad: await run("bytes=999999999-"),
        head: [
          head.status,
          head.headers.get("Content-Length"),
          (await head.arrayBuffer()).byteLength,
        ],
      };
    });
    expect(ranges.first).toEqual([
      206,
      "bytes 0-1/" + real.length,
      [...real.subarray(0, 2)],
    ]);
    expect(ranges.last).toEqual([
      206,
      "bytes " +
        (real.length - 2) +
        "-" +
        (real.length - 1) +
        "/" +
        real.length,
      [...real.subarray(-2)],
    ]);
    expect(ranges.bad).toEqual([416, "bytes */" + real.length, []]);
    expect(ranges.head).toEqual([200, String(real.length), 0]);
    await page.goto(site.base + "ai.html");
    await expect(page.locator("#startup")).toHaveCount(0);
    await page.evaluate(() => {
      const N = Audio;
      (window as any).Audio = function (src: string) {
        return ((window as any).battleAudio = new N(src));
      };
    });
    await context.setOffline(true);
    await page.locator("#start").click();
    await expect(page.locator("#pause")).toBeEnabled();
    await expect
      .poll(() =>
        page.evaluate(() => (window as any).battleAudio?.currentTime ?? 0),
      )
      .toBeGreaterThan(0.1);
    expect(musicCalls()).toHaveLength(12);
  } finally {
    await context.setOffline(false);
    site.close();
  }
});

test("音乐版本切换保留旧开页；单页可清旧曲，存储被清理后状态如实归零", async ({
  page,
  context,
}) => {
  const { mediaFixture } = await import("./mediaFixture");
  const { readFile } = await import("node:fs/promises");
  const { createHash } = await import("node:crypto");
  const replacement = await readFile("dist/audio/battle-2.mp3"),
    hash = createHash("sha256").update(replacement).digest("base64");
  const site = await mediaFixture((u) =>
    u.pathname.endsWith("/battle-1.mp3") && u.searchParams.get("v") === hash
      ? replacement
      : undefined,
  );
  try {
    await page.goto(site.base);
    await expect(page.locator("#startup")).toHaveCount(0);
    await page.locator("offline-music summary").click();
    await page.getByRole("button", { name: "下载剩余音乐" }).click();
    await expect(page.locator("offline-music [role=status]")).toContainText(
      "12/12",
    );
    const oldPage = await context.newPage();
    await oldPage.goto(site.base + "ai.html");
    await expect(oldPage.locator("#startup")).toHaveCount(0);
    const newSet = await page.evaluate(async (hash) => {
      const cache = await caches.open(
        "rogue-music-v1:" + new URL("./", location.href).href,
      );
      const urls = (await cache.keys()).map((k) => k.url),
        old = urls.find((s) => s.includes("/battle-1.mp3"))!;
      const changed = new URL(old);
      changed.searchParams.set("v", hash);
      const all = urls.map((s) => (s === old ? changed.href : s));
      (window as any).askPack = (type: string, urls: string[]) =>
        new Promise((yes, no) => {
          const ch = new MessageChannel();
          ch.port1.onmessage = (e) => {
            if (typeof e.data.progress === "number") return;
            ch.port1.close();
            e.data.error ? no(e.data.error) : yes(e.data.ready);
          };
          navigator.serviceWorker.controller!.postMessage({ type, urls }, [
            ch.port2,
          ]);
        });
      await (window as any).askPack("pack-one", [changed.href]);
      await (window as any).askPack("prune", all);
      return { old, all, oldStill: !!(await cache.match(old)) };
    }, hash);
    expect(newSet.oldStill).toBe(true);
    expect(
      await oldPage.evaluate(
        async (u) =>
          (await fetch(u, { headers: { Range: "bytes=0-1" } })).status,
        newSet.old,
      ),
    ).toBe(206);
    await oldPage.close();
    await expect
      .poll(() =>
        page.evaluate(async ({ all, old }) => {
          await (window as any).askPack("prune", all);
          const c = await caches.open(
            "rogue-music-v1:" + new URL("./", location.href).href,
          );
          return !!(await c.match(old));
        }, newSet),
      )
      .toBe(false);
    await page.evaluate(() =>
      caches.delete("rogue-music-v1:" + new URL("./", location.href).href),
    );
    await page.getByRole("button", { name: "检查离线音乐" }).click();
    await expect(page.locator("offline-music [role=status]")).toContainText(
      "0/12",
    );
  } finally {
    site.close();
  }
});

test("无离线服务且存储被拒绝时，关键美术仍可进入，在线首曲正常", async ({
  page,
}) => {
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "serviceWorker", { value: undefined });
    Object.defineProperty(window, "caches", {
      get() {
        throw new DOMException("blocked", "SecurityError");
      },
    });
    const N = Audio;
    (window as any).Audio = function (src: string) {
      return ((window as any).battleAudio = new N(src));
    };
  });
  await page.goto("/");
  await expect(page.locator("#startup")).toHaveCount(0);
  await page.locator("offline-music summary").click();
  await expect(page.locator("offline-music [role=status]")).toContainText(
    "不支持离线音乐",
  );
  await page.getByRole("button", { name: "开启远征" }).click();
  await page.locator('[data-action="launch"]').click();
  await expect(page.locator("#clock")).toBeVisible();
  await expect
    .poll(() =>
      page.evaluate(() => (window as any).battleAudio?.currentTime ?? 0),
    )
    .toBeGreaterThan(0.1);
});

test("未保存音乐的 HEAD/Range 原样回源，错误内容不能标为可离线", async ({
  page,
}) => {
  const { mediaFixture } = await import("./mediaFixture");
  const { readFile } = await import("node:fs/promises");
  const { createHash } = await import("node:crypto");
  const data = await readFile("dist/audio/battle-11.mp3"),
    sha = createHash("sha256").update(data).digest("base64");
  let rejectFull = true;
  const seen: { method?: string; range?: string }[] = [];
  const origin = await mediaFixture((u, req) => {
    if (u.pathname.endsWith("/battle-11.mp3")) {
      seen.push({ method: req.method, range: req.headers.range });
      if (req.method === "GET" && !req.headers.range && rejectFull)
        return Buffer.from("corrupt");
    }
  });
  try {
    await page.goto(origin.base);
    await expect(page.locator("#startup")).toHaveCount(0);
    await page.waitForFunction(() => !!navigator.serviceWorker?.controller);
    const url =
      origin.base + "audio/battle-11.mp3?v=" + encodeURIComponent(sha);
    const native = await page.evaluate(async (u) => {
      const head = await fetch(u, { method: "HEAD" }),
        r = await fetch(u, { headers: { Range: "bytes=0-1" } });
      return [
        head.status,
        head.headers.get("Content-Length"),
        r.status,
        Array.from(new Uint8Array(await r.arrayBuffer())),
      ];
    }, url);
    expect(native).toEqual([
      200,
      String(data.length),
      206,
      [...data.subarray(0, 2)],
    ]);
    expect(seen).toEqual([
      { method: "HEAD" },
      { method: "GET", range: "bytes=0-1" },
    ]);
    const pack = () =>
      page.evaluate(
        (u) =>
          new Promise<{ error?: string; ready?: boolean[] }>((r) => {
            const ch = new MessageChannel();
            ch.port1.onmessage = (e) => {
              if (typeof e.data.progress === "number") return;
              ch.port1.close();
              r(e.data);
            };
            navigator.serviceWorker.controller!.postMessage(
              { type: "pack-one", urls: [u] },
              [ch.port2],
            );
          }),
        url,
      );
    expect((await pack()).error).toContain("校验失败");
    await page.locator("offline-music summary").click();
    await expect(page.locator("offline-music [role=status]")).toContainText(
      "0/12",
    );
    rejectFull = false;
    expect((await pack()).ready).toEqual([true]);
  } finally {
    origin.close();
  }
});
