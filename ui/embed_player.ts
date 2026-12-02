/** CuePorch iframe playback API for websites that host the surrounding page. */

export const PLAYER_CHANNEL = "cueporch-player-v1";
const sdkOrigin = new URL(import.meta.url).origin;
export type PlayerEvent = keyof PlayerEvents;
export interface PlaybackEvent {
  seconds: number;
  duration: number | null;
  percent: number;
  volume: number;
  muted: boolean;
}

export interface CuePoint {
  id: string;
  time: number;
  data: object;
}

export interface Chapter {
  startTime: number;
  title: string;
  index: number;
}

export interface CameraProps {
  yaw: number;
  pitch: number;
  roll: number;
  fov: number;
}

export interface TextTrackInfo {
  language: string;
  kind: string;
  label: string;
  mode: TextTrackMode;
}

export interface AudioTrackInfo {
  language: string | null;
  kind: "main" | "translation" | "descriptions" | "commentary";
  label: string;
  enabled: boolean;
}

export interface QualityInfo {
  id: string;
  label: string;
  active: boolean;
}

export type VideoIdentity = number | string;
export type LoadVideoOptions = VideoIdentity | {id: VideoIdentity};

export type TimeRange = [start: number, end: number];
interface PlayerEvents {
  remoteplaybackavailabilitychange: boolean;
  remoteplaybackconnecting: void;
  remoteplaybackconnect: void;
  remoteplaybackdisconnect: void;
  loaded: {id: VideoIdentity};
  play: PlaybackEvent;
  playing: PlaybackEvent;
  pause: PlaybackEvent;
  ended: PlaybackEvent;
  timeupdate: PlaybackEvent;
  seeking: PlaybackEvent;
  seeked: PlaybackEvent;
  volumechange: PlaybackEvent;
  durationchange: PlaybackEvent;
  progress: {seconds: number; duration: number | null; percent: number};
  playbackratechange: {playbackRate: number};
  texttrackchange: TextTrackInfo | {language: null; kind: null; label: null; mode: "disabled"};
  chapterchange: Chapter;
  qualitychange: {quality: string};
  camerachange: CameraProps;
  cuepoint: CuePoint;
  cuechange: {cues: Array<{text: string; startTime: number; endTime: number}>};
  fullscreenchange: {fullscreen: boolean};
  enterpictureinpicture: undefined;
  leavepictureinpicture: undefined;
  error: {name: string; message: string; code?: number; method?: string};
}

interface Pending {
  resolve(value: unknown): void;
  reject(error: Error): void;
  qualitySrc?: string;
}

export class Player {
  private readonly origin: string;
  private readonly instance = crypto.getRandomValues(new Uint32Array(2)).join("-");
  private sequence = 0;
  private readonly pending = new Map<string, Pending>();
  private readonly events = new Map<PlayerEvent, Set<(event: never) => void>>();
  private readiness?: Promise<void>;
  private loading?: Promise<unknown>;
  private readySrc = "";
  private closed = false;

  private readonly frame: HTMLIFrameElement;

  constructor(element: HTMLElement | string, options?: {id?: VideoIdentity}) {
    const host = typeof element === "string" ? document.getElementById(element) : element;
    let frame = host instanceof HTMLIFrameElement ? host : host?.querySelector("iframe");
    if (host && !frame) {
      const id = options?.id ?? host.dataset.vimeoId;
      const source = String(id ?? "");
      const numeric = /^[1-9][0-9]{0,19}$/.test(source) && (typeof id !== 'number' || Number.isSafeInteger(id));
      if (!numeric && !/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(source)) {
        throw new TypeError("Specify a CuePorch video ID or a migrated Vimeo numeric ID.");
      }
      frame = document.createElement("iframe");
      frame.src = `${sdkOrigin}/embed/${numeric ? 'vimeo' : 'work'}/${source}?api=1`;
      frame.title = "Video player";
      frame.allow = "autoplay; fullscreen; picture-in-picture";
      frame.allowFullscreen = true;
      frame.referrerPolicy = "origin";
      host.append(frame);
    }
    if (!(frame instanceof HTMLIFrameElement)) throw new TypeError("Supply a CuePorch iframe, its container or its element ID.");
    this.frame = frame;
    this.origin = new URL(frame.src, document.baseURI).origin;
    window.addEventListener("message", this.receive);
    frame.addEventListener("load", this.resetReady);
    document.addEventListener("fullscreenchange", this.fullscreenChanged);
  }

