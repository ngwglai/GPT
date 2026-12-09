import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, type Page } from "@playwright/test";

/** Wait for the selected track (including a native error -> next-track transition), then verify its real bytes. */
export async function expectPreparedTrack(page: Page, id: number) {
  const digest = createHash("sha256")
    .update(readFileSync(`public/audio/battle-${id}.mp3`))
    .digest();
  const expected = digest.toString("hex");
  await expect
    .poll(() =>
      page.evaluate(async (fingerprint) => {
        const src: string = (window as any).battleAudio?.src ?? "";
        if (
          !src ||
          new URL(src, location.href).searchParams.get("v") !== fingerprint
        )
          return "";
        const data = await (await fetch(src)).arrayBuffer(),
          hash = await crypto.subtle.digest("SHA-256", data);
        return Array.from(new Uint8Array(hash), (n) =>
          n.toString(16).padStart(2, "0"),
        ).join("");
      }, digest.toString("base64")),
    )
    .toBe(expected);
}
