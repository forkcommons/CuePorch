import { eventObservation } from "./event_playback.js";
function selectedCaption(result) {
    if (!Array.isArray(result) || !result.every(track => track &&
        ["disabled", "hidden", "showing"].includes(track.mode)))
        return "unknown";
    const showing = result.filter(track => track.mode === "showing");
    if (!showing.length)
        return "none";
    // PeerTube assigns the caption language to the TextTrack ID.
    const id = showing[0].id;
    return showing.length === 1 && typeof id === "string" && id.length <= 53 &&
        /^[a-z]{2,8}(?:-[a-z0-9]{1,8}){0,5}$/i.test(id) ? `captions:${id.toLowerCase()}` : "unknown";
}
export function measurePeerEventPlayback(frame, token) {
    if (!token)
        return undefined;
    const origin = new URL(frame.src).origin;
    const captions = new Map();
    const report = eventObservation(token, () => Array.from(captions, ([caption, time]) => ["unknown", caption, Math.round(time * 1000)]));
    const listeners = new AbortController();
    const { signal } = listeners;
    let previous;
    let previousCaption = "unknown";
    let pending;
    let requestId = Math.floor(Math.random() * 1_000_000);
    let loaded = false;
    let played = false;
    let playing = false;
    let completed = false;
    let watched = 0;
    let sent = 0;
    function send() {
        sent = performance.now();
        report(played, playing, completed, watched);
    }
    function stop() {
        settle("unknown");
        previous = undefined;
        if (playing) {
            playing = false;
            send();
        }
    }
    function count(delta, caption) {
        if (!delta)
            return;
        if (!captions.has(caption) && captions.size >= 255)
            caption = "unknown";
        captions.set(caption, (captions.get(caption) ?? 0) + delta);
        watched += delta;
    }
    function settle(caption) {
        if (pending)
            count(pending.delta, previousCaption === caption ? caption : "unknown");
        pending = undefined;
        previousCaption = caption;
    }
    // PeerTube uses JSChannel to deliver the Embed API's notifications.
    function handshake(type) {
        frame.contentWindow?.postMessage(JSON.stringify({
            method: "peertube::__ready", params: { type, publish: [] },
        }), origin);
    }
    window.addEventListener("message", event => {
        if (event.origin !== origin || event.source !== frame.contentWindow ||
            typeof event.data !== "string" || event.data.length > 8192)
            return;
        let message;
        try {
            message = JSON.parse(event.data);
        }
        catch {
            return;
        }
        if (!message)
            return;
        if (pending && !message.method && message.id === pending.id) {
            settle(performance.now() - pending.at <= 1000 ? selectedCaption(message.result) : "unknown");
            return;
        }
        const { method, params } = message;
        if (method === "peertube::__ready") {
            if (params?.type === "publish-request")
                handshake("publish-reply");
            return;
        }
        if (method !== "peertube::playbackStatusUpdate")
            return;
        const update = params;
        const position = update?.position;
        const state = update?.playbackState;
        if (typeof position !== "number" || !Number.isFinite(position) || position < 0 ||
            (state !== "playing" && state !== "paused" && state !== "ended" && state !== "unstarted"))
            return;
        const now = performance.now();
        // Count time only when playback advances plausibly between consecutive updates.
        const delta = previous ? position - previous.position : 0;
        const advanced = !!previous && previous.state === "playing" &&
            delta > 0 && delta <= (now - previous.at) / 500 + .2;
        if (pending || !previous || now - previous.at > 1000)
            settle("unknown");
        previous = { position, state, at: now };
        if (state === "playing") {
            pending = { id: ++requestId, at: now, delta: advanced ? delta : 0 };
            frame.contentWindow?.postMessage(JSON.stringify({ method: "peertube::getCaptions", id: pending.id }), origin);
        }
        else {
            if (advanced)
                count(delta, "unknown");
            previousCaption = "unknown";
        }
        played ||= advanced;
        const finished = !completed && played && state === "ended";
        completed ||= finished;
        const active = state === "playing" && (playing || advanced);
        if (!loaded || active !== playing || finished || (advanced && now - sent >= 10000)) {
            playing = active;
            loaded = true;
            send();
        }
    }, { signal });
    frame.addEventListener("load", () => { stop(); handshake("publish-request"); }, { signal });
    window.addEventListener("pagehide", stop, { signal });
    handshake("publish-request");
    return () => { stop(); listeners.abort(); };
}
