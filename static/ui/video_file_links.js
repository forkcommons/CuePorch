import { checked, sessionMarker } from "./team_api.js";
const root = document.querySelector("main");
const access = document.querySelector("#fileLinkAccess");
const key = access.querySelector("input");
const team = root.dataset.teamAccess === "yes";
const status = document.querySelector("#fileLinkStatus");
const panel = document.querySelector("#fileLinkPanel");
const prepare = document.querySelector("#prepareFileLinks");
const revoke = document.querySelector("#revokeFileLinks");
const list = document.querySelector("#fileLinkList");
const audioPanel = document.querySelector("#fileLinkAudio");
const audioList = document.querySelector("#fileLinkAudioList");
let latest;
let timer;
let working = false;
async function call(method = "GET", body) {
    return checked(await fetch(`/api/library/work/${root.dataset.work}/file-links`, {
        method, headers: { Authorization: `Bearer ${key.value}`, "Content-Type": "application/json",
            ...(team ? { "X-CuePorch-Team": "1" } : {}) },
        body: body ? JSON.stringify(body) : undefined,
    }));
}
function showLink(target, label, path) {
    const row = document.createElement("li");
    const link = document.createElement("a");
    const copy = document.createElement("button");
    link.href = new URL(path, location.origin).href;
    link.textContent = label;
    copy.type = "button";
    copy.textContent = "Copy link";
    copy.setAttribute("aria-label", `Copy ${label} link`);
    copy.onclick = async () => {
        try {
            await navigator.clipboard.writeText(link.href);
            status.textContent = "Link copied.";
        }
        catch {
            status.textContent = "Use the link's context menu to copy its address.";
        }
    };
    row.append(link, " ", copy);
    target.append(row);
}
async function refresh() {
    latest = await (await call()).json();
    const pending = latest.state === "queued" || latest.state === "rendering";
    panel.hidden = false;
    access.hidden = true;
    prepare.hidden = latest.state !== "available" && latest.state !== "failed";
    prepare.textContent = latest.state === "failed" ? "Retry file links" : "Prepare file links";
    revoke.hidden = !latest.id;
    list.replaceChildren();
    audioList.replaceChildren();
    status.textContent = latest.issue || (pending ? "Preparing video renditions…" :
        latest.state === "ready" ? "Video file links ready." : "");
    if (latest.hls)
        showLink(list, "HLS", latest.hls);
    if (latest.dash)
        showLink(list, "DASH", latest.dash);
    for (const file of latest.files || []) {
        const size = `${file.width} × ${file.height}`;
        showLink(list, `Play MP4 ${size}`, file.play);
        if (file.download)
            showLink(list, `Download MP4 ${size}`, file.download);
    }
    audioPanel.hidden = !(latest.audio || []).length;
    for (const track of latest.audio || []) {
        showLink(audioList, `Play ${track.label} MP4`, track.play);
        if (track.download)
            showLink(audioList, `Download ${track.label} MP4`, track.download);
    }
    window.clearTimeout(timer);
    if (pending)
        timer = window.setTimeout(() => void task(refresh), 750);
}
async function task(action) {
    if (working)
        return;
    working = true;
    try {
        await action();
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        working = false;
    }
}
access.onsubmit = event => {
    event.preventDefault();
    void task(async () => {
        await refresh();
        if (!team)
            sessionStorage.setItem("cueporchOperator", key.value);
    });
};
prepare.onclick = () => void task(async () => {
    await call("POST", { version: latest.version });
    await refresh();
});
revoke.onclick = () => void task(async () => {
    await call("DELETE", { id: latest.id });
    await refresh();
    status.textContent = "Video file links revoked.";
});
key.value = team ? sessionMarker : sessionStorage.getItem("cueporchOperator") || "";
if (team)
    access.hidden = true;
if (key.value)
    void task(refresh);
