/** CuePorch iframe playback API for websites that host the surrounding page. */
export const PLAYER_CHANNEL = "cueporch-player-v1";
export class Player {
    frame;
    origin;
    instance = crypto.getRandomValues(new Uint32Array(2)).join("-");
    sequence = 0;
    pending = new Map();
    events = new Map();
    readiness;
    readySrc = "";
    closed = false;
    constructor(frame) {
        this.frame = frame;
        this.origin = new URL(frame.src, document.baseURI).origin;
        window.addEventListener("message", this.receive);
        frame.addEventListener("load", this.resetReady);
        document.addEventListener("fullscreenchange", this.fullscreenChanged);
    }
    resetReady = () => { this.readiness = undefined; };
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
        if (source !== this.frame.contentWindow || origin !== this.origin || data?.channel !== PLAYER_CHANNEL)
            return;
        if (data.event) {
            if (data.event !== "fullscreenchange" || !("fullscreenElement" in document))
                this.emit(data.event, data.value);
            return;
        }
        const operation = this.pending.get(data.id);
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
        const post = () => this.frame.contentWindow?.postMessage({ channel: PLAYER_CHANNEL, id, method, value }, this.origin);
        const audioSwitch = method === "selectAudioTrack" || method === "selectDefaultAudioTrack";
        const timeoutMs = handshake ? 20000 : audioSwitch ? 65000 : 10000;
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
                resolve: (result) => { complete(); resolve(result); },
                reject: (error) => { complete(); reject(error); },
            });
            post();
        });
    }
    ready() {
        if (this.closed)
            return this.request("ready");
        if (this.readySrc !== this.frame.src)
            this.resetReady();
        if (!this.readiness) {
            this.readySrc = this.frame.src;
            const attempt = this.request("ready", undefined, true).catch(error => {
                if (this.readiness === attempt)
                    this.resetReady();
                throw error;
            });
            this.readiness = attempt;
        }
        return this.readiness;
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
    getVideoWidth() { return this.invoke("getVideoWidth"); }
    getVideoHeight() { return this.invoke("getVideoHeight"); }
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
