const panel = document.querySelector("[data-archive-audio]");
export const archiveAudio = panel ? createAudioControls(panel, document.querySelector("video")) : null;
export function createAudioControls(panel, video, onSelection) {
    const choice = panel.querySelector("select");
    const notice = panel.querySelector("[data-audio-status]");
    const download = document.querySelector("[data-audio-download]");
    const originalDownload = download?.href;
    const original = new URL(video.src);
    original.hash = "";
    let selected = choice.options[0];
    const lifetime = new AbortController();
    const { signal } = lifetime;
    function source(option) {
        return option.dataset.src || original.href;
    }
    function ready(event, change) {
        return new Promise((resolve, reject) => {
            const listeners = new AbortController();
            const wait = window.setTimeout(() => fail(), 15_000);
            const cleanup = () => {
                window.clearTimeout(wait);
                listeners.abort();
                signal.removeEventListener("abort", fail);
            };
            const fail = () => { cleanup(); reject(new Error("Audio playback could not load.")); };
            if (signal.aborted) {
                fail();
                return;
            }
            signal.addEventListener("abort", fail, { once: true });
            video.addEventListener(event, () => { cleanup(); resolve(); }, { signal: listeners.signal, once: true });
            video.addEventListener("error", fail, { signal: listeners.signal, once: true });
            try {
                change();
            }
            catch {
                fail();
            }
        });
    }
    async function switchAudio(next) {
        if (choice.disabled)
            throw new Error("An audio track is still loading.");
        if (next === selected)
            return;
        const position = video.currentTime;
        const rate = video.playbackRate;
        const playing = !video.paused && !video.ended;
        const modes = Array.from(video.textTracks, track => track.mode);
        const pickerHadFocus = document.activeElement === choice;
        choice.disabled = true;
        video.autoplay = false;
        notice.textContent = "Loading audio…";
        video.dispatchEvent(new Event("cueporch-audio-before-change"));
        video.pause();
        async function load(option) {
            await ready("loadedmetadata", () => { video.src = source(option); video.load(); });
            video.playbackRate = rate;
            for (const [index, track] of Array.from(video.textTracks).entries()) {
                if (modes[index])
                    track.mode = modes[index];
            }
            const destination = Math.min(position, video.duration);
            if (Number.isFinite(destination) && destination > 0.01) {
                await ready("seeked", () => { video.currentTime = destination; });
            }
            selected = option;
            onSelection?.(option);
            video.dataset.audioTrack = option.value;
            video.dataset.analyticsAudioTrack = option.dataset.analyticsTrack || "original";
            if (download) {
                const link = option.dataset.download || (option === choice.options[0] ? originalDownload : undefined);
                const path = new URL(link || source(option), window.location.href);
                path.searchParams.set("download", "1");
                download.href = path.href;
            }
        }
        let failure;
        try {
            await load(next);
            notice.textContent = `${next.text} selected.`;
        }
        catch {
            if (signal.aborted)
                return;
            failure = new Error("The requested audio track could not load.");
            try {
                await load(selected);
                notice.textContent = "Could not switch audio. The previous track was restored.";
            }
            catch {
                notice.textContent = "Audio could not load. Reopen the video to try again.";
            }
        }
        finally {
            if (!signal.aborted) {
                choice.value = selected.value;
                video.dispatchEvent(new Event("cueporch-audio-change"));
                if (playing && video.readyState >= HTMLMediaElement.HAVE_METADATA) {
                    await video.play().catch(() => {
                        notice.textContent = `${notice.textContent} Select Play to resume.`.trim();
                    });
                }
                if (!signal.aborted) {
                    choice.disabled = false;
                    const focusWasLost = pickerHadFocus &&
                        (document.activeElement === document.body || document.activeElement === null);
                    if (focusWasLost && document.contains(choice))
                        choice.focus({ preventScroll: true });
                }
            }
        }
        if (failure)
            throw failure;
    }
    function describe(option) {
        const [kind, language] = option.value.split(":");
        const kinds = { original: "main", dubbed: "translation", description: "descriptions", commentary: "commentary" };
        return {
            language: language ?? null, kind: kinds[kind],
            label: option.text, enabled: selected === option,
        };
    }
    async function select(option) {
        await switchAudio(option);
        return describe(selected);
    }
    choice.onchange = () => {
        const next = choice.selectedOptions[0];
        if (next)
            void select(next).catch(() => { });
    };
    panel.hidden = false;
    return {
        destroy: () => {
            lifetime.abort();
            panel.hidden = true;
            choice.disabled = false;
            choice.onchange = null;
            notice.textContent = "";
        },
        list: () => Array.from(choice.options, describe),
        current: () => describe(selected),
        defaultTrack: () => describe(choice.options[0]),
        selectDefault: () => select(choice.options[0]),
        selectTrack: (language, kind) => {
            const track = Array.from(choice.options).find(option => {
                const info = describe(option);
                return info.language?.toLowerCase() === language.toLowerCase() && (!kind || info.kind === kind);
            });
            if (!track) {
                const error = new Error("No audio track matches that language and kind.");
                error.name = "NoMatchingAudioTrackError";
                throw error;
            }
            return select(track);
        },
    };
}
