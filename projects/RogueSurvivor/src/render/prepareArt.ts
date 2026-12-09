import type Phaser from "phaser";
import { CHARACTER_SHEETS, FRAME_SIZE } from "../data/characterAnimations";
import { EFFECT_SHEETS } from "../data/effects";
import { preparedArt, VISUALS } from "../data/visuals";
import { ASSET_IDS, decodeImage } from "../services/assets";
import type { Preparation } from "../services/preload";
import { localResourceUrl } from "../services/resourceUrl";
import { defaultArt } from "./art";

const categories: Record<string, string> = {
  animation: "角色动作",
  avatar: "角色头像",
  portrait: "角色立绘",
  map: "地图",
  vfx: "战斗特效",
  effect: "战斗特效",
  card: "卡牌",
  ui: "界面",
};

export function artTasks(
  textures: Phaser.Textures.TextureManager,
): Preparation[] {
  const files = new Map<string, string[]>();
  for (const [id, path] of Object.entries(VISUALS)) {
    if (!files.has(path)) files.set(path, []);
    files.get(path)!.push(id);
  }
  const tasks: Preparation[] = [];
  for (const [path, ids] of files) {
    tasks.push({
      group:
        categories[ids[0].split(".")[0]] ??
        ASSET_IDS.find((a) => a.id === ids[0])!.group,
      name: path,
      async prepare(attempt) {
        const url = await localResourceUrl("assets/" + path, attempt);
        const added: string[] = [];
        try {
          const img = await decodeImage(url, 120000);
          for (const id of ids) {
            const key = "builtin:" + id;
            const sheet = CHARACTER_SHEETS[id]
              ? { frameWidth: FRAME_SIZE, frameHeight: FRAME_SIZE, frames: 8 }
              : EFFECT_SHEETS[id];
            if (
              sheet &&
              Math.floor(img.width / sheet.frameWidth) *
                Math.floor(img.height / sheet.frameHeight) <
                sheet.frames
            )
              throw new Error("精灵图帧数不足");
            const existed = textures.exists(key);
            const texture = existed
              ? textures.get(key)
              : sheet
                ? textures.addSpriteSheet(key, img, {
                    ...sheet,
                    endFrame: sheet.frames - 1,
                  })
                : textures.addImage(key, img);
            if (!existed && texture) added.push(key);
            if (!texture || (sheet && !texture.has(String(sheet.frames - 1))))
              throw new Error("纹理初始化失败");
          }
          for (const id of ids) preparedArt.set(id, url);
        } catch (error) {
          for (const key of added) textures.remove(key);
          URL.revokeObjectURL(url.split("#")[0]);
          throw error;
        }
      },
      fallback: ids.includes("ui.world")
        ? undefined
        : () => {
            for (const id of ids) {
              const base =
                id.startsWith("animation.") || id.startsWith("portrait.")
                  ? "player." + id.split(".")[1]
                  : id;
              const canvas = defaultArt(base);
              preparedArt.set(id, canvas.toDataURL());
              if (!textures.exists(id) && !textures.addCanvas(id, canvas))
                throw new Error("备用纹理初始化失败：" + id);
            }
          },
    });
  }
  for (const { id, group } of ASSET_IDS.filter((a) => !VISUALS[a.id])) {
    tasks.push({
      name: id,
      group,
      async prepare() {
        const canvas = defaultArt(id);
        if (!textures.exists(id) && !textures.addCanvas(id, canvas))
          throw new Error(id);
        preparedArt.set(id, canvas.toDataURL());
      },
    });
  }
  return tasks;
}
