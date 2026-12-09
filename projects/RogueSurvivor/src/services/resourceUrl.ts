declare const __RESOURCE_HASHES__: Record<string, string>;

export function resourceUrl(path: string) {
  return (
    import.meta.env.BASE_URL +
    path +
    "?v=" +
    encodeURIComponent(__RESOURCE_HASHES__[path])
  );
}
export function playableUrls() {
  return Object.keys(__RESOURCE_HASHES__)
    .filter((p) => !/^audio\/battle-/.test(p))
    .map((p) => new URL(resourceUrl(p), document.baseURI).href);
}
// Keep separate from optional track data. Different games/subpath deployments never share entries.
let opening: Promise<Cache | undefined> | undefined;
function playableStore() {
  try {
    if (!globalThis.caches || typeof document === "undefined") return;
    return (opening ??= caches
      .open("rogue-playable-v1:" + new URL("./", document.baseURI).href)
      .catch(() => undefined));
  } catch {
    return undefined;
  }
}
export async function fetchResource(path: string, attempt: number) {
  const url = resourceUrl(path),
    cache = await playableStore();
  if (cache && !attempt) {
    const hit = await cache.match(url).catch(() => undefined);
    if (hit) return hit;
  }
  const response = await fetch(url, {
    integrity: "sha256-" + __RESOURCE_HASHES__[path],
    cache: attempt ? "reload" : "force-cache",
    signal: AbortSignal.timeout(120000),
  });
  if (!response.ok) throw new Error(path + " · HTTP " + response.status);
  // A failed/evicted store must never prevent this session from playing.
  if (cache) await cache.put(url, response.clone()).catch(() => {});
  return response;
}
export async function localResourceUrl(path: string, attempt: number) {
  const response = await fetchResource(path, attempt);
  return URL.createObjectURL(await response.blob()) + "#/" + path;
}
