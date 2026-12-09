import { createServer, type IncomingMessage } from "node:http";
import { readFile } from "node:fs/promises";
import { resolve, extname, sep } from "node:path";
import type { AddressInfo } from "node:net";

/** A real Pages-style subpath origin. Unlike page.route, this also sees requests made by Service Workers. */
export async function mediaFixture(
  handler?: (
    url: URL,
    req: IncomingMessage,
  ) => Promise<Buffer | number | void> | Buffer | number | void,
) {
  const root = resolve("dist"),
    prefix = "/games/rogue/",
    requests: { path: string; bytes: number }[] = [];
  const server = createServer(async (req, res) => {
    try {
      const u = new URL(req.url!, "http://localhost");
      if (!u.pathname.startsWith(prefix)) {
        res.writeHead(404).end();
        return;
      }
      const path =
        decodeURIComponent(u.pathname.slice(prefix.length)) || "index.html";
      const file = resolve(root, path);
      if (!file.startsWith(root + sep)) {
        res.writeHead(403).end();
        return;
      }
      const result = await handler?.(u, req);
      if (typeof result === "number") {
        requests.push({ path, bytes: 0 });
        res.writeHead(result).end();
        return;
      }
      const b = result ?? (await readFile(file));
      let headers: Record<string, string> = {
        "Content-Type":
          (
            {
              ".html": "text/html",
              ".js": "application/javascript",
              ".css": "text/css",
              ".mp3": "audio/mpeg",
              ".webp": "image/webp",
              ".json": "application/json",
            } as Record<string, string>
          )[extname(path)] ?? "application/octet-stream",
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
      };
      const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range ?? "");
      const begin = range ? +range[1] : 0,
        end =
          range && range[2] ? Math.min(+range[2], b.length - 1) : b.length - 1;
      if (range)
        headers["Content-Range"] =
          "bytes " + begin + "-" + end + "/" + b.length;
      const bytes = b.subarray(begin, end + 1);
      headers["Content-Length"] = String(bytes.length);
      requests.push({ path, bytes: req.method === "HEAD" ? 0 : bytes.length });
      res
        .writeHead(range ? 206 : 200, headers)
        .end(req.method === "HEAD" ? undefined : bytes);
    } catch {
      res.writeHead(404).end();
    }
  });
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  return {
    base: "http://127.0.0.1:" + (server.address() as AddressInfo).port + prefix,
    requests,
    close: () => {
      server.closeAllConnections();
      server.close();
    },
  };
}
