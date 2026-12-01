const panel = document.querySelector("[data-archive-quality]");
const choice = panel.querySelector("select");
const notice = panel.querySelector("[role=status]");
const video = document.querySelector("video");
const audioChoice = document.querySelector("[data-archive-audio] select");
const standard = new URL(video.src);
standard.hash = "";
let switching = false;
function load(url, position) {
    return new Promise((resolve, reject) => {
        const listeners = new AbortController();
        const finish = (error) => {
            listeners.abort();
            window.clearTimeout(timeout);
            if (error)
                reject(error);
            else
                resolve();
        };
        const failed = () => finish(new Error("The video could not load."));
        const timeout = window.setTimeout(failed, 15_000);
        video.addEventListener("error", failed, { signal: listeners.signal, once: true });
        video.addEventListener("loadeddata", () => finish(), { signal: listeners.signal, once: true });
        const source = new URL(url, location.href);
        if (position > 0)
            source.hash = "t=" + position;
        video.src = source.href;
    });
}
async function switchQuality() {
    const mode = choice.value;
    const high = mode === "high";
    const hdr = mode === "hdr";
    const label = hdr ? "HDR" : "Higher resolution";
    const next = hdr ? panel.dataset.archiveHdr : high ? panel.dataset.archiveSdr : standard.href;
    switching = true;
    choice.disabled = true;
    if (audioChoice)
        audioChoice.disabled = true;
    notice.textContent = "";
    if (high) {
        notice.textContent = "Preparing higher resolution…";
        try {
            const response = await fetch(next, {
                method: "POST", headers: { "Content-Type": "application/json", "X-CuePorch-Quality": "1" },
                body: "{}", signal: AbortSignal.timeout(100_000),
            });
            if (!response.ok)
                throw new Error("Higher resolution is unavailable.");
        }
        catch {
            choice.value = "sdr";
            notice.textContent = "Higher resolution is unavailable. Standard playback is still available.";
            choice.disabled = false;
            if (audioChoice)
                audioChoice.disabled = false;
            switching = false;
            return;
        }
    }
    const resume = !video.paused && !video.ended;
    const position = video.currentTime;
    const rate = video.playbackRate;
    const modes = Array.from(video.textTracks, track => track.mode);
    const preload = video.preload;
    video.preload = "auto";
    video.autoplay = false;
    video.pause();
    notice.textContent = "";
    try {
        await load(next, position);
    }
    catch {
        notice.textContent = mode === "sdr" ? "Standard playback could not load."
            : `${label} could not load. Returning to standard playback.`;
        if (mode !== "sdr") {
            choice.value = "sdr";
            await load(standard.href, position).catch(() => { notice.textContent = "The video could not load."; });
        }
    }
    finally {
        video.playbackRate = rate;
        for (const [index, track] of Array.from(video.textTracks).entries()) {
            if (modes[index])
                track.mode = modes[index];
        }
        if (resume && video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
            await video.play().catch(() => { notice.textContent ||= "Select Play to resume."; });
        }
        video.preload = preload;
        if (audioChoice)
            audioChoice.disabled = false;
        choice.disabled = false;
        switching = false;
    }
}
choice.onchange = () => void switchQuality();
video.addEventListener("cueporch-audio-before-change", () => { choice.disabled = true; });
video.addEventListener("cueporch-audio-change", () => {
    choice.value = "sdr";
    const alternate = Boolean(audioChoice && audioChoice.selectedIndex > 0);
    choice.disabled = alternate;
    const label = panel.dataset.archiveHdr ? "HDR is" : "Higher resolution is";
    notice.textContent = alternate ? `${label} available with the original audio track.` : "";
});
video.addEventListener("error", () => {
    if (!switching && choice.value !== "sdr") {
        const label = choice.value === "hdr" ? "HDR" : "Higher resolution";
        choice.value = "sdr";
        void switchQuality().then(() => { notice.textContent ||= `${label} stopped. Switched to standard playback.`; });
    }
});
panel.hidden = false;
export {};
