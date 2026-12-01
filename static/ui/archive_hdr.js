const panel = document.querySelector("[data-archive-quality]");
export const archiveQuality = panel ? qualityControls(panel) : null;
function qualityControls(panel) {
    const choice = panel.querySelector("select");
    const notice = panel.querySelector("[role=status]");
    const video = document.querySelector("video");
    const audioChoice = document.querySelector("[data-archive-audio] select");
    const standard = new URL(video.src);
    standard.hash = "";
    const sources = {
        sdr: standard.href, hdr: panel.dataset.archiveHdr, high: panel.dataset.archiveSdr, dolby: panel.dataset.archiveDolby,
    };
    const variants = new Map(Array.from(choice.options, option => [option.value, {
            id: option.dataset.qualityId || option.value, label: option.text,
            src: sources[option.value],
        }]));
    let selected = "sdr";
    let switching = false;
    const alternateAudio = () => Boolean(audioChoice && audioChoice.selectedIndex > 0);
    const unavailable = () => new DOMException("Playback quality is unavailable for this video.", "NotSupportedError");
    async function authorize(mode = "sdr") {
        if (alternateAudio())
            throw unavailable();
        const higher = (mode !== "sdr" && variants.get(mode)) || variants.get("high") ||
            variants.get("hdr") || variants.get("dolby");
        const url = new URL(higher.src, location.href);
        url.searchParams.set("availability", "1");
        const result = await fetch(url, { method: "HEAD", signal: AbortSignal.timeout(8000) });
        if (!result.ok)
            throw new DOMException("Playback quality permission changed. Reopen the video.", "NotAllowedError");
    }
    function loaded(mode) {
        choice.value = mode;
        if (selected === mode)
            return;
        selected = mode;
        video.dispatchEvent(new CustomEvent("qualitychange", { detail: { quality: variants.get(mode).id } }));
    }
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
    async function switchQuality(mode, recover = false) {
        if (switching || choice.disabled || alternateAudio())
            throw unavailable();
        switching = true;
        choice.disabled = true;
        if (audioChoice)
            audioChoice.disabled = true;
        const next = variants.get(mode);
        const label = choice.options[choice.selectedIndex]?.text || next.label;
        notice.textContent = "";
        try {
            if (!recover)
                await authorize(mode);
            if (mode === selected && !video.error)
                return next.id;
            if (mode === "high") {
                notice.textContent = "Preparing higher resolution…";
                try {
                    const result = await fetch(next.src, {
                        method: "POST", headers: { "Content-Type": "application/json", "X-CuePorch-Quality": "1" },
                        body: "{}", signal: AbortSignal.timeout(100_000),
                    });
                    if (!result.ok)
                        throw unavailable();
                }
                catch {
                    notice.textContent = "Higher resolution is unavailable. Standard playback is still available.";
                    throw unavailable();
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
                await load(next.src, position);
                loaded(mode);
            }
            catch (error) {
                notice.textContent = mode === "sdr" ? "Standard playback could not load."
                    : `${label} could not load. Returning to standard playback.`;
                if (mode !== "sdr") {
                    try {
                        await load(standard.href, position);
                        loaded("sdr");
                    }
                    catch {
                        notice.textContent = "The video could not load.";
                    }
                }
                throw error;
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
            }
            return next.id;
        }
        finally {
            choice.value = selected;
            if (audioChoice)
                audioChoice.disabled = false;
            choice.disabled = false;
            switching = false;
        }
    }
    choice.onchange = () => { void switchQuality(choice.value).catch(error => { notice.textContent ||= error.message; }); };
    video.addEventListener("cueporch-audio-before-change", () => { choice.disabled = true; });
    video.addEventListener("cueporch-audio-change", () => {
        loaded("sdr");
        choice.disabled = alternateAudio();
        const label = panel.dataset.archiveHdr ? "HDR is" : "Higher resolution is";
        notice.textContent = choice.disabled ? `${label} available with the original audio track.` : "";
    });
    video.addEventListener("error", () => {
        if (!switching && selected !== "sdr") {
            const label = variants.get(selected).label;
            void switchQuality("sdr", true).then(() => {
                notice.textContent ||= `${label} stopped. Switched to standard playback.`;
            }).catch(() => { });
        }
    });
    panel.hidden = false;
    return {
        async list() {
            if (alternateAudio())
                return [];
            await authorize();
            return Array.from(variants, ([mode, { id, label }]) => ({ id, label, active: mode === selected }));
        },
        async current() {
            await authorize(selected);
            if (video.error)
                throw unavailable();
            return variants.get(selected).id;
        },
        select(id) {
            const next = Array.from(variants).find(([, item]) => item.id === id);
            if (!next)
                throw new TypeError("That playback quality is unavailable.");
            return switchQuality(next[0]);
        },
    };
}
