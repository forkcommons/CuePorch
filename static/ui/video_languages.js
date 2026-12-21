import { shouldUseChunkedUpload, uploadChunked } from "./library_upload.js";
const identify = document.querySelector("#identify");
const credential = document.querySelector("#languageKey");
const status = document.querySelector("#languagesStatus");
const title = document.querySelector("#languagesTitle");
const pane = document.querySelector("#languagesEditor");
const original = document.querySelector("#sourceLanguage");
const upload = document.querySelector("#uploadSubtitle");
const tracks = document.querySelector("#subtitleTracks");
const editor = document.querySelector("#subtitleEditor");
const editingTitle = document.querySelector("#selectedTrack");
const cues = document.querySelector("#cueRows");
const count = document.querySelector("#transcriptCount");
const search = document.querySelector("#transcriptSearch");
const preview = document.querySelector("#languagePreview");
const previous = document.querySelector("#previousCues");
const next = document.querySelector("#nextCues");
const save = document.querySelector("#saveCues");
const generate = document.querySelector("#generateCaptions");
const captionSetup = document.querySelector("#captionSetupStatus");
const generationStatus = document.querySelector("#captionJobStatus");
const translation = document.querySelector("#translateSubtitles");
const translationSource = translation.querySelector("select");
const translationTarget = translation.querySelector("input");
const translationButton = translation.querySelector("button");
const translationStatus = document.querySelector("#subtitleTranslationStatus");
const endpoint = "/api/library/work/" + encodeURIComponent(document.body.dataset.work || "");
const languages = endpoint + "/languages";
const audio = endpoint + "/audio-tracks";
const audioForm = document.querySelector("#uploadAudio");
const audioSubmit = audioForm.querySelector("button[type=submit]");
const cancelReplacement = document.querySelector("#cancelAudioReplacement");
const audioList = document.querySelector("#audioTracks");
const audioStatus = document.querySelector("#audioUploadStatus");
const audioLanguage = audioForm.elements.namedItem("language");
const audioType = audioForm.elements.namedItem("kind");
const audioFile = audioForm.elements.namedItem("track");
const dubForm = document.querySelector("#dubAudio");
const dubSource = dubForm.elements.namedItem("source");
const dubVoice = dubForm.elements.namedItem("voice");
const dubSubmit = dubForm.querySelector("button[type=submit]");
const dubStatus = document.querySelector("#dubStatus");
const dubActions = document.querySelector("#dubActions");
const dubPreview = document.querySelector("#dubPreview");
const dubEndpoint = endpoint + "/ai-drafts";
const dubPending = ["waiting", "queued", "running"];
let dubReport;
let dubPoll;
let dubSaved;
let dubBusy = false;
const perPage = 30;
let state;
let selected = null;
let draft = [];
let track;
let page = 0;
let captionPoll;
let refreshedJobs = "";
let audioState;
let replacing = null;
let audioBusy = false;
let actionSequence = 0;
credential.value = sessionStorage.getItem("cueporchOperator") || "";
async function request(path, method = "GET", body) {
    const headers = { Authorization: "Bearer " + credential.value };
    if (body && !(body instanceof FormData))
        headers["Content-Type"] = "application/json";
    const response = await fetch(path, {
        method, headers, body: body instanceof FormData ? body : body ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
        const error = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p");
        throw new Error(error?.textContent || `Request failed (${response.status})`);
    }
    return response;
}
async function json(path, method = "GET", body) {
    return (await request(path, method, body)).json();
}
function button(label) {
    const control = document.createElement("button");
    control.type = "button";
    control.textContent = label;
    return control;
}
async function audioAction(callback, done = "") {
    if (audioBusy)
        return;
    audioBusy = true;
    audioSubmit.disabled = audioFile.disabled = true;
    audioStatus.textContent = "";
    try {
        await callback();
        audioStatus.textContent = done;
    }
    catch (error) {
        audioStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        audioBusy = false;
        audioSubmit.disabled = audioFile.disabled = false;
    }
}
function audioReplacement(track) {
    replacing = track;
    audioForm.reset();
    audioLanguage.disabled = audioType.disabled = Boolean(track);
    audioSubmit.textContent = track ? "Replace audio track" : "Upload audio";
    cancelReplacement.hidden = !track;
    if (track) {
        audioLanguage.value = track.language;
        audioType.value = track.kind;
        audioFile.focus();
    }
}
function showAudio(updated) {
    audioState = updated;
    audioForm.hidden = updated.available === false;
    dubForm.hidden = audioForm.hidden;
    updateDubControls();
    audioList.replaceChildren();
    if (!updated.tracks.length) {
        const empty = document.createElement("li");
        empty.textContent = updated.available === false ? "This video has no local playback copy." : "No alternate audio has been added.";
        audioList.append(empty);
    }
    for (const track of updated.tracks) {
        const path = `${audio}/${encodeURIComponent(track.kind)}/${encodeURIComponent(track.language)}`;
        const row = document.createElement("li");
        const type = Array.from(audioType.options).find(option => option.value === track.kind)?.text || track.kind;
        const label = `${track.language} ${type.toLowerCase()}`;
        const replace = button(`Replace ${label}`);
        const download = button(`Download ${label}`);
        const remove = button(`Remove ${label}`);
        replace.onclick = () => { if (!audioBusy)
            audioReplacement(track); };
        download.onclick = () => void audioAction(async () => {
            const uri = URL.createObjectURL(await (await request(path)).blob());
            const link = document.createElement("a");
            link.href = uri;
            link.download = `${track.language}-${track.kind}.${track.format}`;
            link.click();
            setTimeout(() => URL.revokeObjectURL(uri), 1000);
        });
        remove.onclick = () => void audioAction(async () => {
            showAudio(await json(path, "DELETE", { version: audioState.version, revision: track.revision }));
            audioReplacement(null);
        }, "Audio track removed.");
        row.append(`${track.language} · ${type} `, replace, " ", download, " ", remove);
        audioList.append(row);
    }
}
function updateDubControls() {
    const source = dubSource.value;
    const voice = dubVoice.value;
    const voices = dubReport?.dubbing_voices || [];
    const matches = (language, voice) => language === voice.language || language === voice.language.split("-")[0];
    dubSource.replaceChildren(...(state?.tracks || [])
        .filter(track => ["captions", "subtitles"].includes(track.kind) && voices.some(voice => matches(track.language, voice)))
        .map(track => new Option(track.language, track.language)));
    if (Array.from(dubSource.options).some(option => option.value === source))
        dubSource.value = source;
    dubVoice.replaceChildren(...voices.filter(voice => matches(dubSource.value, voice))
        .map(voice => new Option(voice.label + " (" + voice.language + ")", voice.id)));
    if (Array.from(dubVoice.options).some(option => option.value === voice))
        dubVoice.value = voice;
    const stateName = dubReport?.jobs.ai_dubbing?.state || "";
    const busy = dubBusy || dubPending.includes(stateName) || stateName === "draft";
    dubSubmit.disabled = !dubVoice.value || busy || Boolean(dubReport?.capacity || dubReport?.restrictions.ai_dubbing);
    dubSource.disabled = dubVoice.disabled = busy;
}
function closeDubPreview() {
    if (dubPreview.src.startsWith("blob:"))
        URL.revokeObjectURL(dubPreview.src);
    dubPreview.removeAttribute("src");
    dubPreview.load();
    dubPreview.hidden = true;
}
async function dubRequest(method = "GET", data) {
    if (dubBusy)
        return;
    dubBusy = true;
    updateDubControls();
    try {
        const report = await json(dubEndpoint, method, data);
        window.clearTimeout(dubPoll);
        dubReport = report;
        updateDubControls();
        dubActions.replaceChildren();
        const job = report.jobs.ai_dubbing;
        const statuses = {
            waiting: "Waiting for workspace approval.", queued: "Dubbing queued.", running: "Generating dubbed audio.",
            draft: "Listen to the generated dub and save it when ready.", saved: "Dubbed audio saved.",
            cancelled: "Dubbing cancelled.", discarded: "Dubbed audio discarded.", rejected: "Dubbing rejected.",
        };
        dubStatus.textContent = report.restrictions.ai_dubbing || job?.error || (job && statuses[job.state]) || report.capacity
            || (!report.dubbing_voices.length ? "Configure a supported offline speech engine to generate dubbed audio."
                : !dubSource.value ? "Add a saved subtitle track that matches an installed local voice." : "");
        if (!job)
            return;
        const jobData = { step: "ai_dubbing", id: job.id, version: report.version };
        if (dubPending.includes(job.state) || job.state === "draft") {
            const cancel = button(job.state === "draft" ? "Discard dub" : "Cancel dubbing");
            cancel.onclick = () => { closeDubPreview(); void dubRequest("DELETE", jobData); };
            dubActions.append(cancel);
        }
        if (job.state === "draft" && !report.restrictions.ai_dubbing) {
            const listen = button("Load dub preview");
            listen.onclick = () => void action(async () => {
                const response = await request(dubEndpoint + "/" + encodeURIComponent(job.id) + "/dub");
                const url = URL.createObjectURL(await response.blob());
                if (dubReport?.jobs.ai_dubbing?.id !== job.id || dubReport.jobs.ai_dubbing.state !== "draft") {
                    URL.revokeObjectURL(url);
                    return;
                }
                closeDubPreview();
                dubPreview.src = url;
                dubPreview.hidden = false;
            });
            const save = button("Save dubbed audio");
            save.onclick = () => { closeDubPreview(); void dubRequest("PUT", jobData); };
            dubActions.prepend(listen, save);
        }
        if (job.state === "saved" && dubSaved !== job.id) {
            showAudio(await json(audio));
            dubSaved = job.id;
        }
    }
    catch (error) {
        dubStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        dubBusy = false;
        updateDubControls();
        if (dubPending.includes(dubReport?.jobs.ai_dubbing?.state || "")) {
            window.clearTimeout(dubPoll);
            dubPoll = window.setTimeout(() => void dubRequest(), 2000);
        }
    }
}
dubSource.onchange = updateDubControls;
dubForm.onsubmit = event => {
    event.preventDefault();
    if (!dubReport || dubSubmit.disabled || !audioState)
        return;
    const existing = audioState.tracks.find(track => track.kind === "dubbed" && track.language === dubSource.value);
    if (existing && !window.confirm("Replace the currently saved dub for this language?"))
        return;
    closeDubPreview();
    void dubRequest("POST", {
        step: "ai_dubbing", version: dubReport.version, source_language: dubSource.value, voice: dubVoice.value,
        apply: new FormData(dubForm).has("apply"), revision: existing?.revision || "",
    });
};
cancelReplacement.onclick = () => { if (!audioBusy)
    audioReplacement(null); };
const cancelAudioUpload = button("Cancel upload");
cancelAudioUpload.hidden = true;
audioForm.append(cancelAudioUpload);
let audioAbort = null;
cancelAudioUpload.onclick = () => { audioAbort?.abort(); };
audioForm.onsubmit = event => {
    event.preventDefault();
    if (!audioState || audioBusy)
        return;
    const selectedAudio = audioFile.files?.[0];
    if (selectedAudio && shouldUseChunkedUpload(selectedAudio)) {
        const workId = document.body.dataset.work || "";
        audioAbort = new AbortController();
        cancelAudioUpload.hidden = false;
        void audioAction(async () => {
            try {
                const updated = await uploadChunked({
                    file: selectedAudio,
                    target: "alternate_audio",
                    credential: credential.value,
                    params: {
                        work_id: workId,
                        language: audioLanguage.value,
                        kind: audioType.value,
                        version: audioState.version,
                        revision: replacing?.revision || "",
                    },
                    signal: audioAbort.signal,
                    onProgress: info => {
                        if (info.phase === "completing") {
                            audioStatus.textContent = "Finalizing alternate audio...";
                        }
                        else if (info.phase === "retrying") {
                            audioStatus.textContent = `Retrying chunk ${info.chunk} of ${info.totalChunks}...`;
                        }
                        else if (info.phase === "uploading") {
                            audioStatus.textContent = `Uploading chunk ${info.chunk} of ${info.totalChunks}`;
                        }
                    },
                });
                showAudio(updated);
                audioReplacement(null);
            }
            finally {
                audioAbort = null;
                cancelAudioUpload.hidden = true;
            }
        }, "Audio track saved.");
        return;
    }
    const body = new FormData(audioForm);
    body.set("language", audioLanguage.value);
    body.set("kind", audioType.value);
    body.set("version", audioState.version);
    if (replacing)
        body.set("revision", replacing.revision);
    void audioAction(async () => {
        showAudio(await json(audio, "POST", body));
        audioReplacement(null);
    }, "Audio track saved.");
};
async function action(callback, done = "") {
    const sequence = ++actionSequence;
    status.textContent = "";
    try {
        await callback();
        if (sequence === actionSequence)
            status.textContent = done;
    }
    catch (error) {
        if (sequence === actionSequence)
            status.textContent = error instanceof Error ? error.message : String(error);
    }
}
function present(updated) {
    state = updated;
    updateDubControls();
    title.textContent = "Languages for " + state.title;
    original.elements.namedItem("language").value = state.original_language;
    const source = translationSource.value;
    const candidates = state.tracks.filter(track => ["captions", "subtitles"].includes(track.kind));
    translationSource.replaceChildren(...candidates.map(track => new Option(track.language, track.language)));
    if (candidates.some(track => track.language === source))
        translationSource.value = source;
    tracks.replaceChildren();
    if (!state.tracks.length) {
        const blank = document.createElement("li");
        blank.textContent = "No subtitles have been added.";
        tracks.append(blank);
    }
    for (const entry of state.tracks) {
        const path = languages + "/" + encodeURIComponent(entry.language);
        const row = document.createElement("li");
        const name = document.createElement("strong");
        name.textContent = `${entry.language} · ${entry.kind}`;
        const edit = button("Edit " + entry.language);
        const download = button("Download " + entry.language);
        const remove = button("Remove " + entry.language);
        edit.onclick = () => void action(() => openTrack(entry.language));
        download.onclick = () => void action(async () => {
            const blob = await (await request(path + "?download=1")).blob();
            const uri = URL.createObjectURL(blob);
            const link = document.createElement("a");
            link.href = uri;
            link.download = entry.language + ".vtt";
            link.click();
            setTimeout(() => URL.revokeObjectURL(uri), 1000);
        });
        remove.onclick = () => void action(async () => {
            const latest = await json(path);
            present(await json(path, "DELETE", { version: latest.version, revision: latest.revision }));
            await renderJobs();
            if (selected === entry.language) {
                selected = null;
                editor.hidden = true;
            }
        }, "Subtitle track removed.");
        row.append(name);
        if (entry.provenance)
            row.append(" · " + entry.provenance);
        row.append(" ", edit, download, remove);
        tracks.append(row);
    }
}
function formatted(ms) {
    const fraction = String(ms % 1000).padStart(3, "0");
    const seconds = Math.floor(ms / 1000);
    const parts = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
    return parts.map((value) => String(value).padStart(2, "0")).join(":") + "." + fraction;
}
function timestamp(text) {
    const value = /^(?:(\d{1,3}):)?([0-5]\d):([0-5]\d)[.,](\d{3})$/.exec(text);
    if (!value)
        throw new Error("Use timestamps such as 00:00:01.500.");
    const [, hours, minutes, seconds, millis] = value;
    return 1000 * (3600 * Number(hours || 0) + 60 * Number(minutes) + Number(seconds)) + Number(millis);
}
function renderDraft() {
    const query = search.value.trim().toLocaleLowerCase();
    const matches = draft.map((cue, index) => ({ cue, index })).filter(({ cue }) => !query
        || [cue.start, cue.end, cue.text].some((value) => value.toLocaleLowerCase().includes(query)));
    const lastPage = Math.max(0, Math.ceil(matches.length / perPage) - 1);
    page = Math.min(page, lastPage);
    const results = matches.slice(page * perPage, (page + 1) * perPage);
    count.textContent = matches.length === 0 ? "No matching cues."
        : `Showing ${page * perPage + 1}–${page * perPage + results.length} of ${matches.length} cues.`;
    previous.disabled = page === 0;
    next.disabled = page === lastPage;
    cues.replaceChildren();
    for (const { cue, index } of results) {
        const line = document.createElement("li");
        line.value = index + 1;
        for (const [part, word] of [["start", "Start"], ["end", "End"]]) {
            const label = document.createElement("label");
            label.textContent = word;
            const control = document.createElement("input");
            control.value = cue[part];
            control.oninput = () => { cue[part] = control.value; };
            label.append(control);
            line.append(label);
        }
        const label = document.createElement("label");
        label.textContent = "Cue text";
        const text = document.createElement("textarea");
        text.value = cue.text;
        text.maxLength = 4000;
        text.rows = 2;
        text.oninput = () => { cue.text = text.value; };
        label.append(text);
        line.append(label);
        if (!preview.hidden) {
            const jump = button("Jump to cue");
            jump.onclick = () => void action(async () => {
                preview.currentTime = timestamp(cue.start) / 1000;
            });
            line.append(jump);
        }
        const remove = button("Remove cue");
        remove.onclick = () => { draft.splice(index, 1); renderDraft(); };
        line.append(remove);
        cues.append(line);
    }
}
async function openTrack(language) {
    const current = await json(languages + "/" + encodeURIComponent(language));
    selected = language;
    track = current;
    draft = track.cues.map(({ start, end, ...fields }) => ({ ...fields, start: formatted(start), end: formatted(end) }));
    page = 0;
    search.value = "";
    editingTitle.textContent = "Edit " + language + " subtitles";
    editor.hidden = false;
    renderDraft();
}
async function renderJobs(data) {
    clearTimeout(captionPoll);
    if (!data)
        data = await json(endpoint + "/caption-jobs");
    const latest = data.jobs.find(job => !job.source_language);
    const translated = data.jobs.find(job => job.source_language);
    const running = data.jobs.some(job => ["queued", "running", "waiting"].includes(job.state));
    generate.disabled = !data.available || data.setup.state === "model_missing"
        || !state.original_language || Boolean(running);
    translationButton.disabled = !data.translation_available || !translationSource.value || running;
    const messages = {
        queued: "Subtitle generation queued.",
        running: "TextFlowKit is generating subtitles.",
        waiting: "Waiting for caption approval.",
        complete: "TextFlowKit subtitles are ready.",
        superseded: "A later edit or video version replaced this job.",
        rejected: "Subtitle generation was rejected.",
        failed: "TextFlowKit could not generate subtitles.",
    };
    const setupMessages = {
        runtime_missing: "Local TextFlowKit was not found. Automatic subtitles need the separate local runtime; uploaded subtitle files still work.",
        model_missing: "TextFlowKit is installed, but its Whistle speech model file was not found. Finish the local caption setup before generating subtitles.",
        runtime_found: "TextFlowKit is installed. Its speech model could not be checked from this configuration; generate a short caption to confirm local recognition.",
        ready: "TextFlowKit and its Whistle speech model file were found. Generate a short caption to confirm the local model recognizes this recording.",
    };
    captionSetup.textContent = data.restrictions.caption || setupMessages[data.setup.state] || "";
    if (!data.restrictions.caption && !state.original_language) {
        captionSetup.textContent += " Set the original language to prepare automatic subtitles.";
    }
    generationStatus.textContent = latest ? (latest.error || messages[latest.state] || "") : "";
    const translationMessages = {
        queued: "Subtitle translation queued.",
        running: "TextFlowKit is translating subtitles.",
        waiting: "Waiting for translation approval.",
        complete: "Translated subtitles are ready.",
        superseded: "A later subtitle edit or video version replaced this job.",
        rejected: "Subtitle translation was rejected.",
        failed: "TextFlowKit could not translate subtitles.",
    };
    translationStatus.textContent = data.restrictions.translation || (translated ? (translated.error || translationMessages[translated.state] || "")
        : !data.translation_available ? "Configure a local TextFlowKit translation model."
            : !translationSource.value ? "Add a subtitle track to translate." : "");
    const completed = data.jobs.filter(job => job.state === "complete").map(job => job.id).join(",");
    if (completed !== refreshedJobs) {
        refreshedJobs = completed;
        present(await json(languages));
        translationButton.disabled = !data.translation_available || !translationSource.value || running;
    }
    if (running) {
        captionPoll = window.setTimeout(() => void renderJobs().catch((error) => { generationStatus.textContent = String(error); }), 1000);
    }
}
async function load() {
    present(await json(languages));
    sessionStorage.setItem("cueporchOperator", credential.value);
    identify.hidden = true;
    pane.hidden = false;
    void audioAction(async () => { showAudio(await json(audio)); });
    void dubRequest();
    await renderJobs();
    const info = await json(endpoint);
    if (info.preview) {
        const ticket = await json(endpoint + "/ticket", "POST", { sha256: info.preview });
        preview.src = ticket.preview;
        preview.hidden = false;
    }
}
identify.onsubmit = (event) => { event.preventDefault(); void action(load); };
original.onsubmit = (event) => {
    event.preventDefault();
    void action(async () => {
        const settings = new FormData(original);
        const language = settings.get("language");
        present(await json(languages, "PUT", { language, generate: settings.has("generate"), version: state.version }));
        await renderJobs();
    }, "Original language saved.");
};
upload.onsubmit = (event) => {
    event.preventDefault();
    void action(async () => {
        const body = new FormData(upload);
        body.append("version", state.version);
        present(await json(languages, "POST", body));
        upload.reset();
        await openTrack(String(body.get("language")).toLowerCase());
        await renderJobs();
    }, "Subtitles uploaded.");
};
search.oninput = () => { page = 0; renderDraft(); };
previous.onclick = () => { --page; renderDraft(); };
next.onclick = () => { ++page; renderDraft(); };
document.querySelector("#addCue").onclick = () => {
    const start = Math.floor((preview.hidden ? 0 : preview.currentTime) * 1000);
    draft.push({ start: formatted(start), end: formatted(start + 1000), text: "", settings: "" });
    search.value = "";
    page = Math.floor((draft.length - 1) / perPage);
    renderDraft();
    cues.lastElementChild?.querySelector("textarea")?.focus();
};
save.onclick = () => void action(async () => {
    if (!selected)
        return;
    const payload = {
        version: track.version, revision: track.revision,
        cues: draft.map(({ start, end, ...fields }) => ({ ...fields, start: timestamp(start), end: timestamp(end) })),
    };
    present(await json(languages + "/" + encodeURIComponent(selected), "PUT", payload));
    await openTrack(selected);
}, "Subtitles saved.");
generate.onclick = () => void action(async () => {
    const outcome = await json(endpoint + "/caption-jobs", "POST", { version: state.version });
    await renderJobs(outcome);
}, "Subtitle generation requested.");
translation.onsubmit = event => {
    event.preventDefault();
    translationButton.disabled = true;
    void action(async () => {
        try {
            const outcome = await json(endpoint + "/caption-jobs", "POST", {
                version: state.version, source_language: translationSource.value, target_language: translationTarget.value,
            });
            await renderJobs(outcome);
        }
        catch (error) {
            translationButton.disabled = false;
            throw error;
        }
    }, "Subtitle translation requested.");
};
if (credential.value)
    void action(load);
