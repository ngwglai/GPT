import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, type Page } from "@playwright/test";

/** Match the real bytes (never transfer the multi-MB source string to the test runner) of the selected track. */
export async function expectPreparedTrack(page: Page, id: number) {
  const expected = createHash("sha256")
    .update(readFileSync(`public/audio/battle-${id}.mp3`))
    .digest("hex");
  await expect
    .poll(() =>
      page.evaluate(async () => {
        const url: string = (window as any).battleAudio?.src ?? "";
        if (!url.startsWith("data:audio/mpeg;base64,")) return "";
        const data = await (await fetch(url)).arrayBuffer();
        const hash = await crypto.subtle.digest("SHA-256", data);
        return Array.from(new Uint8Array(hash), (n) =>
          n.toString(16).padStart(2, "0"),
        ).join("");
      }),
    )
    .toBe(expected);
}
