import { archiveAudio } from "./archive_audio.js";
import { archiveQuality } from "./archive_hdr.js";
import { archiveRemotePlayback } from "./archive_remote_playback.js";
import { PLAYER_CHANNEL } from "./embed_player.js";
import { panoramaCamera } from "./panorama_playback.js";
const video = document.querySelector("video");
const player = video.closest(".archive-player");
const canSeek = player?.dataset.seek !== "no";
const captions = player?.querySelector("[data-control=captions]");
const speed = player?.querySelector("[data-control=speed]");
const fullscreenTarget = player ?? video;
const displayMethods = new Set([
    "checkFullscreen", "requestFullscreen", "exitFullscreen", "requestPictureInPicture", "exitPictureInPicture",
]);
let parentOrigin = null;
let autopause = video.dataset.autopause !== "off";
function namedError(name, message) {
    const error = new Error(message);
    error.name = name;
    return error;
}
function availableQuality() {
    if (!archiveQuality)
        throw namedError("NotSupportedError", "Playback quality is unavailable for this embed.");
    return archiveQuality;
}
function bounded(value, max, min = 0) {
    if (typeof value !== "number" || !Number.isFinite(value) || value < min || value > max) {
        throw new RangeError("That value is outside the player range.");
    }
    return value;
}
function boolean(value) {
    if (typeof value !== "boolean")
        throw new TypeError("Choose true or false.");
    return value;
}
function metadata() {
    if (video.readyState >= 1)
        return Promise.resolve();
    if (video.error)
        return Promise.reject(namedError("MediaError", "Video metadata is not available."));
    return new Promise((resolve, reject) => {
        const finish = () => {
            video.removeEventListener("loadedmetadata", ready);
            video.removeEventListener("error", failed);
            clearTimeout(timer);
        };
        const ready = () => { finish(); resolve(); };
        const failed = () => { finish(); reject(namedError("MediaError", "Video metadata is not available.")); };
        const timer = setTimeout(failed, 8000);
        video.addEventListener("loadedmetadata", ready);
        video.addEventListener("error", failed);
    });
}
function ranges(value) {
    return Array.from({ length: value.length }, (_, index) => [value.start(index), value.end(index)]);
}
const chapterOptions = document.querySelectorAll("[data-chapter-menu] option:not([value=''])");
const chapters = Array.from(chapterOptions, (option, i) => ({
    startTime: Number(option.value), title: option.text, index: i + 1,
}));
function currentChapter() {
    if (video.ended || video.currentTime >= video.duration)
        return null;
    return [...chapters].reverse().find(chapter => chapter.startTime <= video.currentTime) ?? null;
}
let timingTrack;
const points = new Map();
let pointId = 0;
function emitCuePoint(point) {
    if (parentOrigin)
        window.parent.postMessage({ channel: PLAYER_CHANNEL, event: "cuepoint", value: point }, parentOrigin);
}
async function addCuePoint(input) {
    if (!input || typeof input !== "object" || !("time" in input) || !("data" in input) ||
        !input.data || typeof input.data !== "object")
        throw new TypeError("Supply a time and cue data.");
    await metadata();
    const time = bounded(input.time, video.duration);
    if (typeof VTTCue === "undefined")
        throw namedError("UnsupportedError", "Timed cues are unavailable.");
    if (!timingTrack) {
        timingTrack = video.addTextTrack("metadata");
        timingTrack.mode = "hidden";
        video.addEventListener("ended", () => {
            for (const { point } of points.values()) {
                if (point.time === video.duration)
                    emitCuePoint(point);
            }
        });
    }
    const point = { id: "cue-" + (++pointId), time, data: input.data };
    const cue = new VTTCue(time, time + 0.1, "");
    if (time < video.duration)
        cue.onenter = () => emitCuePoint(point);
    timingTrack.addCue(cue);
    points.set(point.id, { point, cue });
    return point.id;
}
function removeCuePoint(id) {
    const entry = typeof id === "string" ? points.get(id) : undefined;
    if (!entry || !timingTrack)
        throw namedError("InvalidCuePoint", "Unknown cue point.");
    timingTrack.removeCue(entry.cue);
    points.delete(entry.point.id);
    return entry.point.id;
}
function allowedTextTracks() {
    if (player && !captions)
        return [];
    return Array.from(video.querySelectorAll("track"), item => item.track)
        .filter(track => track.kind === "captions" || track.kind === "subtitles");
}
function trackInfo(track) {
    const { language, kind, label, mode } = track;
    return { language, kind, label, mode };
}
function selection(value) {
    if (typeof value !== "object" || value === null)
        throw new TypeError("Choose a track language.");
    const fields = value;
    const { language, kind, showing = true } = fields;
    if (typeof language !== "string" || !language || (kind != null && typeof kind !== "string")
        || typeof showing !== "boolean")
        throw new TypeError("Invalid track selection.");
    return { language, kind: kind ?? undefined, showing };
}
function availableAudio() {
    if (!archiveAudio)
        throw namedError("NoAlternateAudioTracksError", "No alternate audio is available in this embed.");
    return archiveAudio;
}
function checkFullscreen() {
    if (!fullscreenTarget.requestFullscreen)
        throw namedError("NotSupportedError", "Fullscreen is unavailable in this browser.");
    if ((player && !player.querySelector("[data-control=fullscreen]")) || !document.fullscreenEnabled) {
        throw namedError("NotAllowedError", "Fullscreen is disabled for this embed.");
    }
}
function isFullscreen() {
    return document.fullscreenElement === fullscreenTarget || document.fullscreenElement === video;
}
function camera() {
    if (!panoramaCamera?.supportsCamera()) {
        throw namedError("UnsupportedError", "Camera control requires active 360° playback.");
    }
    return panoramaCamera;
}
function coordinateAutopause() {
    const signal = PLAYER_CHANNEL + "-autopause";
    let started = 0;
    const siblings = () => Array.from({ length: window.parent.length }, (_, index) => window.parent.frames[index]);
    const participates = (frame) => {
        try {
            return frame !== window && Boolean(frame.document.querySelector("video[data-player-api]"));
        }
        catch {
            return false;
        }
    };
    const announce = () => {
        started = performance.timeOrigin + performance.now();
        for (const frame of siblings()) {
            if (participates(frame))
                frame.postMessage({ signal, started }, location.origin);
        }
    };
    video.addEventListener("play", announce);
    if (!video.paused)
        announce();
    window.addEventListener("message", ({ source, origin, data }) => {
        if (!autopause || video.paused || source === window || origin !== location.origin ||
            data?.signal !== signal || !Number.isFinite(data.started))
            return;
        const frames = siblings();
        const peer = frames.findIndex(frame => frame === source);
        if (peer < 0 || !participates(frames[peer]))
            return;
        if (data.started > started || (data.started === started && peer > frames.indexOf(window)))
            video.pause();
    });
}
async function resolveLoadVideo(value) {
    if (!parentOrigin || !video.dataset.playerSwitch || typeof value !== "string") {
        throw namedError("PrivacyError", "This video is unavailable for player switching.");
    }
    const response = await fetch("/api/player/load-video", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CuePorch-Player": "1" },
        body: JSON.stringify({ id: value, grant: video.dataset.playerSwitch, publisher: parentOrigin }),
    });
    if (!response.ok) {
        throw namedError("PrivacyError", "This video is unavailable for player switching.");
    }
    return (await response.json()).path;
}
const commands = {
    ready: () => null,
    resolveLoadVideo,
    loadVideoMetadata: metadata,
    getVersion: () => 1,
    play: () => video.play(),
    pause: () => video.pause(),
    getCurrentTime: () => video.currentTime,
    setCurrentTime: async (value) => {
        if (!canSeek)
            throw namedError("NotAllowedError", "Seeking is disabled for this player.");
        await metadata();
        video.currentTime = bounded(value, video.duration);
        return video.currentTime;
    },
    getDuration: async () => { await metadata(); return video.duration; },
    getBuffered: async () => { await metadata(); return ranges(video.buffered); },
    getPlayed: () => ranges(video.played),
    getSeekable: async () => { await metadata(); return canSeek ? ranges(video.seekable) : []; },
    getPaused: () => video.paused,
    getAutopause: () => autopause,
    setAutopause: (value) => autopause = boolean(value),
    getCameraProps: () => camera().get(),
    setCameraProps: (value) => camera().set(value),
    getEnded: () => video.ended,
    getSeeking: () => video.seeking,
    getPlaybackRate: () => video.playbackRate,
    setPlaybackRate: (value) => {
        if (player && !speed)
            throw namedError("NotAllowedError", "Speed control is disabled for this player.");
        video.playbackRate = bounded(value, 2, .5);
        return video.playbackRate;
    },
    addCuePoint,
    removeCuePoint,
    getCuePoints: () => Array.from(points.values(), item => item.point).sort((a, b) => a.time - b.time),
    getChapters: () => chapters,
    getCurrentChapter: currentChapter,
    getVideoTitle: () => video.getAttribute("aria-label") || "",
    getVideoId: () => {
        const value = video.dataset.sdkId;
        return /^\d+$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : value;
    },
    getVideoUrl: () => new URL(video.dataset.sdkWatch, location.origin).href,
    getVideoWidth: async () => { await metadata(); return video.videoWidth; },
    getVideoHeight: async () => { await metadata(); return video.videoHeight; },
    getQualities: () => archiveQuality?.list() ?? [],
    getQuality: () => availableQuality().current(),
    setQuality: value => availableQuality().select(value),
    getVolume: () => video.volume,
    setVolume: (value) => video.volume = bounded(value, 1),
    getMuted: () => video.muted,
    setMuted: (value) => video.muted = boolean(value),
    getLoop: () => video.loop,
    setLoop: (value) => video.loop = boolean(value),
    getTextTracks: () => allowedTextTracks().map(trackInfo),
    enableTextTrack: (value) => {
        const { language, kind, showing } = selection(value);
        const tracks = allowedTextTracks();
        const localized = tracks.filter(track => track.language.toLowerCase() === language.toLowerCase());
        if (!localized.length)
            throw namedError("InvalidTrackLanguageError", "That caption language is unavailable.");
        const selected = localized.find(track => !kind || kind === track.kind);
        if (!selected)
            throw namedError("InvalidTrackError", "That caption kind is unavailable.");
        for (const track of tracks)
            track.mode = track === selected ? (showing ? "showing" : "hidden") : "disabled";
        return trackInfo(selected);
    },
    disableTextTrack: () => { for (const track of allowedTextTracks())
        track.mode = "disabled"; },
    getAudioTracks: () => archiveAudio?.list() ?? [],
    getEnabledAudioTrack: () => availableAudio().current(),
    getDefaultAudioTrack: () => availableAudio().defaultTrack(),
    selectAudioTrack: (value) => {
        const { language, kind } = selection(value);
        return availableAudio().selectTrack(language, kind);
    },
    selectDefaultAudioTrack: () => availableAudio().selectDefault(),
    checkFullscreen,
    requestFullscreen: () => {
        checkFullscreen();
        if (!isFullscreen())
            return fullscreenTarget.requestFullscreen();
    },
    exitFullscreen: () => {
        if (isFullscreen())
            return document.exitFullscreen();
    },
    getFullscreen: isFullscreen,
    remotePlaybackPrompt: archiveRemotePlayback.prompt,
    getRemotePlaybackAvailability: archiveRemotePlayback.availability,
    getRemotePlaybackState: archiveRemotePlayback.state,
    requestPictureInPicture: async () => {
        if (!video.requestPictureInPicture) {
            throw namedError("NotSupportedError", "Picture-in-picture is unavailable in this browser.");
        }
        if ((player && !player.querySelector("[data-control=pip]")) || video.disablePictureInPicture ||
            video.closest('[data-panorama][data-active="true"]')) {
            throw namedError("NotAllowedError", "Picture-in-picture is disabled for this embed.");
        }
        if (document.pictureInPictureElement !== video)
            await video.requestPictureInPicture();
    },
    exitPictureInPicture: () => {
        if (document.pictureInPictureElement === video)
            return document.exitPictureInPicture();
    },
    getPictureInPicture: () => document.pictureInPictureElement === video,
};
if (window.parent !== window) {
    coordinateAutopause();
    const emit = (event, value) => {
        if (parentOrigin)
            window.parent.postMessage({ channel: PLAYER_CHANNEL, event, value }, parentOrigin);
    };
    const loadMarker = new URLSearchParams(location.search).get("player_load");
    window.addEventListener("message", async ({ source, origin, data }) => {
        if (source !== window.parent || !/^https?:\/\//.test(origin) || data?.channel !== PLAYER_CHANNEL
            || typeof data.id !== "string" || typeof data.method !== "string")
            return;
        if (data.method === "ready") {
            if ((data.value ?? null) !== loadMarker)
                return;
            parentOrigin ??= origin;
        }
        if (parentOrigin !== origin)
            return;
        const send = (result) => window.parent.postMessage({ channel: PLAYER_CHANNEL, id: data.id, ...result }, origin);
        try {
            if (!Object.hasOwn(commands, data.method))
                throw new Error("Unknown player operation.");
            const value = await commands[data.method](data.value);
            send({ value });
        }
        catch (error) {
            const failure = error instanceof Error || error instanceof DOMException ? error : new Error("Playback operation failed.");
            send({ error: failure.message, errorName: failure.name });
            if (displayMethods.has(data.method)) {
                const method = data.method === "checkFullscreen" ? "requestFullscreen" : data.method;
                emit("error", { method, message: failure.message, name: failure.name });
            }
        }
    });
    const events = [
        "play", "playing", "pause", "ended", "timeupdate", "seeking", "seeked", "volumechange", "durationchange",
    ];
    for (const event of events) {
        video.addEventListener(event, () => {
            const duration = Number.isFinite(video.duration) ? video.duration : null;
            emit(event, {
                seconds: video.currentTime, duration, percent: duration ? video.currentTime / duration : 0,
                volume: video.volume, muted: video.muted,
            });
        });
    }
    let previousChapter;
    const chapterChanged = () => {
        if (!parentOrigin || !chapters.length)
            return;
        const chapter = currentChapter();
        if (chapter && chapter.index !== previousChapter)
            emit("chapterchange", chapter);
        previousChapter = chapter?.index;
    };
    video.addEventListener("timeupdate", chapterChanged);
    video.addEventListener("seeked", chapterChanged);
    video.addEventListener("progress", () => {
        const duration = Number.isFinite(video.duration) ? video.duration : null;
        const seconds = video.buffered.length ? video.buffered.end(video.buffered.length - 1) : 0;
        emit("progress", { seconds, duration, percent: duration ? seconds / duration : 0 });
    });
    video.addEventListener("ratechange", () => emit("playbackratechange", { playbackRate: video.playbackRate }));
    video.addEventListener("error", () => emit("error", {
        name: "MediaError", message: "The embedded video could not play.", code: video.error?.code ?? 0,
    }));
    document.addEventListener("fullscreenchange", () => emit("fullscreenchange", { fullscreen: isFullscreen() }));
    video.addEventListener("enterpictureinpicture", () => emit("enterpictureinpicture"));
    video.addEventListener("leavepictureinpicture", () => emit("leavepictureinpicture"));
    video.addEventListener("camerachange", event => emit("camerachange", event.detail));
    video.addEventListener("qualitychange", event => emit("qualitychange", event.detail));
    video.addEventListener("remoteplaybackavailabilitychange", event => {
        emit("remoteplaybackavailabilitychange", event.detail);
    });
    for (const event of ["remoteplaybackconnecting", "remoteplaybackconnect", "remoteplaybackdisconnect"]) {
        video.addEventListener(event, () => emit(event));
    }
    let active = allowedTextTracks().find(track => track.mode !== "disabled");
    let activeMode = active?.mode;
    video.textTracks.addEventListener("change", () => {
        const selected = allowedTextTracks().find(track => track.mode !== "disabled");
        if (selected === active && selected?.mode === activeMode)
            return;
        active = selected;
        activeMode = selected?.mode;
        emit("texttrackchange", selected ? trackInfo(selected) : {
            language: null, kind: null, label: null, mode: "disabled",
        });
    });
    for (const track of allowedTextTracks()) {
        track.addEventListener("cuechange", () => {
            if (track.mode === "disabled")
                return;
            const cues = Array.from(track.activeCues ?? []).filter((cue) => cue instanceof VTTCue)
                .map(({ text, startTime, endTime }) => ({ text, startTime, endTime }));
            emit("cuechange", { cues });
        });
    }
}
