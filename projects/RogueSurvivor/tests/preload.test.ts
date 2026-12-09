import { expect, test, vi } from "vitest";
import { prepareResources } from "../src/services/preload";

test("only verified successes and installed fallbacks advance progress", async () => {
  const progress = vi.fn(),
    fallback = vi.fn();
  const recover = vi
    .fn()
    .mockRejectedValueOnce(Error())
    .mockResolvedValue(undefined);
  const fail = vi.fn().mockRejectedValue(Error("decode"));
  await expect(
    prepareResources(
      [
        { group: "图片", name: "critical", prepare: fail },
        { group: "音效", name: "audio", prepare: recover },
        { group: "特效", name: "effect", prepare: fail, fallback },
      ],
      progress,
    ),
  ).rejects.toThrow("critical");
  expect(recover.mock.calls).toEqual([[0], [1]]);
  expect(fallback).toHaveBeenCalledOnce();
  expect(Math.max(...progress.mock.calls.map(([done]) => done))).toBe(2);
});

test("更新后的资源 URL 与文件内容绑定", async () => {
  const { resourceUrl } = await import("../src/services/resourceUrl");
  const { readFileSync } = await import("node:fs");
  const { createHash } = await import("node:crypto");
  const path = "assets/ui/world.webp";
  const current = readFileSync("public/" + path);
  const key = (data: Buffer) =>
    createHash("sha256").update(data).digest("base64");
  expect(
    new URL(resourceUrl(path), "https://example.invalid").searchParams.get("v"),
  ).toBe(key(current));
  expect(key(current)).not.toBe(key(current.subarray(1)));
});
