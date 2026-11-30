const data = document.querySelector("#protectedPlayback");
const video = document.querySelector("video[data-protected-start]");
const status = document.querySelector("#protectedPlaybackStatus");
const ns = "urn:mpeg:dash:schema:mpd:2011";
const chunkSeconds = 18;
const keepSeconds = 24;
function parseManifest(text) {
    const root = new DOMParser().parseFromString(text, "application/xml").documentElement;
    const durationMatch = /^PT(?:(\d+)H)?(?:(\d+)M)?(\d+(?:\.\d+)?)S$/.exec(root.getAttribute("mediaPresentationDuration") || "");
    if (root.getAttribute("type") !== "static" || !durationMatch)
        throw new Error("Invalid protected manifest.");
    const duration = Number(durationMatch[1] ?? 0) * 3600 + Number(durationMatch[2] ?? 0) * 60 + Number(durationMatch[3]);
    const tracks = [];
    for (const rep of root.getElementsByTagNameNS(ns, "Representation")) {
        const identity = rep.getAttribute("id");
        const codec = rep.getAttribute("codecs") || "";
        const media = rep.getAttribute("mimeType");
        const template = rep.getElementsByTagNameNS(ns, "SegmentTemplate")[0];
        const scale = Number(template?.getAttribute("timescale"));
        if (!/^[01]$/.test(identity || "") || !scale || !/^(avc1\.[0-9a-f]+|mp4a\.40\.2)$/i.test(codec) ||
            (media !== "video/mp4" && media !== "audio/mp4"))
            throw new Error("Unsupported protected media format.");
        const chunks = [];
        let timestamp = 0;
        for (const entry of template.getElementsByTagNameNS(ns, "S")) {
            const length = Number(entry.getAttribute("d"));
            const count = Number(entry.getAttribute("r") || "0") + 1;
            if (entry.hasAttribute("t"))
                timestamp = Number(entry.getAttribute("t"));
            if (!Number.isSafeInteger(timestamp) || !Number.isSafeInteger(length) || length <= 0 ||
                !Number.isSafeInteger(count) || count <= 0 || count > 100000 || chunks.length + count > 100000) {
                throw new Error("Invalid protected segment timeline.");
            }
            for (let i = 0; i < count; i++) {
                const name = `chunk-stream${identity}-${String(chunks.length + 1).padStart(5, "0")}.m4s`;
                chunks.push({ name, start: timestamp / scale, end: (timestamp + length) / scale });
                timestamp += length;
            }
        }
        if (!chunks.length)
            throw new Error("Protected manifest has no media.");
        tracks.push({ mime: `${media}; codecs="${codec}"`, init: `init-stream${identity}.m4s`, chunks });
    }
    if (!duration || !tracks.some(track => track.mime.startsWith("video/")))
        throw new Error("Protected video is unavailable.");
    return { tracks, duration };
}
function update(buffer, operation) {
    return new Promise((resolve, reject) => {
        const clean = () => {
            buffer.removeEventListener("updateend", complete);
            buffer.removeEventListener("error", failed);
        };
        const complete = () => { clean(); resolve(); };
        const failed = () => { clean(); reject(new Error("Protected media could not be decoded.")); };
        buffer.addEventListener("updateend", complete);
        buffer.addEventListener("error", failed);
        try {
            operation();
        }
        catch (error) {
            clean();
            reject(error);
        }
    });
}
async function enable(video, settings, message) {
    const widevine = settings.keySystem === "com.widevine.alpha";
    const requests = new AbortController();
    let failed = false, filling = false, licensed = false;
    const fail = () => {
        if (failed)
            return;
        failed = true;
        requests.abort();
        video.pause();
        message.textContent = "Protected playback is unavailable. Reload to ask for access again.";
    };
    async function load(url, body) {
        const response = await fetch(url, {
            method: body ? "POST" : "GET", body, cache: "no-store", mode: "same-origin",
            redirect: "error", signal: requests.signal,
            headers: { "X-CuePorch-Protected-Grant": settings.grant,
                ...(body ? { "Content-Type": widevine ? "application/octet-stream" : "application/json" } : {}) },
        });
        if (!response.ok)
            throw new Error("Protected playback access expired.");
        return response;
    }
    window.addEventListener("pagehide", event => { if (!event.persisted)
        requests.abort(); });
    try {
        const manifest = parseManifest(await (await load(settings.manifest)).text());
        const capabilities = (format) => manifest.tracks.filter(track => track.mime.startsWith(format))
            .map(track => ({ contentType: track.mime }));
        const audio = capabilities("audio/");
        const access = await navigator.requestMediaKeySystemAccess(widevine ? "com.widevine.alpha" : "org.w3.clearkey", [{
                initDataTypes: ["cenc"], sessionTypes: ["temporary"], videoCapabilities: capabilities("video/"),
                ...(audio.length ? { audioCapabilities: audio } : {}),
            }]);
        const keys = await access.createMediaKeys();
        await video.setMediaKeys(keys);
        video.addEventListener("error", fail);
        video.addEventListener("encrypted", async (event) => {
            if (licensed || failed || !event.initData)
                return;
            licensed = true;
            try {
                const session = keys.createSession("temporary");
                session.addEventListener("message", async (message) => {
                    if (message.messageType !== "license-request" && message.messageType !== "license-renewal") {
                        fail();
                        return;
                    }
                    try {
                        await session.update(await (await load(settings.license, message.message)).arrayBuffer());
                    }
                    catch {
                        fail();
                    }
                });
                await session.generateRequest(event.initDataType, event.initData);
            }
            catch {
                fail();
            }
        });
        const source = new MediaSource();
        video.src = URL.createObjectURL(source);
        await new Promise(resolve => source.addEventListener("sourceopen", () => resolve(), { once: true }));
        URL.revokeObjectURL(video.src);
        const tracks = manifest.tracks.map(track => ({
            ...track, buffer: source.addSourceBuffer(track.mime), loaded: new Set(),
        }));
        source.duration = manifest.duration;
        const media = (name) => load(new URL(name, new URL(settings.manifest, location.href)).href)
            .then(response => response.arrayBuffer());
        for (const track of tracks) {
            const init = await media(track.init);
            await update(track.buffer, () => track.buffer.appendBuffer(init));
        }
        const start = Math.min(Number(video.dataset.protectedStart) || 0, manifest.duration);
        if (start > 0)
            video.currentTime = start;
        async function fill() {
            if (failed || filling)
                return;
            filling = true;
            const now = video.currentTime;
            try {
                for (const track of tracks) {
                    const { buffer, chunks, loaded } = track;
                    const stale = chunks.filter(chunk => loaded.has(chunk.name) &&
                        (chunk.end < now - keepSeconds || chunk.start > now + chunkSeconds * 2));
                    for (const chunk of stale) {
                        await update(buffer, () => buffer.remove(chunk.start, chunk.end));
                        loaded.delete(chunk.name);
                    }
                    for (const chunk of chunks) {
                        if (chunk.end <= now || chunk.start > now + chunkSeconds || loaded.has(chunk.name))
                            continue;
                        const payload = await media(chunk.name);
                        await update(buffer, () => buffer.appendBuffer(payload));
                        loaded.add(chunk.name);
                    }
                }
                if (source.readyState === "open" && tracks.every(track => track.loaded.has(track.chunks.at(-1).name))) {
                    source.endOfStream();
                }
            }
            catch {
                fail();
            }
            finally {
                filling = false;
                if (!failed && Math.abs(video.currentTime - now) > chunkSeconds / 2)
                    void fill();
            }
        }
        video.addEventListener("seeking", fill);
        video.addEventListener("timeupdate", fill);
        await fill();
    }
    catch {
        fail();
    }
}
if (data && video && status) {
    void enable(video, JSON.parse(data.textContent || "{}"), status);
}
export {};
