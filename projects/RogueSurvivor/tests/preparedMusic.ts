import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, type Page } from "@playwright/test";

/** Match the real bytes (not a debug filename on a blob URL) of the selected track. */
export async function expectPreparedTrack(page: Page, id: number) {
  const expected = createHash("sha256")
    .update(readFileSync(`public/audio/battle-${id}.mp3`))
    .digest("hex");
  const hashes = new Map<string, string>();
  await expect
    .poll(async () => {
      const src: string = await page.evaluate(
        () => (window as any).battleAudio?.src ?? "",
      );
      if (!src.startsWith("blob:")) return "";
      if (!hashes.has(src)) {
        hashes.set(
          src,
          await page.evaluate(async (url) => {
            const data = await (await fetch(url)).arrayBuffer();
            const hash = await crypto.subtle.digest("SHA-256", data);
            return Array.from(new Uint8Array(hash), (n) =>
              n.toString(16).padStart(2, "0"),
            ).join("");
          }, src),
        );
      }
      return hashes.get(src);
    })
    .toBe(expected);
}
