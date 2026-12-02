(function () {
const exports = {};
"use strict";
/** CuePorch iframe playback API for websites that host the surrounding page. */
Object.defineProperty(exports, "__esModule", { value: true });
exports.Player = exports.PLAYER_CHANNEL = void 0;
exports.PLAYER_CHANNEL = "cueporch-player-v1";
const sdkOrigin = new URL(document.currentScript.src).origin;
class Player {
    origin;
    instance = crypto.getRandomValues(new Uint32Array(2)).join("-");
    sequence = 0;
    pending = new Map();
    events = new Map();
    readiness;
    loading;
    readySrc = "";
    closed = false;
    frame;
    constructor(element, options) {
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
        if (!(frame instanceof HTMLIFrameElement))
            throw new TypeError("Supply a CuePorch iframe, its container or its element ID.");
        this.frame = frame;
        this.origin = new URL(frame.src, document.baseURI).origin;
        window.addEventListener("message", this.receive);
        frame.addEventListener("load", this.resetReady);
        document.addEventListener("fullscreenchange", this.fullscreenChanged);
    }
    resetReady = () => {
        this.readiness = undefined;
        for (const operation of this.pending.values()) {
            if (operation.qualitySrc && operation.qualitySrc !== this.frame.src) {
                operation.reject(new DOMException("The video changed before the quality operation finished.", "AbortError"));
            }
        }
    };
    fullscreen = false;
    fullscreenChanged = () => {
        const fullscreen = document.fullscreenElement === this.frame;
        if (fullscreen === this.fullscreen)
            return;
        this.fullscreen = fullscreen;
        this.emit("fullscreenchange", { fullscreen });
    };
    emit(event, value) {
        for (const listener of this.events.get(event) || [])
            listener(value);
    }
    receive = ({ source, origin, data }) => {
        if (source !== this.frame.contentWindow || origin !== this.origin || data?.channel !== exports.PLAYER_CHANNEL)
            return;
        if (data.event) {
            if (data.event === "qualitychange" && (this.loading || this.readySrc !== this.frame.src))
                return;
            if (data.event !== "fullscreenchange" || !("fullscreenElement" in document))
                this.emit(data.event, data.value);
            return;
        }
        const operation = this.pending.get(data.id);
        if (operation?.qualitySrc && operation.qualitySrc !== this.frame.src) {
            operation.reject(new DOMException("The video changed before the quality operation finished.", "AbortError"));
            return;
        }
        if (typeof data.error === "string" && operation) {
            const error = new Error(data.error);
            if (typeof data.errorName === "string")
                error.name = data.errorName;
            operation.reject(error);
        }
        else
            operation?.resolve(data.value);
    };
    async invoke(method, value) {
        await this.ready();
        return this.request(method, value);
    }
    request(method, value, handshake = false) {
        if (this.closed)
            return Promise.reject(new Error("Player has been disconnected."));
        const id = this.instance + "-" + (++this.sequence);
        const post = () => this.frame.contentWindow?.postMessage({ channel: exports.PLAYER_CHANNEL, id, method, value }, this.origin);
        const audioSwitch = method === "selectAudioTrack" || method === "selectDefaultAudioTrack";
        const quality = method === "setQuality" || method === "getQuality" || method === "getQualities";
        const timeoutMs = handshake ? 20000 : method === "setQuality" ? 140000 : audioSwitch ? 65000 : 10000;
        return new Promise((resolve, reject) => {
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
                resolve: (result) => { complete(); resolve(result); },
                reject: (error) => { complete(); reject(error); },
            });
            post();
        });
    }
    ready() {
        if (this.loading)
            return this.loading.then(() => { });
        if (this.closed)
            return this.request("ready");
        if (this.readySrc !== this.frame.src)
            this.resetReady();
        if (!this.readiness) {
            this.readySrc = this.frame.src;
            const marker = new URL(this.frame.src, document.baseURI).searchParams.get("player_load");
            const attempt = this.request("ready", marker, true).catch(error => {
                if (this.readiness === attempt)
                    this.resetReady();
                throw error;
            });
            this.readiness = attempt;
        }
        return this.readiness;
    }
    async loadVideo(options) {
        if (this.loading) {
            throw new DOMException("The player is already loading a video.", "InvalidStateError");
        }
        const id = typeof options === "object" && options !== null ? options.id : options;
        const valid = typeof id === "number" ? Number.isSafeInteger(id) && id > 0 :
            typeof id === "string" && /^(?:[1-9][0-9]{0,19}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.test(id);
        if (!valid)
            throw new TypeError("Choose a CuePorch video ID or a Vimeo numeric ID.");
        const old = new URL(this.frame.src, document.baseURI);
        const ready = this.ready();
        const switching = this.switchVideo(id, old, ready);
        this.loading = switching;
        try {
            await switching;
        }
        finally {
            this.loading = undefined;
        }
        this.emit("loaded", { id });
        return id;
    }
    async switchVideo(id, old, ready) {
        await ready;
        const path = await this.request("resolveLoadVideo", String(id).toLowerCase());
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
            if (value !== null)
                destination.searchParams.set(option, value);
        }
        await this.navigateFrame(destination);
        return id;
    }
    async navigateFrame(destination) {
        const marker = crypto.getRandomValues(new Uint32Array(4)).join("-");
        destination.searchParams.set("player_load", marker);
        this.frame.src = destination.href;
        this.resetReady();
        await this.request("ready", marker, true);
        await this.request("loadVideoMetadata");
        if (this.closed || this.frame.src !== destination.href) {
            throw new DOMException("The embed changed before the video loaded.", "AbortError");
        }
        this.readySrc = destination.href;
    }
    async unload() {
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
        }
        finally {
            this.loading = undefined;
        }
    }
    getVersion() { return this.invoke("getVersion"); }
    play() { return this.invoke("play"); }
    pause() { return this.invoke("pause"); }
    getCurrentTime() { return this.invoke("getCurrentTime"); }
    setCurrentTime(seconds) { return this.invoke("setCurrentTime", seconds); }
    getDuration() { return this.invoke("getDuration"); }
    getBuffered() { return this.invoke("getBuffered"); }
    getPlayed() { return this.invoke("getPlayed"); }
    getSeekable() { return this.invoke("getSeekable"); }
    getPaused() { return this.invoke("getPaused"); }
    getAutopause() { return this.invoke("getAutopause"); }
    setAutopause(autopause) { return this.invoke("setAutopause", autopause); }
    getCameraProps() { return this.invoke("getCameraProps"); }
    setCameraProps(properties) { return this.invoke("setCameraProps", properties); }
    getEnded() { return this.invoke("getEnded"); }
    getSeeking() { return this.invoke("getSeeking"); }
    getPlaybackRate() { return this.invoke("getPlaybackRate"); }
    setPlaybackRate(rate) { return this.invoke("setPlaybackRate", rate); }
    addCuePoint(time, data = {}) { return this.invoke("addCuePoint", { time, data }); }
    removeCuePoint(id) { return this.invoke("removeCuePoint", id); }
    getCuePoints() { return this.invoke("getCuePoints"); }
    getChapters() { return this.invoke("getChapters"); }
    getCurrentChapter() { return this.invoke("getCurrentChapter"); }
    getVideoTitle() { return this.invoke("getVideoTitle"); }
    remotePlaybackPrompt() { return this.invoke("remotePlaybackPrompt"); }
    getRemotePlaybackAvailability() {
        return this.invoke("getRemotePlaybackAvailability");
    }
    getRemotePlaybackState() { return this.invoke("getRemotePlaybackState"); }
    getVideoId() { return this.invoke("getVideoId"); }
    getVideoUrl() { return this.invoke("getVideoUrl"); }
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
    getVideoWidth() { return this.invoke("getVideoWidth"); }
    getVideoHeight() { return this.invoke("getVideoHeight"); }
    getQualities() { return this.invoke("getQualities"); }
    getQuality() { return this.invoke("getQuality"); }
    setQuality(quality) { return this.invoke("setQuality", quality); }
    getVolume() { return this.invoke("getVolume"); }
    setVolume(volume) { return this.invoke("setVolume", volume); }
    getMuted() { return this.invoke("getMuted"); }
    setMuted(muted) { return this.invoke("setMuted", muted); }
    getLoop() { return this.invoke("getLoop"); }
    setLoop(loop) { return this.invoke("setLoop", loop); }
    getTextTracks() { return this.invoke("getTextTracks"); }
    enableTextTrack(language, kind, showing = true) {
        return this.invoke("enableTextTrack", { language, kind, showing });
    }
    disableTextTrack() { return this.invoke("disableTextTrack"); }
    getAudioTracks() { return this.invoke("getAudioTracks"); }
    getEnabledAudioTrack() { return this.invoke("getEnabledAudioTrack"); }
    getDefaultAudioTrack() { return this.invoke("getDefaultAudioTrack"); }
    selectAudioTrack(language, kind) {
        return this.invoke("selectAudioTrack", { language, kind });
    }
    selectDefaultAudioTrack() { return this.invoke("selectDefaultAudioTrack"); }
    async requestFullscreen() {
        if (document.fullscreenEnabled && navigator.userActivation?.isActive && this.frame.requestFullscreen) {
            // The publisher's gesture belongs to this document. Ask the embedded
            // player to authorize fullscreen before using it on the iframe element.
            const src = this.frame.src;
            await this.invoke("checkFullscreen");
            if (this.frame.src !== src || this.closed)
                throw new Error("The embed changed before entering fullscreen.");
            if (document.fullscreenElement !== this.frame) {
                await this.fullscreenOperation("requestFullscreen", () => this.frame.requestFullscreen());
            }
        }
        else {
            await this.invoke("requestFullscreen");
        }
    }
    async exitFullscreen() {
        if (!this.closed && document.fullscreenElement === this.frame) {
            await this.fullscreenOperation("exitFullscreen", () => document.exitFullscreen());
        }
        else {
            await this.invoke("exitFullscreen");
        }
    }
    async getFullscreen() {
        await this.ready();
        return document.fullscreenElement === this.frame || this.request("getFullscreen");
    }
    requestPictureInPicture() { return this.invoke("requestPictureInPicture"); }
    exitPictureInPicture() { return this.invoke("exitPictureInPicture"); }
    getPictureInPicture() { return this.invoke("getPictureInPicture"); }
    async fullscreenOperation(method, operation) {
        try {
            await operation();
        }
        catch (error) {
            if (error instanceof Error || error instanceof DOMException) {
                this.emit("error", { method, name: error.name, message: error.message });
            }
            throw error;
        }
    }
    on(event, listener) {
        if (!this.events.has(event))
            this.events.set(event, new Set());
        this.events.get(event).add(listener);
        void this.ready().catch(() => { });
    }
    off(event, listener) {
        if (listener)
            this.events.get(event)?.delete(listener);
        else
            this.events.delete(event);
    }
    disconnect() {
        window.removeEventListener("message", this.receive);
        this.frame.removeEventListener("load", this.resetReady);
        document.removeEventListener("fullscreenchange", this.fullscreenChanged);
        this.closed = true;
        for (const operation of this.pending.values())
            operation.reject(new Error("Player has been disconnected."));
        this.events.clear();
    }
}
exports.Player = Player;

const namespace = window.CuePorch || (window.CuePorch = {});
namespace.Player = exports.Player;
if (!window.Vimeo) window.Vimeo = {Player: exports.Player};
})();