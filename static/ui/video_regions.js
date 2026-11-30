import { checked, sessionMarker } from "./team_api.js";
const root = document.querySelector("main");
const access = document.querySelector("#regionsAccess");
const key = access.querySelector("input");
const team = root.dataset.teamAccess === "yes";
const work = root.dataset.work;
const status = document.querySelector("#regionsStatus");
const panel = document.querySelector("#regionsPanel");
const activeSummary = document.querySelector("#activeSummary");
const pendingSummary = document.querySelector("#pendingSummary");
const form = document.querySelector("#regionsForm");
const areas = document.querySelector("#regionsAreas");
const importInput = document.querySelector("#regionsImport");
const previewStatus = document.querySelector("#previewStatus");
const previewResult = document.querySelector("#previewResult");
const previewDetails = document.querySelector("#previewDetails");
const exportButton = document.querySelector("#exportRegions");
function regionPath(suffix = "") {
    return `/api/library/work/${work}/regions${suffix}`;
}
async function call(path, method = "GET", body) {
    return checked(await fetch(path, {
        method,
        headers: {
            Authorization: `Bearer ${key.value}`,
            ...(body ? { "Content-Type": "application/json" } : {}),
            ...(team ? { "X-CuePorch-Team": "1" } : {}),
        },
        body: body ? JSON.stringify(body) : undefined,
    }));
}
function describe(config) {
    if (config.mode === "anywhere")
        return "Anywhere";
    const label = config.mode === "allow" ? "Allow only" : "Deny";
    const list = config.areas.length ? config.areas.join(", ") : "(no locations listed)";
    return `${label}: ${list}`;
}
function renderState(state) {
    activeSummary.textContent = describe(state.current);
    if (state.pending) {
        pendingSummary.textContent = `Pending ${describe(state.pending)}` +
            (state.waiting ? ` — ${state.waiting}` : "");
    }
    else {
        pendingSummary.textContent = "No pending change.";
    }
}
function selectedMode() {
    const radio = form.querySelector('input[name="mode"]:checked');
    return radio?.value;
}
function setMode(mode) {
    form.querySelectorAll('input[name="mode"]').forEach((radio) => {
        radio.checked = radio.value === mode;
    });
}
function syncAreasState() {
    areas.disabled = selectedMode() === "anywhere";
}
function applyConfig(config) {
    setMode(config.mode);
    areas.value = config.areas.join("\n");
    syncAreasState();
}
async function refresh() {
    try {
        const state = await (await call(regionPath())).json();
        panel.hidden = false;
        access.hidden = true;
        renderState(state);
        applyConfig(state.current);
        status.textContent = "";
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : "Unable to load regional availability.";
    }
}
async function previewFiles() {
    const files = Array.from(importInput.files ?? []);
    if (files.length === 0)
        return;
    if (files.length > 2) {
        previewStatus.textContent = "Choose one or two CSV files.";
        return;
    }
    previewStatus.textContent = "Reading preview…";
    previewResult.hidden = true;
    try {
        const contents = await Promise.all(files.map((file) => file.text()));
        const config = await (await call(regionPath("/import"), "POST", { files: contents })).json();
        applyConfig(config);
        previewResult.hidden = false;
        previewDetails.textContent = describe(config);
        previewStatus.textContent = "Preview loaded. Review the form and click Save to apply.";
    }
    catch (error) {
        previewStatus.textContent = error instanceof Error ? error.message : "Failed to preview CSVs.";
    }
}
async function save() {
    const mode = selectedMode();
    if (!mode) {
        status.textContent = "Choose a mode.";
        return;
    }
    const list = areas.value.split("\n").map((line) => line.trim()).filter((line) => line.length > 0);
    if (mode !== "anywhere" && list.length === 0) {
        status.textContent = "Enter at least one location.";
        return;
    }
    status.textContent = "Saving…";
    try {
        const state = await (await call(regionPath(), "PUT", { mode, areas: list })).json();
        renderState(state);
        status.textContent = state.pending ? "Pending change queued." : "Saved.";
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : "Unable to save.";
    }
}
async function exportCsv() {
    status.textContent = "Preparing CSV download…";
    try {
        const response = await call(regionPath("/export"));
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.download = `regions-${work}.csv`;
        document.body.append(anchor);
        anchor.click();
        anchor.remove();
        URL.revokeObjectURL(url);
        status.textContent = "Downloaded active CSV.";
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : "Unable to download CSV.";
    }
}
access.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!key.value)
        return;
    if (!team)
        sessionStorage.setItem("cueporchOperator", key.value);
    void refresh();
});
form.addEventListener("submit", (event) => {
    event.preventDefault();
    void save();
});
form.addEventListener("change", (event) => {
    if (event.target.matches('input[name="mode"]')) {
        syncAreasState();
    }
});
importInput.addEventListener("change", () => {
    void previewFiles();
});
exportButton.addEventListener("click", () => {
    void exportCsv();
});
key.value = team ? sessionMarker : sessionStorage.getItem("cueporchOperator") || "";
if (team)
    access.hidden = true;
if (key.value)
    void refresh();
