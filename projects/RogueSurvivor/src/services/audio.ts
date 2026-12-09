import { localResourceUrl } from "./resourceUrl";
import type { Preparation } from "./preload";
import {
  MAP_PLAYLISTS,
  MUSIC_TRACKS,
  SFX,
  MUSIC_GAINS,
  type MusicTrackId,
} from "../data/audio";
import type { MapId } from "../data/maps";
import { SfxMixer } from "./sfx";
import type { MusicState } from "./musicPolicy";
import type { Settings } from "../core/types";
export class AudioEngine {
  private ctx?: AudioContext;
  private music?: HTMLAudioElement;
  private track = 0;
  private map?: MapId;
  private mixer?: SfxMixer;
  private ids: readonly MusicTrackId[] = MAP_PLAYLISTS.forest;
  private duck = 1;
  private preparedMusic = new Map<number, string>();
  private unavailable = new Set<number>();
  private tracks = this.ids.map(
    (id) => `${import.meta.env.BASE_URL}audio/battle-${id}.mp3`,
  );
  private unlocked = false;
  private failed = new Set<number>();
  private pending = false;
  private active = false;
  setMap(map: MapId, reset = false) {
    if (this.map === map && !reset) return;
    this.map = map;
    this.ids = MAP_PLAYLISTS[map];
    this.tracks = this.ids.map(
      (id) => `${import.meta.env.BASE_URL}audio/battle-${id}.mp3`,
    );
    this.track = 0;
    this.failed.clear();
    for (const [index, id] of this.ids.entries())
      if (this.unavailable.has(id)) this.failed.add(index);
    if (this.failed.has(0)) this.nextTrack();
    if (this.music && this.failed.size < this.tracks.length)
      this.music.src = this.trackUrl();
    this.syncVolume();
  }
  private nextTrack() {
    for (let i = 0; i < this.tracks.length; i++) {
      this.track = (this.track + 1) % this.tracks.length;
      if (!this.failed.has(this.track)) break;
    }
    if (this.music && this.failed.size < this.tracks.length)
      this.music.src = this.trackUrl();
    this.syncVolume();
  }
  private syncVolume() {
    if (this.music)
      this.music.volume = Math.max(
        0,
        Math.min(
          1,
          this.settings.music * this.duck * MUSIC_GAINS[this.ids[this.track]],
        ),
      );
  }
  constructor(public settings: Settings) {}
  private trackUrl() {
    return (
      this.preparedMusic.get(this.ids[this.track]) ?? this.tracks[this.track]
    );
  }
  preparation(): Preparation[] {
    const music = Object.keys(MUSIC_TRACKS)
      .map(Number)
      .map((id) => ({
        name: MUSIC_TRACKS[id as MusicTrackId],
        group: "地图音乐",
        prepare: async (attempt: number) => {
          const path = "audio/battle-" + id + ".mp3";
          const url = await localResourceUrl(path, attempt);
          const probe = document.createElement("audio");
          try {
            await new Promise<void>((resolve, reject) => {
              const timeout = setTimeout(
                () => reject(new Error("音乐解码超时")),
                15000,
              );
              probe.onloadeddata = () => {
                clearTimeout(timeout);
                resolve();
              };
              probe.onerror = () => {
                clearTimeout(timeout);
                reject(new Error("音乐解码失败"));
              };
              probe.preload = "auto";
              probe.src = url;
              probe.load();
            });
            this.preparedMusic.set(id, url);
          } catch (error) {
            URL.revokeObjectURL(url.split("#")[0]);
            throw error;
          } finally {
            probe.onloadeddata = probe.onerror = null;
            probe.removeAttribute("src");
            probe.load();
          }
        },
        fallback: () => {
          this.unavailable.add(id);
          const index = this.ids.indexOf(id as MusicTrackId);
          if (index >= 0) this.failed.add(index);
          if (this.failed.has(this.track)) this.nextTrack();
        },
      }));
    return [
      ...music,
      ...[...new Set(Object.values(SFX).map((def) => def.file))].map(
        (file) => ({
          name: file,
          group: "战斗音效",
          prepare: async (attempt: number) => {
            this.ctx ??= new AudioContext();
            this.mixer ??= new SfxMixer(this.ctx);
            if (!(await this.mixer.load(file, attempt))) throw new Error(file);
          },
          fallback: () => {},
        }),
      ),
    ];
  }
  unlock() {
    this.unlocked = true;
    try {
      this.ctx ??= new AudioContext();
      if (!this.mixer) {
        this.mixer = new SfxMixer(this.ctx);
        this.mixer.setVolume(this.settings.sfx);
      }
      void this.ctx.resume().catch(() => {});
    } catch {
      /* Audio is optional. */
    }
  }
  setSfxVolume(volume: number) {
    this.settings = { ...this.settings, sfx: volume };
    this.mixer?.setVolume(volume);
  }
  effect(kind: string) {
    this.mixer?.setVolume(this.settings.sfx);
    this.mixer?.play(kind);
  }
  effects(kinds: Iterable<string>) {
    this.mixer?.setVolume(this.settings.sfx);
    this.mixer?.batch(kinds);
  }
  update(_dt: number, state: boolean | MusicState, duck = 1) {
    this.duck = Math.max(0, Math.min(1, duck));
    this.mixer?.setVolume(this.settings.sfx);
    const playing = state === true || state === "playing";
    this.active =
      playing &&
      this.settings.music > 0 &&
      this.settings.musicEnabled !== false;
    if (!this.music && this.unlocked && this.failed.size < this.tracks.length) {
      this.music = new Audio(this.trackUrl());
      this.music.preload = "metadata";
      this.music.addEventListener("ended", () => this.nextTrack());
      this.music.addEventListener("error", () => {
        this.failed.add(this.track);
        if (this.failed.size < this.tracks.length) this.nextTrack();
      });
    }
    const music = this.music;
    if (!music) return;
    this.syncVolume();
    if (!this.active) {
      music.pause();
      if (state === "stopped") {
        try {
          music.currentTime = 0;
        } catch {
          /* optional media */
        }
      }
      return;
    }
    if (
      music.paused &&
      !this.pending &&
      this.failed.size < this.tracks.length
    ) {
      this.pending = true;
      void music
        .play()
        .then(() => {
          if (!this.active) music.pause();
        })
        .catch(() => {
          /* Browser autoplay restrictions never block gameplay. */
        })
        .finally(() => {
          this.pending = false;
        });
    }
  }
}
