const panel = document.querySelector("[data-archive-hdr]");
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
    const hdr = choice.value === "hdr";
    const resume = !video.paused && !video.ended;
    const position = video.currentTime;
    const rate = video.playbackRate;
    const modes = Array.from(video.textTracks, track => track.mode);
    switching = true;
    choice.disabled = true;
    if (audioChoice)
        audioChoice.disabled = true;
    const preload = video.preload;
    video.preload = "auto";
    video.autoplay = false;
    video.pause();
    notice.textContent = "";
    try {
        await load(hdr ? panel.dataset.archiveHdr : standard.href, position);
    }
    catch {
        notice.textContent = hdr ? "HDR could not load. Returning to standard playback." : "Standard playback could not load.";
        if (hdr) {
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
    notice.textContent = alternate ? "HDR is available with the original audio track." : "";
});
video.addEventListener("error", () => {
    if (!switching && choice.value === "hdr") {
        choice.value = "sdr";
        void switchQuality().then(() => { notice.textContent ||= "HDR stopped. Switched to standard playback."; });
    }
});
panel.hidden = false;
export {};
