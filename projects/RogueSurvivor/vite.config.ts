import { defineConfig } from "vite";
import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { resolve, relative, sep } from "node:path";
import { fileURLToPath } from "node:url";
const root = fileURLToPath(new URL("./public/", import.meta.url));
function fingerprints(dir: string): [string, string][] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = resolve(dir, entry.name);
    if (entry.isDirectory()) return fingerprints(path);
    return /\.(webp|mp3)$/.test(path)
      ? [
          [
            relative(root, path).split(sep).join("/"),
            createHash("sha256").update(readFileSync(path)).digest("base64"),
          ],
        ]
      : [];
  });
}
export default defineConfig({
  define: {
    __RESOURCE_HASHES__: JSON.stringify(Object.fromEntries(fingerprints(root))),
  },
  base: "./",
  build: {
    rollupOptions: {
      input: { main: "index.html", ai: "ai.html" },
      output: { manualChunks: { phaser: ["phaser"] } },
    },
  },
  server: { host: "0.0.0.0" },
  test: { include: ["tests/**/*.test.ts"], testTimeout: 30000 },
});
