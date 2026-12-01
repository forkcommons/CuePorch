import { checked, sessionMarker } from "./team_api.js";
import { setupSeriesPresentation } from "./event_series_presentation.js";
import { setupSeriesLocalization } from "./event_series_localization.js";
import { setupSeriesTranslationJobs } from "./event_series_translation_jobs.js";
const byId = (id) => document.getElementById(id);
const identify = byId("seriesIdentify");
const workspace = byId("seriesWorkspace");
const status = byId("seriesStatus");
const list = byId("seriesList");
const eventChoices = byId("seriesEventChoices");
const form = byId("seriesEdit");
const editorHeading = byId("seriesEditHeading");
const previewLink = byId("seriesPreviewLink");
const watchLink = byId("seriesWatchLink");
const seriesSearch = document.querySelector("#seriesSearch");
const seriesSort = document.querySelector("#seriesSort");
const seriesView = document.querySelector("#seriesView");
const seriesEmpty = document.querySelector("#seriesEmpty");
const seriesCollectionFilter = byId("seriesCollectionFilter");
const seriesCollectionDestination = byId("seriesCollectionDestination");
const seriesMoveCollection = byId("seriesMoveCollection");
let collections = [];
const seriesCopyLink = document.querySelector("#seriesCopyLink");
let credential = sessionStorage.getItem("cueporchOperator") || sessionMarker;
const localization = setupSeriesLocalization(byId("seriesLocalization"));
const translationJobs = setupSeriesTranslationJobs(byId("seriesLocalization"), api, (language, translation) => localization.applyDraft(language, translation), () => withBusy(load));
const presentation = setupSeriesPresentation(document.querySelector("#seriesPresentation"), async (file) => {
    const data = new FormData();
    data.set("logo", file);
    const response = await checked(await fetch("/api/review-logos", {
        method: "POST",
        headers: { Authorization: "Bearer " + credential },
        body: data,
    }));
    return (await response.json()).logo;
});
async function api(path, method = "GET", body) {
    const headers = {};
    if (credential)
        headers.Authorization = `Bearer ${credential}`;
    if (body !== undefined)
        headers["Content-Type"] = "application/json";
    const response = await fetch(`/api/event-series${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
    });
    const checkedResponse = await checked(response);
    if (checkedResponse.status === 204)
        return null;
    return (await checkedResponse.json());
}
let requestedSeries = new URLSearchParams(location.search).get("series");
let current = null;
let choices = [];
let entries = [];
let recordings = [];
const hiddenKey = (event, opens) => event + "\u0000" + opens;
function renderRecordingChoices() {
    if (!current)
        return;
    const container = byId("seriesHiddenRecordings");
    const prev = new Map();
    container
        .querySelectorAll('input[type="checkbox"]')
        .forEach(el => prev.set(hiddenKey(el.dataset.event, Number(el.dataset.opens)), el.checked));
    const selected = new Set(Array.from(eventChoices.querySelectorAll('input[name="events"]:checked')).map(el => el.value));
    const saved = new Set(current.settings.hidden_recordings.map(hr => hiddenKey(hr.event, hr.opens)));
    container.replaceChildren();
    for (const rec of recordings) {
        if (!selected.has(rec.event))
            continue;
        const key = hiddenKey(rec.event, rec.opens);
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.name = "hidden_recordings";
        input.dataset.event = rec.event;
        input.dataset.opens = String(rec.opens);
        input.checked = prev.get(key) ?? saved.has(key);
        const text = document.createElement("span");
        text.textContent = `Hide recording: ${rec.title} · ${rec.label}`;
        label.append(input, text);
        container.append(label);
    }
}
function collectHiddenRecordings(target) {
    const selected = new Set(Array.from(eventChoices.querySelectorAll('input[name="events"]:checked')).map(el => el.value));
    const result = new Map();
    for (const hr of target.settings.hidden_recordings) {
        if (selected.has(hr.event))
            result.set(hiddenKey(hr.event, hr.opens), hr);
    }
    const container = byId("seriesHiddenRecordings");
    for (const el of container.querySelectorAll('input[type="checkbox"]')) {
        const event = el.dataset.event;
        const opens = Number(el.dataset.opens);
        const key = hiddenKey(event, opens);
        if (el.checked)
            result.set(key, { event, opens });
        else
            result.delete(key);
    }
    return Array.from(result.values());
}
function field(name) {
    return form.elements.namedItem(name);
}
function renderEditor(entry) {
    current = entry;
    form.hidden = !entry;
    if (!entry) {
        translationJobs.populate(null);
        return;
    }
    presentation.populate(entry.settings.presentation);
    localization.populate(entry.settings.localization, entry.settings.presentation);
    translationJobs.populate(entry);
    editorHeading.textContent = entry.settings.title;
    seriesCollectionDestination.value = entry.collection ?? "";
    field("title").value = entry.settings.title;
    field("description").value =
        entry.settings.description;
    field("slug").value = entry.slug;
    field("custom_host").value = entry.settings.custom_host;
    const visibilitySelect = field("visibility");
    visibilitySelect.value = entry.settings.visibility;
    field("upcoming_mode").value = entry.settings.upcoming_mode;
    const passwordRow = byId("seriesPasswordRow");
    const passwordInput = field("view_password");
    passwordInput.value = "";
    passwordInput.required =
        entry.settings.visibility === "password" && !entry.has_password;
    passwordRow.hidden = entry.settings.visibility !== "password";
    const selected = new Set(entry.settings.events);
    const ordered = [
        ...entry.settings.events.flatMap((id) => choices.filter((choice) => choice.id === id)),
        ...choices.filter((c) => !selected.has(c.id)),
    ];
    eventChoices.querySelectorAll("label").forEach((label) => label.remove());
    for (const choice of ordered) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.name = "events";
        input.value = choice.id;
        input.checked = selected.has(choice.id);
        input.addEventListener("change", renderRecordingChoices);
        const text = document.createElement("span");
        text.textContent = choice.title;
        label.append(input, text);
        eventChoices.append(label);
    }
    byId("seriesHiddenRecordings").replaceChildren();
    renderRecordingChoices();
    previewLink.hidden = true;
    previewLink.removeAttribute("href");
    watchLink.hidden = !entry.watch;
    if (entry.watch)
        watchLink.href = entry.watch;
    else
        watchLink.removeAttribute("href");
    seriesCopyLink.hidden = !entry.watch;
    seriesCopyLink.onclick = async () => {
        if (!entry.watch)
            return;
        try {
            await navigator.clipboard.writeText(new URL(entry.watch, location.href).href);
            setStatus("Link copied.");
        }
        catch {
            setStatus("Could not copy the link.", true);
        }
    };
}
function collectionPath(id, seen = new Set()) {
    if (!id)
        return "Workspace root";
    if (seen.has(id))
        return "…";
    seen.add(id);
    const node = collections.find((c) => c.id === id);
    if (!node)
        return "…";
    const parent = collectionPath(node.parent, seen);
    return parent === "Workspace root" ? node.name : `${parent} / ${node.name}`;
}
function renderCollectionChoices() {
    const filterValue = seriesCollectionFilter.value;
    const destValue = seriesCollectionDestination.value;
    const sorted = collections
        .slice()
        .sort((a, b) => collectionPath(a.id).localeCompare(collectionPath(b.id)));
    const filterOptions = [
        new Option("All collections", ""),
        new Option("Workspace root", "root"),
        ...sorted.map((c) => new Option(collectionPath(c.id), c.id)),
    ];
    seriesCollectionFilter.replaceChildren(...filterOptions);
    seriesCollectionFilter.value = filterOptions.some((o) => o.value === filterValue)
        ? filterValue
        : "";
    const destOptions = [
        new Option("Workspace root", ""),
        ...sorted.map((c) => new Option(collectionPath(c.id), c.id)),
    ];
    seriesCollectionDestination.replaceChildren(...destOptions);
    seriesCollectionDestination.value = destOptions.some((o) => o.value === destValue)
        ? destValue
        : "";
}
seriesCollectionFilter.addEventListener("change", renderList);
function getVisibleEntries() {
    const filterValue = seriesCollectionFilter.value;
    const searchTerm = seriesSearch.value.trim().toLowerCase();
    const sortMode = seriesSort.value;
    let result = entries.filter(entry => {
        if (filterValue === "root") {
            if (entry.collection !== null)
                return false;
        }
        else if (filterValue && entry.collection !== filterValue) {
            return false;
        }
        if (!searchTerm)
            return true;
        const title = entry.settings.title.toLowerCase();
        const slug = entry.slug.toLowerCase();
        return title.includes(searchTerm) || slug.includes(searchTerm);
    });
    if (sortMode === "oldest") {
        result = result.slice().reverse();
    }
    else if (sortMode === "title") {
        result = result.slice().sort((a, b) => {
            const at = (a.settings.title || a.slug).toLowerCase();
            const bt = (b.settings.title || b.slug).toLowerCase();
            return at.localeCompare(bt);
        });
    }
    return result;
}
function renderList() {
    const visible = getVisibleEntries();
    list.dataset.view = seriesView.value;
    seriesEmpty.textContent = visible.length ? "" : "No event series match your search.";
    seriesEmpty.hidden = visible.length > 0;
    list.replaceChildren(...visible.map((entry) => {
        const li = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = entry.settings.title || entry.slug;
        if (current?.id === entry.id)
            button.setAttribute("aria-current", "true");
        button.onclick = () => {
            renderEditor(entry);
            list.querySelectorAll("button").forEach((b) => {
                if (b !== button)
                    b.removeAttribute("aria-current");
            });
            button.setAttribute("aria-current", "true");
        };
        li.append(button);
        return li;
    }));
}
let busy = false;
const setStatus = (msg, err = false) => {
    status.textContent = msg;
    status.classList.toggle("error", err);
};
const seriesNew = document.querySelector("#seriesNew");
const seriesDelete = document.querySelector("#seriesDelete");
const seriesPreview = document.querySelector("#seriesPreview");
{
    const visibilitySelect = field("visibility");
    const passwordRow = byId("seriesPasswordRow");
    const passwordInput = field("view_password");
    visibilitySelect.addEventListener("change", () => {
        passwordInput.value = "";
        passwordRow.hidden = visibilitySelect.value !== "password";
        passwordInput.required =
            visibilitySelect.value === "password" && !current?.has_password;
    });
}
const setBusy = (v) => {
    busy = v;
    form.inert = v;
    seriesNew.disabled = v;
    list.inert = identify.inert = v;
};
async function withBusy(fn) {
    if (busy)
        return;
    setBusy(true);
    try {
        await fn();
    }
    catch (e) {
        setStatus(e.message || "Request failed.", true);
    }
    finally {
        setBusy(false);
    }
}
async function load() {
    const { series, events, recordings: rec, collections: folders } = await api("");
    collections = folders;
    renderCollectionChoices();
    workspace.hidden = false;
    identify.hidden = true;
    entries = series;
    choices = events;
    recordings = rec;
    const selection = requestedSeries ?? current?.id;
    requestedSeries = null;
    current = entries.find(s => s.id === selection) ?? null;
    renderList();
    renderEditor(current);
}
void load().catch(() => { });
identify.addEventListener("submit", e => {
    e.preventDefault();
    const input = identify.querySelector('[name="credential"]');
    credential = (input?.value ?? "").trim();
    if (!credential)
        return;
    sessionStorage.setItem("cueporchOperator", credential);
    void withBusy(load);
});
form.addEventListener("submit", e => {
    e.preventDefault();
    if (!current) {
        setStatus("Select a draft first.", true);
        return;
    }
    const target = current;
    void withBusy(async () => {
        const payload = {
            slug: field("slug").value,
            view_password: field("view_password").value || undefined,
            settings: {
                title: field("title").value.trim(),
                description: field("description").value.trim(),
                visibility: field("visibility").value,
                custom_host: field("custom_host").value,
                upcoming_mode: field("upcoming_mode").value,
                events: Array.from(eventChoices.querySelectorAll('input[name="events"]:checked')).map(el => el.value),
                hidden_recordings: collectHiddenRecordings(target),
                localization: localization.payload(),
                presentation: await presentation.payload(),
            },
        };
        current = await api(`/${target.id}`, "PUT", {
            revision: target.revision,
            ...payload,
        });
        setStatus(current.publication === "eligible"
            ? "Event series published."
            : current.publication === "waiting"
                ? "Waiting for publication approval."
                : "Private draft saved.");
        await load();
    });
});
seriesNew.addEventListener("click", () => {
    void withBusy(async () => {
        const filterValue = seriesCollectionFilter.value;
        const folder = filterValue && filterValue !== "root" ? filterValue : null;
        current = await api("", "POST", { folder });
        setStatus("Private draft saved.");
        await load();
    });
});
seriesMoveCollection.addEventListener("click", () => {
    if (!current)
        return;
    const target = current;
    void withBusy(async () => {
        await api(`/${target.id}/collection`, "PUT", {
            folder: seriesCollectionDestination.value || null,
        });
        await load();
        setStatus("Series moved.");
    });
});
seriesDelete.addEventListener("click", e => {
    e.preventDefault();
    if (busy || !current)
        return;
    const target = current;
    void withBusy(async () => {
        await api(`/${target.id}`, "DELETE", { revision: target.revision });
        current = null;
        renderEditor(null);
        await load();
    });
});
seriesPreview.addEventListener("click", e => {
    e.preventDefault();
    if (busy || !current)
        return;
    const target = current;
    void withBusy(async () => {
        const { preview } = await api(`/${target.id}/preview`, "POST");
        previewLink.href = preview;
        previewLink.hidden = false;
    });
});
seriesSearch.addEventListener("input", () => renderList());
seriesSort.addEventListener("change", () => renderList());
seriesView.addEventListener("change", () => {
    list.dataset.view = seriesView.value;
    renderList();
});
