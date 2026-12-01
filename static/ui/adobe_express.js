import { folderChoices } from "./library_upload.js";
import { checked, sessionMarker } from "./team_api.js";
const { source, request, operation } = document.body.dataset;
const opener = window.opener;
const access = document.querySelector("#expressAccess");
const key = document.querySelector("#expressKey");
const exchange = document.querySelector("#expressImport");
const work = document.querySelector("#expressVideo");
const save = document.querySelector("#expressExport");
const folder = document.querySelector("#expressFolder");
const title = document.querySelector("#expressTitle");
const upload = document.querySelector("#expressUpload");
const status = document.querySelector("#expressStatus");
const result = document.querySelector("#expressResult");
const prefix = "/api/integrations/adobe-express";
let credential = "";
let rendition;
let busy = false;
function message(type, fields = {}) {
    if (opener && source)
        opener.postMessage({ type, request, ...fields }, source);
}
async function call(path, body) {
    const response = await fetch(path, {
        method: body ? "POST" : "GET", body, cache: "no-store", redirect: "error",
        headers: { Authorization: "Bearer " + credential, "X-CuePorch-Adobe-Express": source },
    });
    if (response.status === 401 || response.status === 403) {
        throw Object.assign(new Error("The workspace denied this action. Check your sign-in and permissions."), { status: response.status });
    }
    return checked(response);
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
function connect(value) {
    void run(async () => {
        credential = value;
        if (operation === "import") {
            const videos = await (await call(prefix + "/videos")).json();
            work.replaceChildren(...videos.map(entry => new Option(entry.title, entry.id)));
            exchange.hidden = !videos.length;
            status.textContent = videos.length ? "Choose the video to copy into Adobe Express." : "No eligible Library videos.";
            if (!videos.length)
                return;
        }
        else {
            const folders = await (await call("/api/library/folders")).json();
            folderChoices(folder, folders);
            save.hidden = false;
            status.textContent = rendition ? "Choose where to save the video." : "Waiting for the Adobe Express rendition.";
            message("cueporch-express-ready");
        }
        access.hidden = true;
    });
}
if (!opener || !source) {
    access.hidden = true;
    status.textContent = "Open this transfer from the Adobe Express add-on.";
}
else {
    access.onsubmit = event => {
        event.preventDefault();
        const value = key.value.trim();
        key.value = "";
        if (value)
            connect(value);
    };
    document.querySelector("#expressTeam").onclick = () => connect(sessionMarker);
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
    });
    exchange.onsubmit = event => {
        event.preventDefault();
        void run(async () => {
            status.textContent = "Reading the Library video…";
            const blob = await (await call(prefix + "/videos/" + encodeURIComponent(work.value))).blob();
            message("cueporch-express-video", { blob, title: work.selectedOptions[0].text });
            status.textContent = "Video sent to Adobe Express.";
        });
    };
    save.onsubmit = event => {
        event.preventDefault();
        if (!rendition)
            return;
        void run(async () => {
            const body = new FormData();
            body.set("file", rendition, title.value.trim() + ".mp4");
            body.set("upload_id", request);
            body.set("folder", folder.value);
            status.textContent = "Saving the video to the workspace…";
            const receipt = await (await call(prefix + "/exports", body)).json();
            result.href = credential === sessionMarker ? `/team/video/${receipt.id}/details` : `/operator/videos/${receipt.id}`;
            result.hidden = false;
            status.textContent = "Video saved to the private Library.";
            upload.disabled = true;
            rendition = undefined;
            message("cueporch-express-saved");
        });
    };
}
