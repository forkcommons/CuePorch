import { checked, sessionMarker, teamRequest } from "./team_api.js";
import { refreshTeamNavigation } from "./operator_navigation.js";
const labels = {
    video_appearance_preset: "Appearance",
    viewer_form_preset: "Registration",
    review_defaults: "Review defaults",
    library_upload_defaults: "My upload defaults",
};
const access = document.querySelector("#presetTransferAccess");
const panel = document.querySelector("#presetTransfer");
const status = document.querySelector("#presetTransferStatus");
const download = document.querySelector("#exportWorkspacePreset");
const choices = document.querySelector("#workspacePresetChoice");
const upload = document.querySelector("#importWorkspacePreset");
const detail = document.querySelector("#presetFileSelection");
const file = upload.elements.namedItem("file");
const password = upload.elements.namedItem("password");
const replace = upload.elements.namedItem("replace");
const importButton = upload.querySelector("button");
const downloadButton = download.querySelector("button");
let credential = sessionStorage.getItem("cueporchOperator") || sessionMarker;
let entries = [], importKinds = [];
let selected;
function label(entry) {
    const name = entry.kind === "video_appearance_preset"
        ? entry.surface === "watch" ? "Watch appearance and page theme" : "Embed appearance"
        : labels[entry.kind];
    return entry.name ? name + " · " + entry.name : name;
}
function fail(error) {
    status.textContent = error instanceof Error ? error.message : String(error);
}
function reveal(control, visible) {
    control.closest("label").hidden = !visible;
    control.disabled = !visible;
}
async function load() {
    const response = await checked(await teamRequest("presets", "GET", {}, credential));
    ({ entries, import_kinds: importKinds } = await response.json());
    choices.replaceChildren(new Option(entries.length ? "Choose a preset" : "No saved presets", ""), ...entries.map((entry, index) => new Option(label(entry), String(index))));
    downloadButton.disabled = true;
    panel.hidden = false;
    access.hidden = true;
}
access.onsubmit = async (event) => {
    event.preventDefault();
    credential = access.querySelector("input").value;
    try {
        await load();
        sessionStorage.setItem("cueporchOperator", credential);
        status.textContent = "";
        void refreshTeamNavigation();
    }
    catch (error) {
        fail(error);
    }
};
choices.onchange = () => { downloadButton.disabled = !choices.value; };
download.onsubmit = async (event) => {
    event.preventDefault();
    const entry = entries[Number(choices.value)];
    if (!choices.value || !entry)
        return;
    const query = new URLSearchParams({ kind: entry.kind, name: entry.name || "", surface: entry.surface || "" });
    downloadButton.disabled = true;
    try {
        const response = await checked(await teamRequest("presets/export?" + query, "GET", {}, credential));
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement("a");
        link.href = url;
        link.download = "cueporch-" + (entry.surface || entry.kind.replaceAll("_", "-")) + ".json";
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        status.textContent = "Preset downloaded.";
    }
    catch (error) {
        fail(error);
    }
    finally {
        downloadButton.disabled = !choices.value;
    }
};
function resetImport() {
    selected = undefined;
    importButton.disabled = true;
    detail.textContent = "";
    password.value = "";
    replace.checked = false;
    reveal(password, false);
    reveal(replace, false);
}
file.onchange = async () => {
    resetImport();
    status.textContent = "";
    const chosen = file.files?.[0];
    if (!chosen)
        return;
    try {
        if (chosen.size > 12 * 1024 ** 2 + 16384)
            throw new Error("The preset file is too large.");
        const bundle = JSON.parse(await chosen.text());
        if (file.files?.[0] !== chosen)
            return;
        if (bundle?.version !== 1 || !Object.hasOwn(labels, bundle.kind) || !bundle.record?.settings || !bundle.assets) {
            throw new Error("Choose a CuePorch preset file.");
        }
        if (!importKinds.includes(bundle.kind))
            throw new Error("Only the workspace Owner can import this preset.");
        selected = bundle;
        detail.textContent = label({ kind: bundle.kind, name: bundle.record.name, surface: bundle.record.surface });
        password.required = bundle.record.requires_new_password === true;
        reveal(password, password.required);
        importButton.disabled = false;
    }
    catch (error) {
        if (file.files?.[0] === chosen)
            fail(error instanceof SyntaxError ? new Error("Choose a readable CuePorch preset file.") : error);
    }
};
upload.onsubmit = async (event) => {
    event.preventDefault();
    if (!selected)
        return;
    const bundle = selected;
    const labelText = detail.textContent;
    importButton.disabled = file.disabled = true;
    try {
        const response = await teamRequest("presets/import", "POST", { ...bundle, replace: replace.checked,
            password: password.disabled ? undefined : password.value }, credential);
        if (response.status === 409 && !replace.checked)
            reveal(replace, true);
        await checked(response);
        upload.reset();
        resetImport();
        await load();
        status.textContent = labelText + " imported.";
    }
    catch (error) {
        fail(error);
    }
    finally {
        file.disabled = false;
        importButton.disabled = !selected;
    }
};
void load().catch(() => { access.hidden = false; });
