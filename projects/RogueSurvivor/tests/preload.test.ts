import { expect, test, vi } from "vitest";
import { preparationSession, prepareResources } from "../src/services/preload";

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

test("manual retry retains ready items and installed fallbacks", async () => {
  const critical = vi
    .fn()
    .mockRejectedValueOnce(Error())
    .mockRejectedValueOnce(Error())
    .mockResolvedValue(undefined);
  const good = vi.fn().mockResolvedValue(undefined);
  const fallback = vi.fn();
  const run = preparationSession([
    { group: "图片", name: "world", prepare: critical },
    { group: "音乐", name: "track", prepare: good },
    {
      group: "光效",
      name: "spark",
      prepare: async () => {
        throw Error("decode");
      },
      fallback,
    },
  ]);
  await expect(run(() => {})).rejects.toThrow("world");
  const progress = vi.fn();
  await expect(run(progress)).resolves.toEqual(["spark"]);
  expect(good).toHaveBeenCalledOnce();
  expect(fallback).toHaveBeenCalledOnce();
  expect(critical.mock.calls).toEqual([[0], [1], [1]]);
  expect(progress.mock.calls.map(([n]) => n)).toEqual([2, 3]);
});
test("a loaded image with a stuck native decoder is released instead of wedging startup", async () => {
  const { decodeImage } = await import("../src/services/assets");
  const remove = vi.fn();
  let finishLate!: () => void;
  class LoadedImage {
    width = 1;
    height = 1;
    onload?: () => void;
    set src(_value: string) {
      this.onload?.();
    }
    decode() {
      return new Promise<void>((r) => {
        finishLate = r;
      });
    }
    removeAttribute = remove;
  }
  vi.useFakeTimers();
  vi.stubGlobal("Image", LoadedImage);
  try {
    const result = expect(decodeImage("blob:fixture", 100)).rejects.toThrow(
      "图片加载超时",
    );
    await vi.advanceTimersByTimeAsync(101);
    await result;
    finishLate();
    expect(remove).toHaveBeenCalledOnce();
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
