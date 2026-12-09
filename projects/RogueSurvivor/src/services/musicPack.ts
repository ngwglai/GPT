import { MUSIC_TRACKS, type MusicTrackId } from "../data/audio";
import { resourceUrl, playableUrls } from "./resourceUrl";

const ids = Object.keys(MUSIC_TRACKS).map(Number) as MusicTrackId[];
const urls = () =>
  ids.map(
    (id) =>
      new URL(resourceUrl("audio/battle-" + id + ".mp3"), document.baseURI)
        .href,
  );
const script = new URL(
  import.meta.env.BASE_URL + "music-cache-sw.js",
  document.baseURI,
);
let connecting: Promise<ServiceWorker> | undefined;

function connect(): Promise<ServiceWorker> {
  if (navigator.serviceWorker?.controller?.scriptURL === script.href)
    return Promise.resolve(navigator.serviceWorker.controller);
  if (connecting) return connecting;
  connecting = (async () => {
    if (!navigator.serviceWorker || !globalThis.isSecureContext)
      throw Error("此浏览器不支持离线音乐，在线游玩不受影响");
    const sw = navigator.serviceWorker,
      scope = new URL("./", script).href;
    const registration = await sw.getRegistration(scope);
    const existing =
      registration?.active ?? registration?.waiting ?? registration?.installing;
    if (
      registration?.scope === scope &&
      existing &&
      existing.scriptURL !== script.href
    )
      throw Error("该地址已有其他离线服务，使用在线音乐");
    await sw.register(script, { scope, updateViaCache: "none" });
    return await new Promise<ServiceWorker>((resolve, reject) => {
      const timer = setTimeout(() => {
        sw.removeEventListener("controllerchange", check);
        reject(Error("离线服务尚未就绪，请重试"));
      }, 8000);
      function check() {
        const c = sw.controller;
        if (c?.scriptURL === script.href) {
          clearTimeout(timer);
          sw.removeEventListener("controllerchange", check);
          resolve(c);
        }
      }
      sw.addEventListener("controllerchange", check);
      check();
    });
  })().finally(() => {
    connecting = undefined;
  });
  return connecting;
}

async function message(
  type: string,
  list: string[],
  onProgress?: (bytes: number) => void,
): Promise<boolean[]> {
  const worker = await connect();
  return new Promise((resolve, reject) => {
    const channel = new MessageChannel();
    const stop = () => {
      clearTimeout(timer);
      channel.port1.close();
    };
    let timer: ReturnType<typeof setTimeout>;
    function heartbeat() {
      clearTimeout(timer);
      timer = setTimeout(() => {
        stop();
        reject(Error("音乐服务没有响应"));
      }, 35000);
    }
    heartbeat();
    channel.port1.onmessage = ({ data }) => {
      if (typeof data?.progress === "number") {
        heartbeat();
        onProgress?.(data.progress);
        return;
      }
      stop();
      if (data?.error) reject(Error(data.error));
      else if (Array.isArray(data?.ready)) resolve(data.ready);
      else reject(Error("无效的离线状态"));
    };
    try {
      worker.postMessage({ type, urls: list }, [channel.port2]);
    } catch (e) {
      stop();
      reject(e);
    }
  });
}
// One download per document, even if the menu is re-rendered or the player enters battle.
const changes = new EventTarget();
let ready = new Set<number>(),
  busy = false,
  cancel = false,
  state = "";
let revision = 0;
function notify() {
  changes.dispatchEvent(new Event("change"));
}
async function refresh() {
  if (busy) return;
  const stamp = ++revision;
  try {
    const bits = await message("status", urls());
    if (stamp !== revision || busy) return;
    ready = new Set(ids.filter((_, i) => bits[i]));
  } catch (e) {
    if (stamp === revision) state = String(e);
  }
  notify();
}
async function download() {
  if (busy) {
    cancel = true;
    state = "正在取消，当前曲目完成后停止";
    notify();
    return;
  }
  busy = true;
  cancel = false;
  revision++;
  state = "";
  notify();
  const list = urls(),
    failed: string[] = [];
  try {
    const present = await message("status", list);
    ready = new Set(ids.filter((_, i) => present[i]));
    for (const [i, id] of ids.entries()) {
      if (cancel) break;
      if (ready.has(id)) continue;
      state = "正在准备：" + MUSIC_TRACKS[id];
      notify();
      try {
        await message("pack-one", [list[i]], (bytes) => {
          if (cancel) return;
          state =
            "正在准备：" +
            MUSIC_TRACKS[id] +
            " · 已接收 " +
            (bytes / (1024 * 1024)).toFixed(1) +
            " MiB";
          notify();
        });
        ready.add(id);
      } catch {
        failed.push(MUSIC_TRACKS[id]);
      }
      notify();
    }
    if (ready.size === ids.length) await message("prune", list);
    state = failed.length
      ? "未保存：" + failed.join("、")
      : cancel
        ? "已停止，可继续剩余曲目"
        : "";
  } catch (e) {
    state = String(e);
  } finally {
    busy = false;
    notify();
  }
}
class OfflineMusic extends HTMLElement {
  connectedCallback() {
    this.innerHTML =
      '<details><summary>离线音乐</summary><p>画面和战斗音效已准备；音乐按需下载。提前保存 12 首（约 48 MiB），这个已打开的页面断网也能换图和切歌。不包含离线重新打开网页。</p><p role="status"></p><small data-saved-tracks></small><button type="button"></button></details>';
    this.querySelector("details")!.ontoggle = () => {
      if (this.querySelector("details")?.open) void refresh();
    };
    this.querySelector("button")!.onclick = () => void download();
    changes.addEventListener("change", this.render);
    this.render();
    // Installing the small handler does not fetch music and never gates the artwork.
    void message("prune-playable", playableUrls()).catch(() => {});
  }
  disconnectedCallback() {
    changes.removeEventListener("change", this.render);
  }
  private render = () => {
    const note = this.querySelector<HTMLElement>("[role=status]"),
      b = this.querySelector("button");
    if (!b || !note) return;
    note.textContent =
      "已保存 " + ready.size + "/12" + (state ? " · " + state : "");
    const list = this.querySelector<HTMLElement>("[data-saved-tracks]");
    if (list)
      list.textContent = ready.size
        ? "已可离线：" +
          ids
            .filter((id) => ready.has(id))
            .map((id) => MUSIC_TRACKS[id])
            .join("、")
        : "";
    b.textContent = busy
      ? "取消下载"
      : ready.size === 12
        ? "检查离线音乐"
        : "下载剩余音乐";
    b.onclick = () =>
      void (ready.size === 12 && !busy ? refresh() : download());
  };
}
customElements.define("offline-music", OfflineMusic);
