import { drawRecording, drawStudioLogo } from "./recording_composition.js";
import { readStudioImage } from "./live_slides.js";
import { speakerRequest } from "./speaker_connection.js";
const element = (id) => document.getElementById(id);
const button = (id) => element(id);
const field = (form, key) => form.elements.namedItem(key);
function placeImage(context, image, x, y, w, h) {
    const scale = Math.min(w / image.naturalWidth, h / image.naturalHeight);
    const width = image.naturalWidth * scale, height = image.naturalHeight * scale;
    context.drawImage(image, x + (w - width) / 2, y + (h - height) / 2, width, height);
}
function paint(context, frame, camera, screen, lowerThird, transparentCamera, guests = []) {
    const { scene, brand, image, logo, video, slide } = frame;
    const { width, height } = context.canvas;
    const font = frame.font?.family ?? (brand.font === "mono" ? "monospace" : brand.font === "serif" ? "serif" : "system-ui");
    const isTitle = scene.layout === "title";
    const layout = scene.layout === "title" ? "screen" : scene.layout;
    drawRecording(context, { layout, color: scene.color, background: scene.background, transparentCamera }, isTitle ? null : camera, video || slide?.image || (isTitle ? null : screen), guests);
    context.save();
    context.fillStyle = brand.text;
    context.textBaseline = "middle";
    if (!video && !slide && image && isTitle)
        placeImage(context, image, 0, 0, width, height);
    else if (!video && !slide && isTitle) {
        context.textAlign = "center";
        context.font = `600 ${Math.max(14, height * .09)}px ${font}`;
        context.fillText(scene.title, width / 2, height * .44, width * .90);
        context.font = `${Math.max(10, height * .045)}px ${font}`;
        context.fillText(scene.subtitle, width / 2, height * .56, width * .84);
    }
    if (logo)
        drawStudioLogo(context, logo);
    if (lowerThird && scene.headline) {
        context.textAlign = "left";
        context.fillStyle = brand.primary;
        context.fillRect(width * .035, height * .78, width * .69, height * .155);
        context.fillStyle = brand.text;
        context.font = `600 ${Math.max(11, height * .045)}px ${font}`;
        context.fillText(scene.headline, width * .061, height * .823, width * .63);
        context.font = `${Math.max(9, height * .031)}px ${font}`;
        context.fillText(scene.credit, width * .061, height * .885, width * .63);
    }
    context.restore();
}
export function setupSceneDeck(path, credential, changed, useAudio) {
    const panel = element("studioScenes");
    const form = element("studioSceneForm");
    const brandForm = element("studioBrandForm");
    const brandKit = element("studioBrandKit");
    const applyKit = button("applyStudioBrandKit");
    const uploadForm = element("studioSlideUpload");
    const presentationChoice = field(form, "presentation");
    const sceneClip = field(form, "clip");
    const sceneLayout = field(form, "layout");
    const selectedTemplate = element("studioTemplate");
    const report = element("studioSceneStatus");
    const draftNotice = element("studioDraftNotice");
    const draftNoticeText = element("studioDraftNoticeText");
    const discardDraft = button("discardStudioDraft");
    const preview = element("studioPreview").getContext("2d", { alpha: false });
    const previews = new Map();
    const fonts = new Map();
    const fontSelect = field(brandForm, "font");
    const fontPresets = Array.from(fontSelect.options);
    panel.inert = true;
    let closed = false;
    let deck;
    let selected;
    let current;
    let previewSlide;
    let lowerThird = false;
    let working = false;
    let loading = false;
    let following = false;
    let restoringDrafts = false;
    let recoveredDraft = false;
    let lastSlideLibrarySync = 0;
    const presentationPath = `${path}/slides`;
    const programPath = `${presentationPath}/program`;
    async function request(body) {
        const headers = { Authorization: "Bearer " + credential() };
        if (body)
            headers["Content-Type"] = "application/json";
        const response = await fetch(path, { method: body ? "PUT" : "GET", headers,
            body: body ? JSON.stringify(body) : undefined });
        if (!response.ok) {
            const detail = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent;
            throw new Error(detail || "Studio scenes are unavailable.");
        }
        return await response.json();
    }
    function readForm() {
        const all = Object.fromEntries(new FormData(form));
        const clip = deck?.videos.find((video) => JSON.stringify([video.work, video.cut]) === all.clip);
        return { ...all, id: selected, image: all.image || null, clip: clip ? [clip.work, clip.cut] : null,
            presentation: all.presentation || null };
    }
    function updateSceneMedia() {
        sceneClip.disabled = presentationChoice.disabled = sceneLayout.value === "camera" || sceneLayout.value === "grid";
        void loadSlidePreview();
    }
    function choosePresentations(items) {
        presentationChoice.replaceChildren(new Option("None", ""), ...items.map((item) => new Option(`${item.title} (${item.format.toUpperCase()}, ${item.pages} slides)`, item.id)));
    }
    function updatePresentations(items) {
        if (!deck || deck.presentations.map(item => item.id).join() === items.map(item => item.id).join())
            return;
        const choice = presentationChoice.value;
        deck.presentations = items;
        choosePresentations(items);
        presentationChoice.value = choice;
    }
    // Keep rehearsed edits local to this tab and credential. Only an explicit
    // scene/brand save updates the shared deck that other operators can take live.
    let draftKey = "";
    let drafts = {};
    function fallbackFingerprint(value) {
        let first = 0x811c9dc5;
        let second = 0x9e3779b9;
        for (let index = 0; index < value.length; index += 1) {
            const code = value.charCodeAt(index);
            first = Math.imul(first ^ code, 0x01000193);
            second = Math.imul(second ^ code, 0x85ebca6b);
        }
        return (first >>> 0).toString(16).padStart(8, "0")
            + (second >>> 0).toString(16).padStart(8, "0");
    }
    async function studioDraftKey() {
        const secret = credential();
        const subtle = globalThis.crypto?.subtle;
        if (!subtle)
            return `cueporch.studio:${path}:fallback-${fallbackFingerprint(secret)}`;
        const digest = await subtle.digest("SHA-256", new TextEncoder().encode(secret));
        return "cueporch.studio:" + path + ":" + Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
    }
    function readDrafts() {
        if (!draftKey)
            return {};
        try {
            const stored = JSON.parse(sessionStorage.getItem(draftKey) || "{}");
            if (!stored || typeof stored !== "object" || Array.isArray(stored))
                return {};
            const loaded = {};
            for (const [id, candidate] of Object.entries(stored)) {
                if (!candidate || typeof candidate !== "object" || Array.isArray(candidate))
                    continue;
                const { base, values } = candidate;
                if (typeof base !== "string" || !values || typeof values !== "object" || Array.isArray(values))
                    continue;
                const copied = {};
                for (const [name, value] of Object.entries(values)) {
                    if (typeof value === "string")
                        copied[name] = value;
                }
                loaded[id] = { base, values: copied };
            }
            return loaded;
        }
        catch {
            return {};
        }
    }
    function persistDrafts() {
        if (!draftKey)
            return;
        try {
            if (Object.keys(drafts).length)
                sessionStorage.setItem(draftKey, JSON.stringify(drafts));
            else
                sessionStorage.removeItem(draftKey);
        }
        catch {
            report.textContent = "This browser could not retain the Studio draft.";
        }
    }
    function formValues(target) {
        const values = {};
        for (const item of Array.from(target.elements)) {
            if (item instanceof HTMLInputElement || item instanceof HTMLSelectElement
                || item instanceof HTMLTextAreaElement) {
                if (item.name && item.type !== "submit" && item.type !== "button")
                    values[item.name] = item.value;
            }
        }
        return values;
    }
    function setFormValue(target, name, value) {
        const control = target.elements.namedItem(name);
        if (control instanceof HTMLInputElement || control instanceof HTMLSelectElement
            || control instanceof HTMLTextAreaElement) {
            control.value = value;
        }
    }
    function updateDraftNotice() {
        const pending = Object.keys(drafts).length > 0;
        if (!pending)
            recoveredDraft = false;
        draftNotice.hidden = !pending;
        discardDraft.hidden = !pending;
        draftNoticeText.textContent = !pending ? "" : recoveredDraft
            ? "Unsaved Studio scene or brand edits were restored in this tab. Save or discard them before leaving."
            : "Unsaved Studio scene or brand edits are kept in this tab until you save or discard them.";
    }
    function captureDraft(target, id, original) {
        if (!draftKey)
            return;
        drafts[id] = { base: JSON.stringify(original), values: formValues(target) };
        persistDrafts();
        updateDraftNotice();
    }
    function pruneDrafts(value) {
        let changed = false;
        for (const id of Object.keys(drafts)) {
            const original = id === "brand"
                ? value.brand
                : value.scenes.find(scene => scene.id === id);
            if (!original || drafts[id].base !== JSON.stringify(original)) {
                delete drafts[id];
                changed = true;
            }
        }
        if (changed)
            persistDrafts();
    }
    form.addEventListener("input", () => {
        const scene = deck?.scenes.find(item => item.id === selected);
        if (scene)
            captureDraft(form, scene.id, scene);
    });
    brandForm.addEventListener("input", () => {
        if (deck)
            captureDraft(brandForm, "brand", deck.brand);
    });
    function restoreDraft(target, id, original) {
        const draft = drafts[id];
        if (!draft)
            return false;
        if (draft.base !== JSON.stringify(original)) {
            delete drafts[id];
            persistDrafts();
            return false;
        }
        const differs = Array.from(target.elements).some(item => {
            if (!(item instanceof HTMLInputElement || item instanceof HTMLSelectElement
                || item instanceof HTMLTextAreaElement))
                return false;
            if (!item.name || item.type === "submit" || item.type === "button")
                return false;
            const value = draft.values[item.name];
            return typeof value === "string" && item.value !== value;
        });
        if (!differs) {
            delete drafts[id];
            persistDrafts();
            return false;
        }
        for (const [name, value] of Object.entries(draft.values))
            setFormValue(target, name, value);
        return true;
    }
    discardDraft.onclick = () => {
        if (!deck)
            return;
        drafts = {};
        recoveredDraft = false;
        persistDrafts();
        updateDraftNotice();
        showDeck(deck);
        report.textContent = "Unsaved Studio draft discarded.";
    };
    function showDeck(value) {
        deck = value;
        button("addStudioScene").disabled = false;
        button("saveStudioBrand").disabled = false;
        button("importStudioSlides").disabled = false;
        selectedTemplate.replaceChildren(...value.templates.map((item, index) => new Option(item.title, String(index))));
        for (const [target, key] of [[form, "image"], [brandForm, "logo"]]) {
            field(target, key).replaceChildren(new Option("None", ""), ...value.images.map(item => new Option(item.title, item.id)));
        }
        field(form, "clip").replaceChildren(new Option("None", ""), ...value.videos.map((video) => new Option(video.title, JSON.stringify([video.work, video.cut]))));
        choosePresentations(value.presentations);
        fontSelect.replaceChildren(...fontPresets);
        if (value.brand.font?.startsWith("custom-")) {
            fontSelect.add(new Option("Brand kit font", value.brand.font));
        }
        for (const [key, setting] of Object.entries(value.brand))
            field(brandForm, key).value = setting || "";
        let restored = restoreDraft(brandForm, "brand", value.brand);
        brandKit.replaceChildren(new Option("Choose a brand kit", ""), ...value.brand_kits.map(kit => new Option(kit.name, kit.id)));
        applyKit.disabled = true;
        const list = element("studioSceneList");
        list.replaceChildren();
        for (const [index, scene] of value.scenes.entries()) {
            const item = document.createElement("li");
            const choose = document.createElement("button");
            choose.type = "button";
            choose.textContent = scene.title;
            choose.setAttribute("aria-pressed", String(selected === scene.id));
            choose.onclick = () => { selected = scene.id; showDeck(value); };
            item.append(choose);
            for (const [label, delta] of [["Move scene up", -1], ["Move scene down", 1]]) {
                const move = document.createElement("button");
                move.type = "button";
                move.textContent = label;
                move.disabled = index + delta < 0 || index + delta >= value.scenes.length;
                move.setAttribute("aria-label", `${label} (${scene.title})`);
                move.onclick = () => run(async () => {
                    const next = [...value.scenes];
                    next.splice(index, 1);
                    next.splice(index + delta, 0, scene);
                    await save(next);
                });
                item.append(move);
            }
            list.append(item);
        }
        const editing = value.scenes.find(scene => scene.id === selected);
        form.hidden = !editing;
        if (editing) {
            presentationChoice.value = "";
            for (const [key, setting] of Object.entries(editing)) {
                if (key === "clip")
                    field(form, key).value = setting ? JSON.stringify(setting) : "";
                else if (key !== "id")
                    field(form, key).value = typeof setting === "string" ? setting : "";
            }
            restored = restoreDraft(form, editing.id, editing) || restored;
            void asset(editing.image).catch(() => { });
            updateSceneMedia();
        }
        if (restoringDrafts && restored)
            recoveredDraft = true;
        updateDraftNotice();
        void asset(value.brand.logo).catch(() => { });
        void loadFont(value.brand.font).catch(() => { report.textContent = "The brand kit font could not be loaded."; });
    }
    async function loadFont(value) {
        if (!value?.startsWith("custom-"))
            return undefined;
        if (fonts.has(value))
            return fonts.get(value);
        const digest = value.slice("custom-".length);
        const response = await fetch(`/api/library/brand-kits/font/${encodeURIComponent(digest)}`, {
            headers: { Authorization: "Bearer " + credential() },
        });
        if (!response.ok)
            throw new Error("The brand kit font could not be loaded.");
        const face = await new FontFace(`cueporch-${value}`, await response.arrayBuffer()).load();
        if (closed)
            return undefined;
        const existing = fonts.get(value);
        if (existing)
            return existing;
        document.fonts.add(face);
        fonts.set(value, face);
        return face;
    }
    async function asset(uid) {
        if (!uid)
            return undefined;
        const current = previews.get(uid);
        if (current)
            return current.image;
        const { image, url } = await readStudioImage(`${path}/image/${encodeURIComponent(uid)}`, credential());
        if (previews.has(uid))
            URL.revokeObjectURL(url);
        else
            previews.set(uid, { image, url });
        return previews.get(uid).image;
    }
    async function loadSlide(presentation, page) {
        const { image, url } = await readStudioImage(`${presentationPath}/${encodeURIComponent(presentation.id)}/${page}`, credential(), AbortSignal.timeout(8000));
        URL.revokeObjectURL(url);
        return { presentation, page, image };
    }
    async function loadSlidePreview() {
        const presentation = presentationChoice.disabled ? undefined :
            deck?.presentations.find((item) => item.id === presentationChoice.value);
        if (!presentation) {
            previewSlide = undefined;
            return;
        }
        try {
            const result = await loadSlide(presentation, 0);
            if (!presentationChoice.disabled && presentationChoice.value === presentation.id)
                previewSlide = result;
        }
        catch (error) {
            if (!presentationChoice.disabled && presentationChoice.value === presentation.id)
                report.textContent = String(error);
        }
    }
    async function loadClip(clip) {
        if (!clip)
            return undefined;
        const [work, cut] = clip;
        const response = await fetch(`/api/library/work/${encodeURIComponent(work)}/timeline/preview`, {
            method: "POST", headers: { Authorization: "Bearer " + credential(), "Content-Type": "application/json" },
            body: JSON.stringify({ cut }),
        });
        if (!response.ok)
            throw new Error("The retained video is unavailable.");
        const { preview } = await response.json();
        const video = document.createElement("video");
        video.preload = "auto";
        video.playsInline = true;
        video.muted = true;
        await new Promise((resolve, reject) => {
            const timer = window.setTimeout(() => reject(new Error("The scene video could not be loaded.")), 12000);
            video.onloadeddata = () => { window.clearTimeout(timer); resolve(); };
            video.onerror = () => { window.clearTimeout(timer); reject(new Error("The scene video could not be decoded.")); };
            video.src = preview;
        });
        return video;
    }
    function releaseClip() {
        if (current?.video) {
            current.video.pause();
            current.video.removeAttribute("src");
            current.video.load();
            useAudio();
        }
    }
    async function save(scenes, brand = deck.brand, savedDrafts = []) {
        const updated = await request({ revision: deck.revision, scenes, brand });
        for (const id of savedDrafts) {
            if (id in drafts)
                delete drafts[id];
        }
        persistDrafts();
        pruneDrafts(updated);
        showDeck(updated);
        updateDraftNotice();
        report.textContent = "Scenes saved.";
    }
    function run(task) {
        if (working || loading)
            return;
        working = true;
        panel.inert = true;
        void task().catch((error) => { report.textContent = error instanceof Error ? error.message : String(error); })
            .finally(() => { panel.inert = loading; working = false; });
    }
    function controls() {
        button("hideStudioGraphic").disabled = !current?.scene.headline;
        button("hideStudioGraphic").textContent = lowerThird ? "Hide lower third" : "Show lower third";
        button("clearStudioScene").disabled = !current;
        button("toggleStudioClip").hidden = button("restartStudioClip").hidden = !current?.video;
        button("toggleStudioClip").textContent = current?.video?.paused ? "Play clip" : "Pause clip";
        const slide = current?.slide;
        element("studioSlideControls").hidden = !slide;
        if (slide) {
            button("previousStudioSlide").disabled = slide.page === 0;
            button("nextStudioSlide").disabled = slide.page + 1 >= slide.presentation.pages;
            element("studioSlideNumber").textContent = `Slide ${slide.page + 1} of ${slide.presentation.pages}`;
        }
        changed();
    }
    async function followProgram(frame, state) {
        if (!frame.slide || frame !== current || frame.program?.id !== state.id || state.revision <= frame.program.revision)
            return;
        const slide = await loadSlide(frame.slide.presentation, state.page);
        if (frame !== current || frame.program?.id !== state.id || state.revision <= frame.program.revision)
            return;
        frame.slide = slide;
        frame.program = state;
        controls();
    }
    function dismissProgram(program) {
        if (!program)
            return;
        void fetch(programPath, { method: "DELETE", keepalive: true,
            headers: { Authorization: "Bearer " + credential(), "Content-Type": "application/json" },
            body: JSON.stringify({ id: program.id }) }).catch(() => { });
    }
    async function syncSlides() {
        if (following || !deck)
            return;
        following = true;
        try {
            const frame = current;
            if (frame?.program) {
                const state = await speakerRequest(programPath, credential(), "PUT", { id: frame.program.id });
                await followProgram(frame, state);
            }
            if (panel.open && !working && performance.now() - lastSlideLibrarySync > 3500) {
                lastSlideLibrarySync = performance.now();
                const before = deck;
                const { presentations } = await speakerRequest(presentationPath, credential());
                if (!working && before === deck)
                    updatePresentations(presentations);
            }
        }
        catch { /* Retry on the next Studio update. */ }
        finally {
            following = false;
        }
    }
    const slidesTimer = window.setInterval(() => void syncSlides(), 1400);
    form.onsubmit = (event) => {
        event.preventDefault();
        run(async () => {
            const updated = readForm();
            await save(deck.scenes.map(scene => scene.id === selected ? updated : scene), deck.brand, selected ? [selected] : []);
        });
    };
    brandForm.onsubmit = (event) => {
        event.preventDefault();
        run(async () => {
            const brand = { primary: field(brandForm, "primary").value, text: field(brandForm, "text").value,
                logo: field(brandForm, "logo").value || null, font: field(brandForm, "font").value };
            await save(deck.scenes, brand, ["brand"]);
        });
    };
    brandKit.onchange = () => { applyKit.disabled = !brandKit.value; };
    applyKit.onclick = () => run(async () => {
        const chosen = deck?.brand_kits.find(kit => kit.id === brandKit.value);
        if (!chosen || !deck)
            return;
        await loadFont(chosen.font);
        await save(deck.scenes, { primary: chosen.primary, text: chosen.text, logo: chosen.logo, font: chosen.font }, ["brand"]);
    });
    uploadForm.onsubmit = (event) => {
        event.preventDefault();
        run(async () => {
            report.textContent = "Preparing the presentation…";
            const response = await fetch(presentationPath, {
                method: "POST", headers: { Authorization: "Bearer " + credential() }, body: new FormData(uploadForm),
            });
            if (!response.ok) {
                const detail = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent;
                throw new Error(detail || "The presentation could not be imported.");
            }
            const item = await response.json();
            updatePresentations([...deck.presentations, item].sort((left, right) => left.title.localeCompare(right.title)));
            uploadForm.reset();
            report.textContent = `Imported ${item.title}. Choose it under Slide presentation.`;
        });
    };
    button("addStudioScene").onclick = () => run(async () => {
        const template = deck.templates[Number(selectedTemplate.value)];
        if (!template)
            return;
        selected = crypto.randomUUID().replaceAll("-", "");
        const scene = { ...template, id: selected, headline: "", credit: "", image: null, clip: null };
        await save([...deck.scenes, scene]);
    });
    button("duplicateStudioScene").onclick = () => run(async () => {
        const prior = deck.scenes.find(scene => scene.id === selected);
        if (!prior)
            return;
        selected = crypto.randomUUID().replaceAll("-", "");
        await save([...deck.scenes, { ...prior, id: selected, title: prior.title.slice(0, 65) + " copy" }]);
    });
    button("deleteStudioScene").onclick = () => run(async () => {
        const removed = selected;
        const remaining = deck.scenes.filter(scene => scene.id !== selected);
        selected = remaining.at(-1)?.id;
        await save(remaining, deck.brand, removed ? [removed] : []);
    });
    button("takeStudioScene").onclick = () => run(async () => {
        const scene = deck?.scenes.find(scene => scene.id === selected);
        if (!scene || !deck)
            return;
        const brand = deck.brand;
        const presentation = deck.presentations.find((item) => item.id === scene.presentation);
        const font = await loadFont(brand.font);
        const [image, logo, video, slide] = await Promise.all([
            asset(scene.image), asset(brand.logo), loadClip(scene.clip),
            presentation ? loadSlide(presentation, 0) : undefined,
        ]);
        const program = slide ? await speakerRequest(programPath, credential(), "POST", { deck: slide.presentation.id }) : undefined;
        if (!program)
            dismissProgram(current?.program);
        releaseClip();
        current = { scene, brand, image, logo, video, slide, program, font };
        if (video) {
            useAudio(video);
            video.onended = controls;
            await video.play();
        }
        lowerThird = false;
        controls();
        report.textContent = `On stage: ${scene.title}`;
    });
    button("hideStudioGraphic").onclick = () => { lowerThird = !lowerThird; controls(); };
    button("clearStudioScene").onclick = () => {
        dismissProgram(current?.program);
        releaseClip();
        current = undefined;
        lowerThird = false;
        controls();
        report.textContent = "Camera and screen on stage.";
    };
    button("toggleStudioClip").onclick = () => run(async () => {
        const video = current?.video;
        if (!video)
            return;
        if (video.paused)
            await video.play();
        else
            video.pause();
        controls();
    });
    button("restartStudioClip").onclick = () => run(async () => {
        const video = current?.video;
        if (!video)
            return;
        video.currentTime = 0;
        await video.play();
        controls();
    });
    function turnSlide(delta) {
        run(async () => {
            const frame = current;
            if (!frame?.program)
                return;
            const { id, revision } = frame.program;
            const state = await speakerRequest(programPath, credential(), "PUT", { id, revision, direction: delta });
            await followProgram(frame, state);
        });
    }
    button("previousStudioSlide").onclick = () => turnSlide(-1);
    button("nextStudioSlide").onclick = () => turnSlide(1);
    sceneLayout.onchange = updateSceneMedia;
    presentationChoice.onchange = () => {
        if (presentationChoice.value)
            field(form, "clip").value = "";
        void loadSlidePreview();
    };
    sceneClip.onchange = () => {
        if (sceneClip.value)
            presentationChoice.value = "";
        void loadSlidePreview();
    };
    field(form, "image").onchange = () => void asset(field(form, "image").value || null).catch(() => { });
    return {
        async load() {
            if (closed || loading)
                return;
            loading = true;
            panel.inert = true;
            try {
                const authorized = await request();
                if (closed)
                    return;
                draftKey = await studioDraftKey();
                if (closed)
                    return;
                drafts = readDrafts();
                pruneDrafts(authorized);
                selected = authorized.scenes.find(scene => drafts[scene.id])?.id;
                restoringDrafts = true;
                try {
                    showDeck(authorized);
                }
                finally {
                    restoringDrafts = false;
                }
                recoveredDraft = Object.keys(drafts).length > 0;
                updateDraftNotice();
            }
            finally {
                loading = false;
                if (!closed)
                    panel.inert = false;
            }
        },
        ready() { return Boolean(current?.video || current?.slide || current?.scene.layout === "title"); },
        stage() { return { id: current?.scene.id ?? "", brand: current?.brand ?? deck?.brand }; },
        draw(context, camera, screen, engagement, transparentCamera, guests = []) {
            if (deck && panel.open && !form.hidden) {
                const scene = readForm();
                const slide = previewSlide?.presentation.id === scene.presentation ? previewSlide : undefined;
                paint(preview, { scene, brand: deck.brand, image: previews.get(scene.image || "")?.image,
                    logo: previews.get(deck.brand.logo || "")?.image, slide, font: fonts.get(deck.brand.font || "") }, camera, screen, true, transparentCamera, guests);
            }
            if (current)
                paint(context, current, camera, screen, lowerThird && !engagement, transparentCamera, guests);
            return Boolean(current);
        },
        close() {
            closed = true;
            for (const face of fonts.values())
                document.fonts.delete(face);
            fonts.clear();
            window.clearInterval(slidesTimer);
            dismissProgram(current?.program);
            releaseClip();
            for (const item of previews.values())
                URL.revokeObjectURL(item.url);
            previews.clear();
        },
    };
}