  private resetReady = () => {
    this.readiness = undefined;
    for (const operation of this.pending.values()) {
      if (operation.qualitySrc && operation.qualitySrc !== this.frame.src) {
        operation.reject(new DOMException("The video changed before the quality operation finished.", "AbortError"));
      }
    }
  };

  private fullscreen = false;
  private fullscreenChanged = () => {
    const fullscreen = document.fullscreenElement === this.frame;
    if (fullscreen === this.fullscreen) return;
    this.fullscreen = fullscreen;
    this.emit("fullscreenchange", {fullscreen});
  };

  private emit(event: PlayerEvent, value: unknown) {
    for (const listener of this.events.get(event) || []) listener(value as never);
  }

  private receive = ({ source, origin, data }: MessageEvent) => {
    if (source !== this.frame.contentWindow || origin !== this.origin || data?.channel !== PLAYER_CHANNEL) return;
    if (data.event) {
      if (data.event === "qualitychange" && (this.loading || this.readySrc !== this.frame.src)) return;
      if (data.event !== "fullscreenchange" || !("fullscreenElement" in document)) this.emit(data.event, data.value);
      return;
    }
    const operation = this.pending.get(data.id);
    if (operation?.qualitySrc && operation.qualitySrc !== this.frame.src) {
      operation.reject(new DOMException("The video changed before the quality operation finished.", "AbortError"));
      return;
    }
    if (typeof data.error === "string" && operation) {
      const error = new Error(data.error);
      if (typeof data.errorName === "string") error.name = data.errorName;
      operation.reject(error);
    } else operation?.resolve(data.value);
  };

  private async invoke<T>(method: string, value?: unknown): Promise<T> {
    await this.ready();
    return this.request<T>(method, value);
  }

  private request<T>(method: string, value?: unknown, handshake = false): Promise<T> {
    if (this.closed) return Promise.reject(new Error("Player has been disconnected."));
    const id = this.instance + "-" + (++this.sequence);
    const post = () => this.frame.contentWindow?.postMessage({channel: PLAYER_CHANNEL, id, method, value}, this.origin);
    const audioSwitch = method === "selectAudioTrack" || method === "selectDefaultAudioTrack";
    const quality = method === "setQuality" || method === "getQuality" || method === "getQualities";
    const timeoutMs = handshake ? 20000 : method === "setQuality" ? 140000 : audioSwitch ? 65000 : 10000;
    return new Promise<T>((resolve, reject) => {
      const complete = () => {
        clearInterval(retry);
        clearTimeout(timeout);
        this.pending.delete(id);
      };
      const retry = handshake ? window.setInterval(post, 250) : undefined;
      const timeout = window.setTimeout(() => {
        complete();
        const error = new Error("The iframe player did not respond.");
        error.name = "TimeoutError";
        reject(error);
      }, timeoutMs);
      this.pending.set(id, {
        qualitySrc: quality ? this.frame.src : undefined,
        resolve: (result) => { complete(); resolve(result as T); },
        reject: (error) => { complete(); reject(error); },
      });
      post();
    });
  }

