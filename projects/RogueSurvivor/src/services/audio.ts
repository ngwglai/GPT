import { fetchResource } from "./resourceUrl";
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
// Feeding a fetch-backed blob URL to native WebKit media can stall the page.
// Keep the legacy path linear: building MB-sized strings via spread/btoa can
// block several frames on browsers without Uint8Array.toBase64.
export function musicDataUrl(bytes: Uint8Array): string {
  const native = (bytes as Uint8Array & { toBase64?: () => string }).toBase64;
  const prefix = "data:audio/mpeg;base64,";
  if (native) return prefix + native.call(bytes);
  const alphabet =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  const encoded = new Uint8Array(4 * Math.ceil(bytes.length / 3));
  let off = 0;
  for (let i = 0; i < bytes.length; i += 3) {
    const word = (bytes[i] << 16) | (bytes[i + 1] << 8) | bytes[i + 2];
    encoded[off++] = alphabet.charCodeAt(word >>> 18);
    encoded[off++] = alphabet.charCodeAt((word >>> 12) & 63);
    encoded[off++] = alphabet.charCodeAt((word >>> 6) & 63);
    encoded[off++] = alphabet.charCodeAt(word & 63);
  }
  const tail = bytes.length % 3;
  if (tail) encoded[off - 1] = 61; // "="
  if (tail === 1) encoded[off - 2] = 61;
  return prefix + new TextDecoder().decode(encoded);
}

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
  private preparedMusic = new Map<number, Uint8Array>();
  private encodedTrack?: { id: number; url: string };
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
    else if (this.music && this.failed.size < this.tracks.length)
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
    const id = this.ids[this.track];
    const bytes = this.preparedMusic.get(id);
    if (!bytes) return this.tracks[this.track];
    if (this.encodedTrack?.id !== id)
      this.encodedTrack = { id, url: musicDataUrl(bytes) };
    return this.encodedTrack.url;
  }
  preparation(): Preparation[] {
    const music = Object.keys(MUSIC_TRACKS)
      .map(Number)
      .map((id) => ({
        name: MUSIC_TRACKS[id as MusicTrackId],
        group: "地图音乐",
        prepare: async (attempt: number) => {
          const path = "audio/battle-" + id + ".mp3";
          // WebKit may withhold media events before the first user gesture.
          // Keep verified compressed bytes, not twelve players or PCM buffers.
          const response = await fetchResource(path, attempt);
          this.preparedMusic.set(
            id,
            new Uint8Array(await response.arrayBuffer()),
          );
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
