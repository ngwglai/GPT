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
test("热缓存重新验证资源，进入远征及实验室后不再首次请求资源", async ({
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
  expect(cold.count).toBeGreaterThan(100);
  expect(warm.bytes).toBeLessThan(cold.bytes);
  for (const target of ["/", "/ai.html"]) {
    await page.goto(target);
    await expect(page.locator("#startup")).toHaveCount(0);
    const late: string[] = [];
    const observe = (r: import("@playwright/test").Request) => {
      if (/^https?:.*\.(webp|mp3)(?:\?|$)/.test(r.url())) late.push(r.url());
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
      if (document.querySelector("#startup") && this.src.startsWith("blob:")) {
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