  ready(): Promise<void> {
    if (this.loading) return this.loading.then(() => {});
    if (this.closed) return this.request<void>("ready");
    if (this.readySrc !== this.frame.src) this.resetReady();
    if (!this.readiness) {
      this.readySrc = this.frame.src;
      const marker = new URL(this.frame.src, document.baseURI).searchParams.get("player_load");
      const attempt = this.request<void>("ready", marker, true).catch(error => {
        if (this.readiness === attempt) this.resetReady();
        throw error;
      });
      this.readiness = attempt;
    }
    return this.readiness;
  }
  async loadVideo(options: LoadVideoOptions): Promise<VideoIdentity> {
    if (this.loading) {
      throw new DOMException("The player is already loading a video.", "InvalidStateError");
    }
    const id = typeof options === "object" && options !== null ? options.id : options;
    const valid = typeof id === "number" ? Number.isSafeInteger(id) && id > 0 :
      typeof id === "string" && /^(?:[1-9][0-9]{0,19}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.test(id);
    if (!valid) throw new TypeError("Choose a CuePorch video ID or a Vimeo numeric ID.");

    const old = new URL(this.frame.src, document.baseURI);
    const ready = this.ready();
    const switching = this.switchVideo(id, old, ready);
    this.loading = switching;
    try {
      await switching;
    } finally {
      this.loading = undefined;
    }
    this.emit("loaded", {id});
    return id;
  }

  private async switchVideo(id: VideoIdentity, old: URL, ready: Promise<void>) {
    await ready;
    const path = await this.request<string>("resolveLoadVideo", String(id).toLowerCase());
    if (this.closed || this.frame.src !== old.href) {
      throw new DOMException("The embed changed before the video loaded.", "AbortError");
    }
    if (typeof path !== "string" || !/^\/embed\/work\/[0-9a-f-]{36}$/.test(path)) {
      throw new Error("The player returned an invalid video path.");
    }
    const destination = new URL(path, this.origin);
    destination.searchParams.set("api", "1");
    for (const option of ["autoplay", "muted", "loop", "autopause", "dnt"]) {
      const value = old.searchParams.get(option);
      if (value !== null) destination.searchParams.set(option, value);
    }
    await this.navigateFrame(destination);
    return id;
  }

  private async navigateFrame(destination: URL) {
    const marker = crypto.getRandomValues(new Uint32Array(4)).join("-");
    destination.searchParams.set("player_load", marker);
    this.frame.src = destination.href;
    this.resetReady();
    await this.request<void>("ready", marker, true);
    await this.request<void>("loadVideoMetadata");
    if (this.closed || this.frame.src !== destination.href) {
      throw new DOMException("The embed changed before the video loaded.", "AbortError");
    }
    this.readySrc = destination.href;
  }

  async unload(): Promise<void> {
    if (this.loading) {
      throw new DOMException("The player is already loading a video.", "InvalidStateError");
    }
    const destination = new URL(this.frame.src, document.baseURI);
    const resetting = this.ready().then(() => {
      if (this.closed || this.frame.src !== destination.href) {
        throw new DOMException("The embed changed before it could be reset.", "AbortError");
      }
      return this.navigateFrame(destination);
    });
    this.loading = resetting;
    try {
      await resetting;
    } finally {
      this.loading = undefined;
    }
  }

  getVersion() { return this.invoke<number>("getVersion"); }
  play() { return this.invoke<void>("play"); }
  pause() { return this.invoke<void>("pause"); }
  getCurrentTime() { return this.invoke<number>("getCurrentTime"); }
  setCurrentTime(seconds: number) { return this.invoke<number>("setCurrentTime", seconds); }
  getDuration() { return this.invoke<number>("getDuration"); }
  getBuffered() { return this.invoke<TimeRange[]>("getBuffered"); }
  getPlayed() { return this.invoke<TimeRange[]>("getPlayed"); }
  getSeekable() { return this.invoke<TimeRange[]>("getSeekable"); }
  getPaused() { return this.invoke<boolean>("getPaused"); }
  getAutopause() { return this.invoke<boolean>("getAutopause"); }
  setAutopause(autopause: boolean) { return this.invoke<boolean>("setAutopause", autopause); }
  getCameraProps() { return this.invoke<CameraProps>("getCameraProps"); }
  setCameraProps(properties: Partial<CameraProps>) { return this.invoke<CameraProps>("setCameraProps", properties); }
  getEnded() { return this.invoke<boolean>("getEnded"); }
  getSeeking() { return this.invoke<boolean>("getSeeking"); }
  getPlaybackRate() { return this.invoke<number>("getPlaybackRate"); }
  setPlaybackRate(rate: number) { return this.invoke<number>("setPlaybackRate", rate); }
  addCuePoint(time: number, data: object = {}) { return this.invoke<string>("addCuePoint", {time, data}); }
  removeCuePoint(id: string) { return this.invoke<string>("removeCuePoint", id); }
  getCuePoints() { return this.invoke<CuePoint[]>("getCuePoints"); }
  getChapters() { return this.invoke<Chapter[]>("getChapters"); }
  getCurrentChapter() { return this.invoke<Chapter | null>("getCurrentChapter"); }
  getVideoTitle() { return this.invoke<string>("getVideoTitle"); }
  remotePlaybackPrompt() { return this.invoke<void>("remotePlaybackPrompt"); }
  getRemotePlaybackAvailability() {
    return this.invoke<"available" | "unavailable">("getRemotePlaybackAvailability");
  }
  getRemotePlaybackState() { return this.invoke<RemotePlaybackState>("getRemotePlaybackState"); }
  getVideoId() { return this.invoke<VideoIdentity>("getVideoId"); }
  getVideoUrl() { return this.invoke<string>("getVideoUrl"); }
  async getVideoEmbedCode() {
    const watch = new URL(await this.getVideoUrl());
    watch.pathname = watch.pathname.replace("/watch/work/", "/embed/work/");
    watch.searchParams.set("api", "1");
    const frame = document.createElement("iframe");
    frame.src = watch.href;
    frame.title = await this.getVideoTitle();
    frame.allowFullscreen = true;
    return frame.outerHTML;
  }

  async destroy() {
    this.disconnect();
    this.frame.remove();
  }
  getVideoWidth() { return this.invoke<number>("getVideoWidth"); }
  getVideoHeight() { return this.invoke<number>("getVideoHeight"); }
  getQualities() { return this.invoke<QualityInfo[]>("getQualities"); }
  getQuality() { return this.invoke<string>("getQuality"); }
  setQuality(quality: string) { return this.invoke<string>("setQuality", quality); }
  getVolume() { return this.invoke<number>("getVolume"); }
  setVolume(volume: number) { return this.invoke<number>("setVolume", volume); }
  getMuted() { return this.invoke<boolean>("getMuted"); }
  setMuted(muted: boolean) { return this.invoke<boolean>("setMuted", muted); }
  getLoop() { return this.invoke<boolean>("getLoop"); }
  setLoop(loop: boolean) { return this.invoke<boolean>("setLoop", loop); }
  getTextTracks() { return this.invoke<TextTrackInfo[]>("getTextTracks"); }
  enableTextTrack(language: string, kind?: string | null, showing = true) {
    return this.invoke<TextTrackInfo>("enableTextTrack", {language, kind, showing});
  }
  disableTextTrack() { return this.invoke<void>("disableTextTrack"); }
  getAudioTracks() { return this.invoke<AudioTrackInfo[]>("getAudioTracks"); }
  getEnabledAudioTrack() { return this.invoke<AudioTrackInfo>("getEnabledAudioTrack"); }
  getDefaultAudioTrack() { return this.invoke<AudioTrackInfo>("getDefaultAudioTrack"); }
  selectAudioTrack(language: string, kind?: AudioTrackInfo["kind"]) {
    return this.invoke<AudioTrackInfo>("selectAudioTrack", {language, kind});
  }
  selectDefaultAudioTrack() { return this.invoke<AudioTrackInfo>("selectDefaultAudioTrack"); }
  async requestFullscreen() {
    if (document.fullscreenEnabled && navigator.userActivation?.isActive && this.frame.requestFullscreen) {
      // The publisher's gesture belongs to this document. Ask the embedded
      // player to authorize fullscreen before using it on the iframe element.
      const src = this.frame.src;
      await this.invoke<void>("checkFullscreen");
      if (this.frame.src !== src || this.closed) throw new Error("The embed changed before entering fullscreen.");
      if (document.fullscreenElement !== this.frame) {
        await this.fullscreenOperation("requestFullscreen", () => this.frame.requestFullscreen());
      }
    } else {
      await this.invoke<void>("requestFullscreen");
    }
  }
  async exitFullscreen() {
    if (!this.closed && document.fullscreenElement === this.frame) {
      await this.fullscreenOperation("exitFullscreen", () => document.exitFullscreen());
    } else {
      await this.invoke<void>("exitFullscreen");
    }
  }
  async getFullscreen() {
    await this.ready();
    return document.fullscreenElement === this.frame || this.request<boolean>("getFullscreen");
  }
  requestPictureInPicture() { return this.invoke<void>("requestPictureInPicture"); }
  exitPictureInPicture() { return this.invoke<void>("exitPictureInPicture"); }
  getPictureInPicture() { return this.invoke<boolean>("getPictureInPicture"); }

  private async fullscreenOperation(method: string, operation: () => Promise<void>) {
    try {
      await operation();
    } catch (error) {
      if (error instanceof Error || error instanceof DOMException) {
        this.emit("error", {method, name: error.name, message: error.message});
      }
      throw error;
    }
  }

  on<E extends PlayerEvent>(event: E, listener: (value: PlayerEvents[E]) => void) {
    if (!this.events.has(event)) this.events.set(event, new Set());
    this.events.get(event)!.add(listener);
    void this.ready().catch(() => {});
  }

  off<E extends PlayerEvent>(event: E, listener?: (value: PlayerEvents[E]) => void) {
    if (listener) this.events.get(event)?.delete(listener);
    else this.events.delete(event);
  }

  disconnect() {
    window.removeEventListener("message", this.receive);
    this.frame.removeEventListener("load", this.resetReady);
    document.removeEventListener("fullscreenchange", this.fullscreenChanged);
    this.closed = true;
    for (const operation of this.pending.values()) operation.reject(new Error("Player has been disconnected."));
    this.events.clear();
  }
}
