// Only this game's versioned MP3s are handled. App navigations, art and other sites are untouched.
const scope = self.registration.scope;
const store = "rogue-music-v1:" + scope;
const pending = new Map();
function media(url) {
  const u = new URL(url, scope);
  const root = new URL("audio/", scope);
  const hash = u.searchParams.get("v");
  if (
    u.origin !== root.origin ||
    !u.pathname.startsWith(root.pathname) ||
    !/^battle-(?:[1-9]|1[0-2])\.mp3$/.test(
      u.pathname.slice(root.pathname.length),
    ) ||
    u.searchParams.size !== 1 ||
    !/^[A-Za-z0-9+/]{43}=$/.test(hash || "")
  )
    return null;
  return { url: u.href, hash };
}
// The ordinary player must NEVER wait for a whole song or for offline storage.
// Only a complete, verified offline copy is eligible for local range serving.
async function playback(req, asset) {
  let response;
  try {
    response = await (await caches.open(store)).match(asset.url);
  } catch {}
  if (!response) return fetch(req);
  const size = Number(response.headers.get("Content-Length"));
  const headers = new Headers(response.headers);
  const range = req.headers.get("Range");
  if (!range || req.method === "HEAD")
    return new Response(req.method === "HEAD" ? null : response.body, {
      headers,
    });
  const m = /^bytes=(\d*)-(\d*)$/.exec(range);
  const left =
    m && m[1]
      ? Number(m[1])
      : m && m[2]
        ? Math.max(0, size - Number(m[2]))
        : NaN;
  const right = m && m[1] && m[2] ? Math.min(size - 1, Number(m[2])) : size - 1;
  if (!(
    Number.isSafeInteger(left) &&
    Number.isSafeInteger(right) &&
    left <= right &&
    left < size
  ))
    return new Response(null, {
      status: 416,
      headers: { "Content-Range": "bytes */" + size },
    });
  headers.set("Content-Range", "bytes " + left + "-" + right + "/" + size);
  headers.set("Content-Length", String(right - left + 1));
  return new Response((await response.blob()).slice(left, right + 1), {
    status: 206,
    headers,
  });
}
// An explicit offline download is allowed to take minutes on a slow link. Abort
// only a stalled transfer. Each caller gets progress even if another tab initiated it.
async function saveTrack(asset, cache, notify) {
  if (await cache.match(asset.url)) return;
  let job = pending.get(asset.url);
  if (!job) {
    const listeners = new Set();
    job = { listeners, promise: undefined };
    pending.set(asset.url, job);
    job.promise = (async () => {
      const abort = new AbortController();
      let timer,
        lastNotice = 0;
      function progress(count) {
        clearTimeout(timer);
        timer = setTimeout(() => abort.abort(), 25000);
        const now = Date.now();
        if (!lastNotice || now - lastNotice >= 500) {
          lastNotice = now;
          for (const post of listeners) post(count);
        }
      }
      try {
        progress(0);
        const r = await fetch(asset.url, {
          cache: "no-cache",
          signal: abort.signal,
        });
        if (r.status !== 200 || !r.body) throw Error("HTTP " + r.status);
        const reader = r.body.getReader(),
          chunks = [];
        let size = 0;
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          chunks.push(value);
          size += value.byteLength;
          progress(size);
        }
        clearTimeout(timer);
        const blob = new Blob(chunks, { type: "audio/mpeg" });
        const hash = new Uint8Array(
          await crypto.subtle.digest("SHA-256", await blob.arrayBuffer()),
        );
        if (btoa(String.fromCharCode(...hash)) !== asset.hash)
          throw Error("音乐内容校验失败");
        await cache.put(
          asset.url,
          new Response(blob, {
            headers: {
              "Content-Type": "audio/mpeg",
              "Content-Length": String(size),
              "Accept-Ranges": "bytes",
            },
          }),
        );
      } finally {
        clearTimeout(timer);
        pending.delete(asset.url);
      }
    })();
  }
  job.listeners.add(notify);
  try {
    await job.promise;
  } finally {
    job.listeners.delete(notify);
  }
}
self.addEventListener("install", (event) =>
  event.waitUntil(self.skipWaiting()),
);
self.addEventListener("activate", (event) =>
  event.waitUntil(self.clients.claim()),
);
self.addEventListener("fetch", (event) => {
  if (!["GET", "HEAD"].includes(event.request.method)) return;
  const asset = media(event.request.url);
  if (asset)
    event.respondWith(
      playback(event.request, asset).catch(() => Response.error()),
    );
});
self.addEventListener("message", (event) => {
  const port = event.ports[0],
    data = event.data;
  if (!port || !data || !Array.isArray(data.urls)) return;
  if (data.type === "prune-playable") {
    const keep = data.urls;
    if (
      !keep.length ||
      keep.length > 2000 ||
      !keep.every(
        (url) =>
          typeof url === "string" && url.startsWith(scope) && /[?]v=/.test(url),
      )
    )
      return;
    event.waitUntil(
      (async () => {
        try {
          const others = (
            await self.clients.matchAll({
              type: "window",
              includeUncontrolled: true,
            })
          ).some((c) => c.url.startsWith(scope) && c.id !== event.source?.id);
          if (!others) {
            const c = await caches.open("rogue-playable-v1:" + scope),
              current = new Set(keep);
            for (const key of await c.keys())
              if (!current.has(key.url)) await c.delete(key);
          }
          port.postMessage({ ready: [] });
        } catch (e) {
          port.postMessage({ error: String(e) });
        }
      })(),
    );
    return;
  }
  if (data.urls.length > 12) return;
  const assets = data.urls.map((url) => typeof url === "string" && media(url));
  if (!assets.length || assets.some((a) => !a)) return;
  event.waitUntil(
    (async () => {
      try {
        const cache = await caches.open(store),
          urls = assets.map((a) => a.url);
        if (data.type === "pack-one" && assets.length === 1) {
          await saveTrack(assets[0], cache, (bytes) =>
            port.postMessage({ progress: bytes }),
          );
          if (!(await cache.match(urls[0]))) throw Error("浏览器未能保存音乐");
        } else if (data.type === "prune" && assets.length === 12) {
          const peers = (
            await self.clients.matchAll({
              type: "window",
              includeUncontrolled: true,
            })
          ).filter((c) => c.url.startsWith(scope) && c.id !== event.source?.id);
          // An old tab may still use its content hashes. Only prune when this tab is alone.
          if (
            !peers.length &&
            (await Promise.all(urls.map((u) => cache.match(u)))).every(Boolean)
          )
            for (const key of await cache.keys())
              if (media(key.url) && !urls.includes(key.url))
                await cache.delete(key);
        } else if (data.type !== "status") throw Error("未知操作");
        port.postMessage({
          ready: await Promise.all(
            urls.map(async (url) => !!(await cache.match(url))),
          ),
        });
      } catch (e) {
        port.postMessage({ error: String(e) });
      }
    })(),
  );
});
