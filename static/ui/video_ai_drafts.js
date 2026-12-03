const active = ["queued", "waiting", "running", "rendering"];
const messages = {
    queued: "Generation queued.", waiting: "Waiting for operator approval.", running: "Generating with the local model.",
    saved: "Generated result saved.", draft: "Draft ready. Edit it here before saving.",
    rendering: "Rendering the private highlight reel.",
    rejected: "The operator rejected this job.",
};
export function videoAIDrafts(call, previewSource, updateDetails) {
    const panel = document.querySelector("#aiVideoTools");
    const track = document.querySelector("#aiVideoTrack");
    const auto = document.querySelector("#aiVideoAuto");
    const notice = document.querySelector("#aiVideoStatus");
    const tools = Array.from(panel.querySelectorAll("form[data-ai-step]"), form => ({
        form,
        step: form.dataset.aiStep,
        run: form.querySelector("button[data-generate]"),
        result: form.querySelector("[data-result]"),
        status: form.querySelector("[data-state]"),
    }));
    let state;
    let poll;
    function display(next) {
        const previous = state;
        state = next;
        clearTimeout(poll);
        const selected = track.value;
        track.replaceChildren(...next.tracks.map(language => new Option(language, language)));
        if (next.tracks.includes(selected))
            track.value = selected;
        else if (next.tracks.includes(next.original_language))
            track.value = next.original_language;
        track.disabled = next.tracks.length === 0;
        notice.textContent = !next.configured ? "Configure a local Ollama model to generate drafts."
            : !next.tracks.length ? "Add a saved subtitle track in Languages and subtitles." : next.capacity || "";
        for (const { form, step, run, result, status } of tools) {
            const job = next.jobs[step];
            const prior = previous?.jobs[step];
            const restriction = next.restrictions[step];
            run.disabled = Boolean(restriction || next.capacity || !next.configured || !track.value || (job && active.includes(job.state)));
            status.textContent = restriction || (job ? job.error || messages[job.state] || "" : "");
            result.hidden = job?.state !== "draft";
            result.disabled = Boolean(restriction);
            if (step === "ai_highlights") {
                form.querySelector("[data-range-review]").hidden = job?.state !== "draft";
                form.querySelector("[data-saved-reel]").hidden = job?.state !== "saved";
                if (job?.state !== "draft" && prior?.state === "draft") {
                    const video = form.querySelector("[data-range-video]");
                    video.pause();
                    video.hidden = true;
                    video.removeAttribute("src");
                    video.load();
                }
            }
            if (step === "ai_highlights" && job?.state === "saved" && job.result && "work" in job.result) {
                const path = "/operator/videos/" + encodeURIComponent(job.result.work);
                result.querySelector("[data-reel-preview]").href = path;
                result.querySelector("[data-reel-editor]").href = path + "/timeline";
                result.hidden = false;
                status.textContent = "Private highlight reel saved.";
            }
            if (job?.state === "draft" && job.result && result.dataset.draft !== job.id) {
                if ("chapters" in job.result) {
                    const list = form.querySelector("[data-chapters]");
                    list.replaceChildren(...job.result.chapters.map(({ title, timecode }, index) => {
                        const row = document.createElement("fieldset");
                        row.dataset.chapter = "";
                        const legend = document.createElement("legend");
                        legend.textContent = `Chapter ${index + 1}`;
                        const start = document.createElement("input");
                        start.type = "number";
                        start.min = "0";
                        start.step = "1";
                        start.required = true;
                        start.valueAsNumber = timecode;
                        const name = document.createElement("input");
                        name.maxLength = 50;
                        name.required = true;
                        name.value = title;
                        const startLabel = document.createElement("label");
                        startLabel.append("Start (seconds)", start);
                        const titleLabel = document.createElement("label");
                        titleLabel.append("Chapter title", name);
                        const remove = document.createElement("button");
                        remove.type = "button";
                        remove.textContent = "Remove chapter";
                        remove.onclick = () => row.remove();
                        row.append(legend, startLabel, titleLabel, remove);
                        return row;
                    }));
                }
                else if ("description" in job.result) {
                    form.elements.namedItem("title").value = job.result.title;
                    form.elements.namedItem("description").value = job.result.description;
                    form.elements.namedItem("tags").value = job.result.tags.join("\n");
                }
                else if ("clips" in job.result) {
                    showRanges(form, job.result, status, previewSource);
                }
                result.dataset.draft = job.id;
            }
            if (step === "ai_details" && prior && prior.state !== "saved" && job?.state === "saved"
                && job.result && "description" in job.result)
                updateDetails(job.result);
        }
        panel.hidden = false;
        if (Object.values(next.jobs).some(job => active.includes(job.state))) {
            poll = window.setTimeout(() => void load(), 1000);
        }
    }
    async function load() {
        try {
            display(await call("/ai-drafts"));
        }
        catch (error) {
            if (!panel.hidden)
                notice.textContent = error instanceof Error ? error.message : String(error);
        }
    }
    for (const { form, step, run, status } of tools) {
        run.onclick = async () => {
            if (step === "ai_highlights" && !form.reportValidity())
                return;
            run.disabled = true;
            try {
                display(await call("/ai-drafts", "POST", {
                    version: state.version, step, source_language: track.value, apply: auto.checked,
                    ...(step === "ai_highlights" ? {
                        prompt: new FormData(form).get("prompt"), sample_frames: new FormData(form).has("sampleFrames"),
                        apply: new FormData(form).has("saveHighlights"),
                        refine: state.jobs[step]?.state === "draft" ? state.jobs[step]?.id : undefined,
                    } : {}),
                }));
            }
            catch (error) {
                status.textContent = error instanceof Error ? error.message : String(error);
                run.disabled = false;
            }
        };
        form.onsubmit = async (event) => {
            event.preventDefault();
            const job = state.jobs[step];
            if (job?.state !== "draft")
                return;
            const submit = form.querySelector("button[type=submit]");
            const data = new FormData(form);
            const result = step === "ai_highlights" ? { clips: reviewedRanges(form) } : step === "ai_details" ? {
                title: data.get("title"), description: data.get("description"),
                tags: String(data.get("tags")).split("\n").map(tag => tag.trim()).filter(Boolean),
            } : { chapters: Array.from(form.querySelectorAll("[data-chapter]"), row => ({
                    timecode: row.querySelector("input[type=number]").valueAsNumber,
                    title: row.querySelector("input:not([type])").value,
                })) };
            submit.disabled = true;
            try {
                display(await call("/ai-drafts", "PUT", { version: state.version, step, id: job.id, result }));
            }
            catch (error) {
                status.textContent = error instanceof Error ? error.message : String(error);
            }
            finally {
                submit.disabled = false;
            }
        };
    }
    return load;
}
function reviewedRanges(form) {
    return Array.from(form.querySelectorAll("[data-highlight-range]"), row => ({
        start: Math.round(row.querySelector("[data-start]").valueAsNumber * 1000),
        end: Math.round(row.querySelector("[data-end]").valueAsNumber * 1000),
    }));
}
function showRanges(form, { clips, duration }, status, source) {
    const list = form.querySelector("[data-highlight-ranges]");
    const player = form.querySelector("[data-range-video]");
    const save = form.querySelector("button[type=submit]");
    let stopAt = 0;
    player.ontimeupdate = () => {
        if (stopAt && player.currentTime >= stopAt) {
            player.pause();
            player.currentTime = stopAt;
            stopAt = 0;
        }
    };
    save.disabled = false;
    list.replaceChildren(...clips.map(({ start, end }, index) => {
        const row = document.createElement("fieldset");
        row.dataset.highlightRange = "";
        const title = document.createElement("legend");
        title.textContent = `Range ${index + 1}`;
        const times = [["Start (seconds)", start, "start"], ["End (seconds)", end, "end"]];
        const inputs = times.map(([name, time, key]) => {
            const input = document.createElement("input");
            input.type = "number";
            input.min = "0";
            input.max = String(duration / 1000);
            input.step = "0.001";
            input.required = true;
            input.value = String(time / 1000);
            input.dataset[key] = "";
            const label = document.createElement("label");
            label.append(name, input);
            return { label, input };
        });
        const play = document.createElement("button");
        play.type = "button";
        play.textContent = "Preview range";
        play.onclick = async () => {
            const [first, last] = inputs.map(({ input }) => input.valueAsNumber);
            if (inputs.some(({ input }) => !input.reportValidity()) || last - first < 0.0999) {
                status.textContent = "Choose a range of at least 0.1 seconds within the video.";
                return;
            }
            const url = source();
            if (!url) {
                status.textContent = "A playable source preview is unavailable.";
                return;
            }
            player.pause();
            if (player.getAttribute("src") !== url)
                player.setAttribute("src", url);
            player.hidden = false;
            player.currentTime = first;
            stopAt = last;
            try {
                await player.play();
                status.textContent = "Previewing range.";
            }
            catch {
                status.textContent = "The source preview could not play.";
            }
        };
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "Remove range";
        remove.onclick = () => {
            player.pause();
            row.remove();
            save.disabled = !list.children.length;
        };
        row.append(title, ...inputs.map(({ label }) => label), play, remove);
        return row;
    }));
}
