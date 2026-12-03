import { folderChoices } from "./library_upload.js";
import { checked, sessionMarker } from "./team_api.js";
const { source, request, operation } = document.body.dataset;
const opener = window.opener;
const access = document.querySelector("#expressAccess");
const key = document.querySelector("#expressKey");
const team = document.querySelector("#expressTeam");
const operatorSignIn = access.querySelector('button[type="submit"]');
const exchange = document.querySelector("#expressImport");
const work = document.querySelector("#expressVideo");
const save = document.querySelector("#expressExport");
const folder = document.querySelector("#expressFolder");
const title = document.querySelector("#expressTitle");
const upload = document.querySelector("#expressUpload");
const send = document.querySelector("#expressSend");
const status = document.querySelector("#expressStatus");
const result = document.querySelector("#expressResult");
const prefix = "/api/integrations/adobe-express";
let credential = "";
let rendition;
let busy = false;
let confirm = false;
function message(type, fields = {}) {
    if (opener && source)
        opener.postMessage({ type, request, ...fields }, source);
}
async function call(path, body, confirmed = false) {
    const headers = { Authorization: "Bearer " + credential, "X-CuePorch-Adobe-Express": source };
    if (confirmed)
        headers["X-CuePorch-Adobe-Confirm"] = "1";
    const response = await fetch(path, {
        method: body ? "POST" : "GET", body, cache: "no-store", redirect: "error", headers,
    });
    if (response.status === 401 || response.status === 403) {
        throw Object.assign(new Error("The workspace denied this action. Check your sign-in and permissions."), { status: response.status });
    }
    if (response.status === 409 && !confirmed) {
        const policy = await checked(await fetch(prefix + "/settings", { headers, cache: "no-store", redirect: "error" }));
        if ((await policy.json()).confirm) {
            setConfirmation(true);
            throw new Error("The workspace now requires confirmation. Use the transfer button to continue.");
        }
    }
    return checked(response);
}
function setConfirmation(required) {
    confirm = required;
    send.hidden = upload.hidden = !confirm;
}
async function run(work) {
    if (busy)
        return;
    busy = true;
    status.textContent = "";
    try {
        await work();
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : "The transfer failed.";
        if (error instanceof Error && "status" in error && (error.status === 401 || error.status === 403)) {
            credential = "";
            exchange.hidden = save.hidden = true;
            access.hidden = false;
        }
    }
    finally {
        busy = false;
    }
}
async function connect(value) {
    if (busy)
        return;
    team.disabled = operatorSignIn.disabled = true;
    try {
        await run(async () => {
            credential = value;
            const policy = await (await call(prefix + "/settings")).json();
            setConfirmation(policy.confirm);
            if (operation === "import") {
                const videos = await (await call(prefix + "/videos")).json();
                work.replaceChildren(new Option("Choose a video", ""), ...videos.map(entry => new Option(entry.title, entry.id)));
                exchange.hidden = !videos.length;
                status.textContent = videos.length ? "Choose the video to copy into Adobe Express." : "No eligible Library videos.";
            }
            else {
                const folders = await (await call("/api/library/folders")).json();
                folderChoices(folder, folders);
                folder.prepend(new Option("Choose a folder", "-", true, true));
                save.hidden = false;
                status.textContent = rendition ? "Choose where to save the video." : "Waiting for the Adobe Express rendition.";
                message("cueporch-express-ready");
            }
            access.hidden = true;
        });
    }
    finally {
        team.disabled = operatorSignIn.disabled = false;
    }
}
function importSelection(confirmed) {
    const selected = work.selectedOptions[0];
    if (!selected?.value)
        return;
    void run(async () => {
        status.textContent = "Reading the Library video…";
        const blob = await (await call(prefix + "/videos/" + encodeURIComponent(selected.value), undefined, confirmed)).blob();
        message("cueporch-express-video", { blob, title: selected.text });
        status.textContent = "Video sent to Adobe Express.";
    });
}
function exportSelection(confirmed) {
    if (!rendition || folder.value === "-" || !title.reportValidity())
        return;
    void run(async () => {
        const body = new FormData();
        body.set("file", rendition, title.value.trim() + ".mp4");
        body.set("upload_id", request);
        body.set("folder", folder.value);
        status.textContent = "Saving the video to the workspace…";
        const receipt = await (await call(prefix + "/exports", body, confirmed)).json();
        result.href = credential === sessionMarker ? `/team/video/${receipt.id}/details` : `/operator/videos/${receipt.id}`;
        result.hidden = false;
        status.textContent = "Video saved to the private Library.";
        upload.disabled = true;
        rendition = undefined;
        message("cueporch-express-saved");
    });
}
if (!opener || !source) {
    access.hidden = true;
    status.textContent = "Open this transfer from the Adobe Express add-on.";
}
else {
    access.onsubmit = event => {
        event.preventDefault();
        if (operatorSignIn.disabled)
            return;
        const value = key.value.trim();
        key.value = "";
        if (value)
            void connect(value);
    };
    team.onclick = () => void connect(sessionMarker);
    window.addEventListener("message", event => {
        if (event.source !== opener || event.origin !== source || event.data?.request !== request ||
            operation !== "export" || event.data.type !== "cueporch-express-export" || rendition ||
            !(event.data.blob instanceof Blob) || event.data.blob.type !== "video/mp4" || !event.data.blob.size)
            return;
        rendition = event.data.blob;
        const receivedTitle = typeof event.data.title === "string" ? event.data.title.trim().slice(0, 128) : "";
        title.value = receivedTitle || "Adobe Express video";
        upload.disabled = false;
        status.textContent = "Choose where to save the video.";
        if (!confirm && folder.options.length)
            exportSelection(false);
    });
    work.onchange = () => { if (!confirm)
        importSelection(false); };
    folder.onchange = () => { if (!confirm)
        exportSelection(false); };
    exchange.onsubmit = event => {
        event.preventDefault();
        if (event.isTrusted && confirm)
            importSelection(true);
    };
    save.onsubmit = event => {
        event.preventDefault();
        if (event.isTrusted && confirm)
            exportSelection(true);
    };
    void connect(sessionMarker);
}
