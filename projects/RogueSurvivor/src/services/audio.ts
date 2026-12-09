import { resourceUrl } from "./resourceUrl";
import type { Preparation } from "./preload";
import {
  MAP_PLAYLISTS,
  SFX,
  MUSIC_GAINS,
  type MusicTrackId,
} from "../data/audio";
import type { MapId } from "../data/maps";
import { SfxBank, SfxMixer } from "./sfx";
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
  private appliedVolume?: number;
  private inactiveState?: "paused" | "stopped";
  private decoder?: OfflineAudioContext;
  private bank = new SfxBank(
    () => (this.decoder ??= new OfflineAudioContext(1, 1, 44100)),
  );
  private tracks = this.ids.map((id) =>
    resourceUrl("audio/battle-" + id + ".mp3"),
  );
  private unlocked = false;
  private failed = new Set<number>();
  private pending = false;
  private active = false;
  setMap(map: MapId, reset = false) {
    if (this.map === map && !reset) return;
    this.map = map;
    this.ids = MAP_PLAYLISTS[map];
    this.tracks = this.ids.map((id) =>
      resourceUrl("audio/battle-" + id + ".mp3"),
    );
    this.track = 0;
    this.failed.clear();
    if (this.music) this.music.src = this.trackUrl();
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
    if (!this.music) return;
    const volume = Math.max(
      0,
      Math.min(
        1,
        this.settings.music * this.duck * MUSIC_GAINS[this.ids[this.track]],
      ),
    );
    if (volume !== this.appliedVolume) {
      this.music.volume = volume;
      this.appliedVolume = volume;
    }
  }
  constructor(public settings: Settings) {}
  private trackUrl() {
    return this.tracks[this.track];
  }
  preparation(): Preparation[] {
    return [
      ...[...new Set(Object.values(SFX).map((def) => def.file))].map(
        (file) => ({
          name: file,
          group: "战斗音效",
          prepare: async (attempt: number) => {
            if (!(await this.bank.load(file, attempt))) throw new Error(file);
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
        this.mixer = new SfxMixer(this.ctx, this.bank);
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
    // Unlocking on a menu click is not a request to decode the default map.
    if (
      !this.music &&
      this.active &&
      this.unlocked &&
      this.failed.size < this.tracks.length
    ) {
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
      const inactive = state === "stopped" ? "stopped" : "paused";
      // Pause and rewind once on state changes, not on every animation frame.
      if (!this.inactiveState) music.pause();
      if (inactive === "stopped" && this.inactiveState !== "stopped") {
        try {
          if (music.currentTime !== 0) music.currentTime = 0;
        } catch {
          /* optional media */
        }
      }
      this.inactiveState = inactive;
      return;
    }
    this.inactiveState = undefined;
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
