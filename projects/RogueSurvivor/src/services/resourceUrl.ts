declare const __RESOURCE_HASHES__: Record<string, string>;

export function resourceUrl(path: string) {
  return (
    import.meta.env.BASE_URL +
    path +
    "?v=" +
    encodeURIComponent(__RESOURCE_HASHES__[path])
  );
}

export async function fetchResource(path: string, attempt: number) {
  const response = await fetch(resourceUrl(path), {
    integrity: "sha256-" + __RESOURCE_HASHES__[path],
    cache: attempt ? "reload" : "force-cache",
    signal: AbortSignal.timeout(120000),
  });
  if (!response.ok) throw new Error(path + " · HTTP " + response.status);
  return response;
}

export async function localResourceUrl(path: string, attempt: number) {
  const response = await fetchResource(path, attempt);
  return URL.createObjectURL(await response.blob()) + "#/" + path;
}
