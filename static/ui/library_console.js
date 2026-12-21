import { editFolderSlack as showFolderSlack } from "./folder_slack.js";
import { editFolderReviews } from "./folder_reviews.js";
import { renderCommentText } from "./review_comment_text.js";
import { folderChoices, libraryUploader, readUploadPrivacy, shouldUseChunkedUpload, uploadChunked, uploadMetadataFields } from "./library_upload.js";
import { saveEmbedMap } from "./embed_map.js";
import { openPrivacy, privateSettings, sharingFields } from "./library_privacy.js";
import { activeOperatorCredential, hasManagerSession, operatorAuthHeaders, persistOperatorCredential } from "./team_api.js";
const key = document.querySelector("#key");
const deleteFolder = document.querySelector("#deleteFolder");
const deleteWorks = document.querySelector("#deleteWorks");
const privacySelected = document.querySelector("#privacySelected");
const showcaseSelected = document.querySelector("#showcaseSelected");
const ratingSelected = document.querySelector("#ratingSelected");
const translateSelected = document.querySelector("#translateSelected");
const translationBatches = document.querySelector("#translationBatches");
const uploadDefaults = document.querySelector("#uploadDefaults");
const workBrowse = document.querySelector("#workBrowse");
const trashBrowse = document.querySelector("#trashBrowse");
const trashType = document.querySelector("#trashType");
const trashActor = document.querySelector("#trashActor");
const trashItems = document.querySelector("#trashItems");
const trashEmpty = document.querySelector("#trashEmpty");
const trashTable = document.querySelector("#trashTable");
const result = document.querySelector("#result");
const creator = document.querySelector("#creator");
const creators = document.querySelector("#creators");
const starFolder = document.querySelector("#starFolder");
const library = document.querySelector("#library");
const tree = document.querySelector("#folderTree");
const heading = document.querySelector("#folderTitle");
const workPagination = document.querySelector("#workPagination");
const workRange = document.querySelector("#workRange");
const workFirst = document.querySelector("#workFirst");
const workPrev = document.querySelector("#workPrev");
const workNext = document.querySelector("#workNext");
const workLast = document.querySelector("#workLast");
let workPage = 1;
let workPageSize = 100;
let workTotal = 0;
let workPageRevision = 0;
let libraryRevision = 0;
let workSearchTimer;
const folderBrowse = document.querySelector("#folderBrowse");
const folderResults = document.querySelector("#folderResults");
const items = document.querySelector("#items");
const empty = document.querySelector("#empty");
const table = document.querySelector("#workTable");
const search = document.querySelector("#search");
const privacy = document.querySelector("#privacy");
const assetType = document.querySelector("#assetType");
const sort = document.querySelector("#sort");
const view = document.querySelector("#view");
const viewGridBtn = document.querySelector("#viewGridBtn");
const viewListBtn = document.querySelector("#viewListBtn");
const libraryBulkBar = document.querySelector("#libraryBulkBar");
const librarySelectedCount = document.querySelector("#librarySelectedCount");
const libraryInspector = document.querySelector("#libraryInspector");
const libraryInspectorBackdrop = document.querySelector("#libraryInspectorBackdrop");
const inspectorTitle = document.querySelector("#inspectorTitle");
const inspectorClose = document.querySelector("#inspectorClose");
const inspectorPosterSlot = document.querySelector("#inspectorPosterSlot");
const inspectorPosterFallback = document.querySelector("#inspectorPosterFallback");
const inspectorDuration = document.querySelector("#inspectorDuration");
const inspectorPrivacy = document.querySelector("#inspectorPrivacy");
const inspectorDelivery = document.querySelector("#inspectorDelivery");
const inspectorMeta = document.querySelector("#inspectorMeta");
const inspectorWatchUrl = document.querySelector("#inspectorWatchUrl");
const inspectorCopyWatch = document.querySelector("#inspectorCopyWatch");
const inspectorEmbedCode = document.querySelector("#inspectorEmbedCode");
const inspectorCopyEmbed = document.querySelector("#inspectorCopyEmbed");
const inspectorStatus = document.querySelector("#inspectorStatus");
const inspectorEditLink = document.querySelector("#inspectorEditLink");
const inspectorWatchLink = document.querySelector("#inspectorWatchLink");
const editFolder = document.querySelector("#editFolder");
const folderPrivacy = document.querySelector("#folderPrivacy");
const folderSlack = document.querySelector("#folderSlack");
const folderReviews = document.querySelector("#folderReviews");
const folderHubSpot = document.querySelector("#folderHubSpot");
const translateFolder = document.querySelector("#translateFolder");
const destination = document.querySelector("#destination");
const move = document.querySelector("#move");
const editor = document.querySelector("#folderEditor");
const form = document.querySelector("#folderForm");
const folderName = document.querySelector("#folderName");
const folderColor = document.querySelector("#folderColor");
const folderParent = document.querySelector("#folderParent");
const folderError = document.querySelector("#folderError");
const saveFolder = document.querySelector("#saveFolder");
key.value = sessionStorage.getItem("cueporchOperator") || "";
const activeCredential = () => activeOperatorCredential(key);
let works = [];
let folders = [];
let current = null;
let editing;
let section = "Library";
let deletions = [];
let trashTimer;
let translationTimer;
const selected = new Map();
let closeCardPreview;
let inspectedWorkId = null;
let inspectorTrigger = null;
let inspectorRequestRevision = 0;
function request(path, method = "GET", body, headers = {}) {
    return fetch(path, {
        method,
        credentials: "same-origin",
        headers: operatorAuthHeaders(activeCredential(), { "Content-Type": "application/json", ...headers }, method),
        body: body ? JSON.stringify(body) : undefined,
    });
}
async function completed(response) {
    if (!response.ok) {
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        throw new Error(page.querySelector("p")?.textContent ||
            `Request failed (${response.status})`);
    }
    return response;
}
function action(button, run) {
    button.onclick = async () => {
        button.disabled = true;
        try {
            await run();
        }
        catch (error) {
            result.textContent = String(error);
        }
        finally {
            button.disabled = false;
            updateMove();
        }
    };
}
const timelineProjectCreate = document.querySelector("#timelineProjectCreate");
const timelineProjectTitle = document.querySelector("#timelineProjectTitle");
const timelineProjectSubmit = document.querySelector("#timelineProjectSubmit");
const timelineProjectDrafts = document.querySelector("#timelineProjectDrafts");
const timelineProjectList = document.querySelector("#timelineProjectList");
let focusNewProject = location.hash === "#timelineProjectCreate";
timelineProjectCreate.onsubmit = async (event) => {
    event.preventDefault();
    timelineProjectSubmit.disabled = true;
    try {
        const response = await request("/api/library/timeline-projects", "POST", {
            title: timelineProjectTitle.value.trim(),
        }).then(completed);
        const { id } = await response.json();
        location.assign("/operator/videos/" + encodeURIComponent(id) + "/timeline");
    }
    catch (error) {
        result.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        timelineProjectSubmit.disabled = false;
    }
};
async function loadTimelineProjects() {
    const credential = key.value;
    const { projects } = await request("/api/library/timeline-projects").then(completed).then(response => response.json());
    if (credential !== key.value)
        return;
    timelineProjectList.replaceChildren();
    for (const project of projects) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = `/operator/videos/${encodeURIComponent(project.id)}/timeline`;
        link.textContent = project.title;
        item.appendChild(link);
        timelineProjectList.appendChild(item);
    }
    timelineProjectDrafts.hidden = projects.length === 0;
}
function folderOptions(select) {
    folderChoices(select, folders, select === folderParent ? editing?.id : undefined);
}
function updateMove() {
    destination.disabled = !selected.size;
    deleteWorks.disabled = move.disabled = !selected.size;
    privacySelected.disabled = !selected.size || ![...selected.values()].every(work => work.editable_privacy);
    showcaseSelected.disabled = ratingSelected.disabled = !selected.size || selected.size > 50 ||
        ![...selected.values()].every(work => work.asset_type === "video");
    translateSelected.disabled = !selected.size || selected.size > 500 ||
        ![...selected.values()].some(work => work.asset_type === "video");
    if (libraryBulkBar) {
        libraryBulkBar.dataset.hasSelection = selected.size > 0 ? "true" : "false";
    }
    if (librarySelectedCount) {
        librarySelectedCount.textContent = selected.size === 1 ? "1 selected" : `${selected.size} selected`;
    }
}
function syncViewButtons() {
    const mode = view.value === "grid" ? "grid" : "list";
    viewGridBtn?.setAttribute("aria-pressed", String(mode === "grid"));
    viewListBtn?.setAttribute("aria-pressed", String(mode === "list"));
}
function privacyDisplayLabel(work) {
    if (work.editable_privacy) {
        const visibility = work.visibility || "private";
        return visibility === "embed_only"
            ? "Embed only"
            : visibility[0].toUpperCase() + visibility.slice(1);
    }
    return work.source_privacy || "Unknown";
}
function privacyBadgeClass(label) {
    const key = label.trim().toLowerCase();
    if (key === "public" || key === "anybody")
        return "studio-badge studio-badge-public";
    if (key === "password")
        return "studio-badge studio-badge-password";
    if (key === "unlisted")
        return "studio-badge studio-badge-unlisted";
    if (key === "embed only" || key === "embed_only")
        return "studio-badge studio-badge-embed";
    return "studio-badge studio-badge-private";
}
function deliveryBadgeInfo(work) {
    const transcode = (work.transcode_status || "").toLowerCase();
    if (transcode === "processing" || transcode === "pending" || transcode === "running" || transcode === "queued") {
        return { label: "Processing", cls: "studio-badge studio-badge-processing" };
    }
    if (transcode === "failed" || transcode === "error") {
        return { label: "Error", cls: "studio-badge studio-badge-error" };
    }
    const status = (work.delivery?.status || "").toLowerCase();
    if (work.delivery?.error) {
        return { label: "Error", cls: "studio-badge studio-badge-error" };
    }
    if (status === "published" || status === "ready" || status === "delivered" || transcode === "ready" || transcode === "complete") {
        return { label: "Ready", cls: "studio-badge studio-badge-ready" };
    }
    if (status === "queued" || status === "running" || status === "processing" || status === "pending") {
        return { label: "Processing", cls: "studio-badge studio-badge-processing" };
    }
    return { label: "Ready", cls: "studio-badge studio-badge-ready" };
}
function createThumbFallback(assetType) {
    const fallback = document.createElement("div");
    fallback.className = "studio-thumb-fallback";
    fallback.setAttribute("aria-hidden", "true");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "24");
    svg.setAttribute("height", "24");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.7");
    if (assetType === "video") {
        const poly = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
        poly.setAttribute("points", "8 5 19 12 8 19 8 5");
        poly.setAttribute("fill", "currentColor");
        poly.setAttribute("stroke", "none");
        svg.append(poly);
    }
    else {
        const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
        rect.setAttribute("x", "5");
        rect.setAttribute("y", "3");
        rect.setAttribute("width", "14");
        rect.setAttribute("height", "18");
        rect.setAttribute("rx", "2");
        svg.append(rect);
    }
    fallback.append(svg);
    return fallback;
}
function buildWorkThumb(work, triggerInspect) {
    const frame = document.createElement("div");
    frame.className = "studio-thumb-frame";
    const wrap = document.createElement("button");
    wrap.type = "button";
    wrap.className = "studio-thumb-wrap";
    wrap.setAttribute("aria-label", `Inspect thumbnail for ${work.title}`);
    const fallback = createThumbFallback(work.asset_type);
    if (work.poster_url) {
        const img = document.createElement("img");
        img.className = "studio-thumb-img";
        img.src = work.poster_url;
        img.alt = "";
        img.loading = "lazy";
        fallback.hidden = true;
        img.onerror = () => {
            img.hidden = true;
            fallback.hidden = false;
        };
        wrap.append(img);
    }
    wrap.append(fallback);
    wrap.onclick = () => triggerInspect(wrap);
    frame.append(wrap);
    const label = work.duration_label || durationText(work.duration_seconds);
    if (label) {
        const pill = document.createElement("span");
        pill.className = "studio-duration-pill";
        pill.setAttribute("aria-hidden", "true");
        pill.textContent = label;
        frame.append(pill);
    }
    return frame;
}
function closeInspector(restoreFocus = true) {
    if (!libraryInspector || libraryInspector.hidden)
        return;
    ++inspectorRequestRevision;
    libraryInspector.hidden = true;
    if (libraryInspectorBackdrop)
        libraryInspectorBackdrop.hidden = true;
    inspectedWorkId = null;
    if (restoreFocus && inspectorTrigger?.isConnected) {
        inspectorTrigger.focus();
    }
    inspectorTrigger = null;
}
async function openInspector(work, trigger) {
    if (!libraryInspector)
        return;
    const revision = ++inspectorRequestRevision;
    inspectedWorkId = work.id;
    inspectorTrigger = trigger;
    if (inspectorTitle)
        inspectorTitle.textContent = work.title;
    if (inspectorStatus)
        inspectorStatus.textContent = "";
    if (inspectorPosterSlot && inspectorPosterFallback) {
        inspectorPosterSlot.replaceChildren();
        if (work.poster_url) {
            const img = document.createElement("img");
            img.id = "inspectorPoster";
            img.alt = "";
            img.src = work.poster_url;
            inspectorPosterFallback.hidden = true;
            img.onerror = () => {
                img.remove();
                inspectorPosterFallback.hidden = false;
            };
            inspectorPosterSlot.append(img);
        }
        else {
            inspectorPosterFallback.hidden = false;
        }
    }
    const duration = work.duration_label || durationText(work.duration_seconds);
    if (inspectorDuration) {
        inspectorDuration.hidden = !duration;
        inspectorDuration.textContent = duration;
    }
    if (inspectorPrivacy) {
        const pLabel = privacyDisplayLabel(work);
        inspectorPrivacy.className = privacyBadgeClass(pLabel);
        inspectorPrivacy.textContent = pLabel;
    }
    if (inspectorDelivery) {
        const info = deliveryBadgeInfo(work);
        inspectorDelivery.className = info.cls;
        inspectorDelivery.textContent = info.label;
    }
    if (inspectorMeta) {
        inspectorMeta.textContent = [
            work.asset_type !== "video" ? work.asset_type : "",
            work.creator,
            libraryDate(work.added_at),
            work.quality,
        ].filter(Boolean).join(" · ");
    }
    if (inspectorEditLink) {
        inspectorEditLink.href = "/operator/videos/" + encodeURIComponent(work.id);
    }
    if (inspectorWatchLink) {
        if (work.delivery?.route_kind) {
            inspectorWatchLink.hidden = false;
            inspectorWatchLink.href = "/watch/" + work.delivery.route_kind + "/" + work.id;
        }
        else {
            inspectorWatchLink.hidden = true;
        }
    }
    if (inspectorWatchUrl)
        inspectorWatchUrl.value = "";
    if (inspectorEmbedCode)
        inspectorEmbedCode.value = "";
    if (inspectorCopyWatch)
        inspectorCopyWatch.disabled = true;
    if (inspectorCopyEmbed)
        inspectorCopyEmbed.disabled = true;
    libraryInspector.hidden = false;
    if (libraryInspectorBackdrop)
        libraryInspectorBackdrop.hidden = false;
    inspectorClose?.focus();
    try {
        const info = await getWorkInfo(work);
        if (revision !== inspectorRequestRevision || inspectedWorkId !== work.id)
            return;
        if (info.watch && inspectorWatchUrl) {
            inspectorWatchUrl.value = publicAddress(info.watch);
            if (inspectorCopyWatch)
                inspectorCopyWatch.disabled = false;
        }
        if (info.embed && inspectorEmbedCode) {
            const iframe = document.createElement("iframe");
            iframe.src = publicAddress(info.embed);
            iframe.title = info.title;
            iframe.width = "640";
            iframe.height = "360";
            iframe.allowFullscreen = true;
            iframe.referrerPolicy = "origin";
            iframe.setAttribute("allow", "autoplay; fullscreen; picture-in-picture");
            inspectorEmbedCode.value = iframe.outerHTML;
            if (inspectorCopyEmbed)
                inspectorCopyEmbed.disabled = false;
        }
    }
    catch (error) {
        if (revision === inspectorRequestRevision && inspectorStatus) {
            inspectorStatus.textContent = error instanceof Error ? error.message : String(error);
        }
    }
}
async function copyInspectorValue(field) {
    if (!field || !field.value)
        return;
    try {
        await navigator.clipboard.writeText(field.value);
        if (inspectorStatus)
            inspectorStatus.textContent = "Copied to clipboard.";
    }
    catch {
        field.focus();
        field.select();
        if (inspectorStatus)
            inspectorStatus.textContent = "Select and copy the highlighted text.";
    }
}
inspectorClose?.addEventListener("click", () => closeInspector(true));
libraryInspectorBackdrop?.addEventListener("click", () => closeInspector(true));
inspectorCopyWatch?.addEventListener("click", () => void copyInspectorValue(inspectorWatchUrl));
inspectorCopyEmbed?.addEventListener("click", () => void copyInspectorValue(inspectorEmbedCode));
document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && libraryInspector && !libraryInspector.hidden && !document.querySelector("dialog[open]")) {
        closeInspector(true);
    }
});
function renderTree() {
    function branch(parent) {
        const list = document.createElement("ul");
        for (const folder of folders.filter((entry) => entry.parent === parent)) {
            const li = document.createElement("li");
            li.append(folderButton(folder.name, folder.id, folder.color));
            const children = branch(folder.id);
            if (children.childElementCount)
                li.append(children);
            list.append(li);
        }
        return list;
    }
    const starredFolders = document.createElement("ul");
    if (section === "Starred") {
        for (const folder of folders.filter((entry) => entry.starred)) {
            const item = document.createElement("li");
            item.append(folderButton(folder.name, folder.id, folder.color));
            starredFolders.append(item);
        }
    }
    tree.replaceChildren(folderButton("Library", null), branch(null), sectionButton("Starred"), starredFolders, sectionButton("Watch later"), sectionButton("Recently deleted"));
    workBrowse.hidden = section === "Recently deleted";
    document.querySelector("#uploadHint").hidden = section !== "Library";
    document.querySelector("#uploadLibrary").hidden = section !== "Library";
    uploadDefaults.hidden = section !== "Library";
    trashBrowse.hidden = section !== "Recently deleted";
    for (const link of document.querySelectorAll(".operator-navigation a")) {
        if (!["/operator/library", "/operator/library?view=deleted"].includes(link.getAttribute("href")))
            continue;
        const isDeletedView = link.getAttribute("href").includes("?view=deleted");
        if (isDeletedView === (section === "Recently deleted"))
            link.setAttribute("aria-current", "page");
        else
            link.removeAttribute("aria-current");
    }
    const folder = folders.find((entry) => entry.id === current);
    heading.textContent =
        section === "Library" ? folder?.name || "Library" : section;
    deleteFolder.hidden = editFolder.hidden = starFolder.hidden = !folder;
    folderPrivacy.hidden = !folder;
    folderSlack.hidden = folderReviews.hidden = !folder;
    folderHubSpot.hidden = !folder;
    translateFolder.hidden = !folder;
    starFolder.textContent = folder?.starred ? "Unstar folder" : "Star folder";
    if (folder) {
        action(starFolder, () => setStar("folder", folder.id, !folder.starred));
        action(deleteFolder, () => removeItems("folder", [folder.id]));
        action(folderPrivacy, () => editFolderPrivacy(folder));
        action(folderSlack, () => editFolderSlack(folder));
        action(folderReviews, () => editFolderReviews(folder, {
            request, checked: completed, openDialog: openWorkDialog, status: workDialogStatus,
            publicBase: document.body.dataset.publicUrl || location.origin,
        }));
        action(folderHubSpot, () => editFolderHubSpot(folder));
        action(translateFolder, async () => requestTranslations([], folder));
    }
    folderOptions(destination);
    destination.value = current || "";
}
async function navigate(next, folder = null) {
    const leavingTrash = section === "Recently deleted";
    section = next;
    current = folder;
    selected.clear();
    workPage = 1;
    renderTree();
    tree.querySelector('[aria-current="true"]')?.focus();
    if (section === "Recently deleted") {
        ++workPageRevision;
        window.clearTimeout(workSearchTimer);
        await loadTrash();
    }
    else if (leavingTrash) {
        await load();
    }
    else {
        await loadWorkPage();
    }
}
function sectionButton(label) {
    const button = document.createElement("button");
    button.textContent = label;
    if (section === label)
        button.setAttribute("aria-current", "true");
    action(button, () => navigate(label));
    return button;
}
function folderButton(label, id, color) {
    const button = document.createElement("button");
    button.textContent = label;
    if (section === "Library" && id === current)
        button.setAttribute("aria-current", "true");
    if (color) {
        const dot = document.createElement("span");
        dot.className = "folder-dot";
        dot.style.backgroundColor = color;
        dot.setAttribute("aria-hidden", "true");
        button.prepend(dot);
    }
    action(button, () => navigate("Library", id));
    return button;
}
async function setStar(kind, id, starred) {
    await completed(await request("/api/library/star/" + kind + "/" + encodeURIComponent(id), "PUT", { starred }));
    await load();
    result.textContent = starred ? "Added to Starred." : "Removed from Starred.";
}
function libraryDate(value) {
    return value && Number.isFinite(Date.parse(value))
        ? new Date(value).toLocaleDateString()
        : "";
}
function durationText(seconds) {
    return seconds === null
        ? ""
        : Math.floor(seconds / 60) +
            ":" +
            String(Math.floor(seconds % 60)).padStart(2, "0");
}
function renderFolderResults(query, creatorFilter) {
    const matching = !creatorFilter && !privacy.value && (assetType.value === "" || assetType.value === "folders")
        ? folders.filter(folder => (section === "Library" ? folder.parent === current : section === "Starred" && folder.starred)
            && folder.name.toLocaleLowerCase().includes(query)) : [];
    if (sort.value === "title-desc")
        matching.reverse();
    folderBrowse.hidden = !matching.length;
    folderResults.dataset.view = view.value;
    folderResults.replaceChildren();
    for (const folder of matching) {
        const row = document.createElement("li");
        row.style.setProperty("--folder-color", folder.color);
        const open = document.createElement("button");
        open.type = "button";
        open.textContent = folder.name;
        action(open, async () => {
            if (assetType.value === "folders")
                assetType.value = "";
            search.value = "";
            await navigate("Library", folder.id);
        });
        row.append(open);
        folderResults.append(row);
    }
}
function cardPreview(work) {
    const area = document.createElement("div");
    area.className = "work-quick-preview";
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Preview";
    button.setAttribute("aria-label", "Preview " + work.title);
    button.setAttribute("aria-pressed", "false");
    const status = document.createElement("span");
    status.setAttribute("aria-live", "polite");
    area.append(button, status);
    let loading;
    let player;
    let revision = 0;
    function close() {
        revision += 1;
        window.clearTimeout(loading);
        loading = undefined;
        if (closeCardPreview === close)
            closeCardPreview = undefined;
        status.textContent = "";
        button.setAttribute("aria-pressed", "false");
        player?.pause();
        player?.removeAttribute("src");
        player?.load();
        player?.remove();
        player = undefined;
    }
    async function play() {
        if (closeCardPreview === close || !area.isConnected)
            return;
        closeCardPreview?.();
        closeCardPreview = close;
        const attempt = ++revision;
        status.textContent = "Loading preview…";
        try {
            const info = await getWorkInfo(work);
            if (!info.preview)
                throw new Error("No retained video to preview.");
            if (revision !== attempt || !area.isConnected)
                return;
            const ticket = await mediaTicket(work, info.preview);
            if (revision !== attempt || !area.isConnected)
                return;
            const video = document.createElement("video");
            video.muted = true;
            video.playsInline = true;
            video.loop = true;
            video.setAttribute("aria-label", work.title + " preview");
            video.src = ticket.preview;
            player = video;
            area.append(video);
            await video.play();
            if (player !== video)
                return;
            button.setAttribute("aria-pressed", "true");
            status.textContent = "";
        }
        catch (error) {
            if (revision !== attempt)
                return;
            close();
            status.textContent = error instanceof Error ? error.message : String(error);
        }
    }
    button.onclick = () => {
        if (closeCardPreview === close)
            close();
        else
            void play();
    };
    area.onpointerenter = event => {
        if (event.pointerType === "mouse")
            loading = window.setTimeout(() => void play(), 180);
    };
    area.onpointerleave = close;
    area.onkeydown = event => { if (event.key === "Escape")
        close(); };
    return area;
}
function renderWorks() {
    closeCardPreview?.();
    if (inspectedWorkId && !works.some((work) => work.id === inspectedWorkId)) {
        closeInspector(false);
    }
    const query = search.value.trim().toLocaleLowerCase();
    const author = creator.value.trim().toLocaleLowerCase();
    renderFolderResults(query, author);
    syncViewButtons();
    const pageStart = (workPage - 1) * workPageSize;
    items.replaceChildren();
    table.hidden = !workTotal;
    table.dataset.view = view.value;
    empty.hidden = Boolean(workTotal) || !folderBrowse.hidden;
    for (const work of works) {
        const row = items.insertRow();
        row.dataset.workId = work.id;
        row.dataset.selected = selected.has(work.id) ? "true" : "false";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = selected.has(work.id);
        checkbox.setAttribute("aria-label", "Select " + work.title);
        checkbox.onchange = () => {
            if (checkbox.checked)
                selected.set(work.id, work);
            else
                selected.delete(work.id);
            row.dataset.selected = checkbox.checked ? "true" : "false";
            updateMove();
        };
        row.insertCell().append(checkbox);
        const title = row.insertCell();
        const cellWrap = document.createElement("div");
        cellWrap.className = "studio-work-cell";
        const copy = document.createElement("div");
        copy.className = "studio-work-copy";
        const name = document.createElement("span");
        name.className = "work-title";
        name.textContent = work.title;
        copy.append(name);
        const info = document.createElement("small");
        info.className = "work-info";
        info.textContent = [
            work.asset_type === "video" ? "" : work.asset_type,
            work.creator,
            work.duration_label || durationText(work.duration_seconds),
            work.version_count > 1 ? work.version_count + " retained versions" : "",
            libraryDate(work.added_at),
        ]
            .filter(Boolean)
            .join(" · ");
        copy.append(info);
        if (work.asset_type === "video" && work.quality !== "owner file needed")
            copy.append(cardPreview(work));
        cellWrap.append(buildWorkThumb(work, (trigger) => void openInspector(work, trigger)), copy);
        title.append(cellWrap);
        const sharing = row.insertCell();
        const pLabel = privacyDisplayLabel(work);
        if (work.editable_privacy) {
            const button = document.createElement("button");
            button.className = privacyBadgeClass(pLabel);
            button.textContent = pLabel;
            button.setAttribute("aria-label", "Change privacy for " + work.title);
            action(button, () => editPrivacy(work));
            sharing.append(button);
        }
        else {
            const badge = document.createElement("span");
            badge.className = privacyBadgeClass(pLabel);
            badge.textContent = pLabel;
            sharing.append(badge);
        }
        row.insertCell().textContent = [
            work.quality,
            ...work.exceptions.map((item) => typeof item === "string" ? item : JSON.stringify(item)),
        ].join(" · ");
        const deliveryCell = row.insertCell();
        const deliveryWrap = document.createElement("div");
        deliveryWrap.className = "studio-delivery-cell";
        const dInfo = deliveryBadgeInfo(work);
        const dBadge = document.createElement("span");
        dBadge.className = dInfo.cls;
        dBadge.textContent = dInfo.label;
        deliveryWrap.append(dBadge);
        const dDetail = [work.delivery?.status, work.delivery?.error].filter(Boolean).join(" · ") || "Preserved locally";
        if (dDetail.toLowerCase() !== dInfo.label.toLowerCase()) {
            const detailText = document.createElement("small");
            detailText.textContent = dDetail;
            deliveryWrap.append(detailText);
        }
        deliveryCell.append(deliveryWrap);
        const actions = row.insertCell();
        const actionWrap = document.createElement("div");
        actionWrap.className = "studio-actions-cell";
        const inspectBtn = document.createElement("button");
        inspectBtn.type = "button";
        inspectBtn.className = "studio-btn-secondary studio-btn-sm";
        inspectBtn.textContent = "Inspect";
        inspectBtn.setAttribute("aria-label", "Inspect " + work.title);
        inspectBtn.onclick = () => void openInspector(work, inspectBtn);
        actionWrap.append(inspectBtn);
        if (work.delivery?.route_kind) {
            const link = document.createElement("a");
            link.className = "studio-btn-secondary studio-btn-sm";
            link.href = "/watch/" + work.delivery.route_kind + "/" + work.id;
            link.textContent = "Watch";
            actionWrap.append(link);
        }
        actionWrap.append(cardMenu(work));
        if (work.title_sync_error) {
            const sync = document.createElement("p");
            sync.textContent = "Syncing title with the original video host.";
            actionWrap.append(sync);
        }
        const star = document.createElement("button");
        star.className = "studio-btn-ghost studio-btn-sm";
        star.textContent = work.starred ? "Unstar" : "Star";
        star.setAttribute("aria-label", (work.starred ? "Unstar " : "Star ") + work.title);
        action(star, () => setStar("work", work.id, !work.starred));
        actionWrap.append(star);
        const remove = document.createElement("button");
        remove.className = "studio-btn-danger studio-btn-sm";
        remove.textContent = "Delete";
        remove.setAttribute("aria-label", "Delete " + work.title);
        action(remove, () => removeItems("work", [work.id]));
        actionWrap.append(remove);
        const destinations = work.asset_type !== "video" ? [] : work.public_eligible ? [false, true] : [false];
        for (const pub of destinations) {
            const button = document.createElement("button");
            button.className = "studio-btn-secondary studio-btn-sm";
            button.textContent = pub ? "Publish publicly" : "Deliver privately";
            action(button, async () => {
                await completed(await request("/api/delivery/" + encodeURIComponent(work.id), "POST", { public: pub }));
                result.textContent = "Queued " + work.title;
            });
            actionWrap.append(button);
        }
        actions.append(actionWrap);
    }
    const showPagination = workTotal > workPageSize;
    workPagination.hidden = !showPagination;
    if (showPagination) {
        workRange.textContent =
            `Showing ${pageStart + 1}–${Math.min(pageStart + workPageSize, workTotal)} of ${workTotal}`;
    }
    else {
        workRange.textContent = "";
    }
    updateMove();
}
function updatePageControls(loading) {
    workFirst.disabled = workPrev.disabled = loading || workPage <= 1;
    workNext.disabled = workLast.disabled = loading || workPage * workPageSize >= workTotal;
}
const workDialog = document.querySelector("#workDialog");
const workDialogTitle = document.querySelector("#workDialogTitle");
const workDialogBody = document.querySelector("#workDialogBody");
const workDialogStatus = document.querySelector("#workDialogStatus");
const titleEditor = document.querySelector("#titleEditor");
const titleForm = document.querySelector("#titleForm");
const workTitle = document.querySelector("#workTitle");
const titleError = document.querySelector("#titleError");
const saveTitle = document.querySelector("#saveTitle");
function workEndpoint(work) {
    return "/api/library/work/" + encodeURIComponent(work.id);
}
async function getWorkInfo(work) {
    return (await completed(await request(workEndpoint(work)))).json();
}
function cardMenu(work) {
    const menu = document.createElement("details");
    menu.className = "work-menu";
    const summary = document.createElement("summary");
    summary.textContent = "Actions";
    summary.setAttribute("aria-label", "Actions for " + work.title);
    menu.append(summary);
    const video = work.asset_type === "video" ? [
        ["Share", () => shareDialog(work)],
        ["Copy link", () => shareDialog(work, "watch")],
        ["Review link", () => reviewLinksDialog(work)],
        ["Copy embed code", () => shareDialog(work, "embed")],
        ["Add to showcases", () => addShowcaseMembers([work.id])],
        ["Set video rating", () => editRatings([work.id])],
        [
            work.watch_later ? "Remove from Watch later" : "Watch later",
            () => saveForLater(work),
        ],
        ["Change thumbnail", () => thumbnailDialog(work)],
        ["Replace", () => versionsDialog(work)],
    ] : [];
    const entries = [
        ...video,
        ["Rename", () => editTitle(work, false)],
        ["Create a copy", () => editTitle(work, true)],
        [work.asset_type === "video" ? "Video info" : "File info", () => infoDialog(work, false)],
        ["Download", () => infoDialog(work, true)],
    ];
    if (work.asset_type === "video") {
        entries.unshift(["Edit video details", () => { location.href = "/operator/videos/" + encodeURIComponent(work.id); }]);
    }
    if (work.vimeo_source)
        entries.push(["Restore Vimeo privacy", () => restoreVimeoPrivacy(work)]);
    for (const [label, run] of entries) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        action(button, async () => {
            menu.open = false;
            summary.focus();
            await run();
        });
        menu.append(button);
    }
    return menu;
}
function openWorkDialog(title) {
    clearTimeout(translationTimer);
    delete workDialogBody.dataset.translationBatch;
    workDialogTitle.textContent = title;
    workDialogBody.replaceChildren();
    workDialogStatus.textContent = "";
    if (!workDialog.open)
        workDialog.showModal();
    return workDialogBody;
}
function videoBatch(title, label, count, submit) {
    const body = openWorkDialog(title);
    const summary = document.createElement("p");
    summary.textContent = typeof count === "string" ? count : `${count} selected ${count === 1 ? "video" : "videos"}`;
    const form = document.createElement("form");
    form.className = "library-batch-form";
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = label;
    body.append(summary, form);
    form.append(save);
    form.onsubmit = async (event) => {
        event.preventDefault();
        save.disabled = true;
        workDialogStatus.textContent = "";
        try {
            const message = await submit(new FormData(form));
            if (form.isConnected)
                workDialogStatus.textContent = message;
        }
        catch (error) {
            if (form.isConnected)
                workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
        }
        finally {
            save.disabled = false;
        }
    };
    return { form, save };
}
async function addShowcaseMembers(works) {
    const response = await completed(await request("/api/showcases"));
    const destinations = await response.json();
    const { form, save } = videoBatch("Add to showcases", "Add videos", works.length, async (fields) => {
        const showcases = fields.getAll("showcase");
        if (!showcases.length)
            throw new Error("Choose at least one showcase.");
        const response = await completed(await request("/api/showcases/selected-videos", "POST", { works, showcases }));
        const { added, showcases: count } = await response.json();
        return added ? `Added ${added} entries across ${count} ${count === 1 ? "showcase" : "showcases"}.`
            : "These videos are already in the selected showcases.";
    });
    if (!destinations.length) {
        save.hidden = true;
        const link = document.createElement("a");
        link.href = "/operator/showcases";
        link.textContent = "Create a showcase first";
        form.prepend(link);
        return;
    }
    const choices = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = "Showcases";
    choices.append(legend);
    for (const destination of destinations) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.name = "showcase";
        input.value = destination.id;
        label.append(input, ` ${destination.settings.title} (${destination.settings.visibility.replace("_", " ")})`);
        choices.append(label);
    }
    form.prepend(choices);
}
function editRatings(works) {
    const { form } = videoBatch("Set video rating", "Apply rating", works.length, async (fields) => {
        const response = await completed(await request("/api/library/ratings", "PUT", {
            works, mode: fields.get("mode"), prompt: fields.get("prompt"), start: Number(fields.get("start")),
        }));
        const { updated } = await response.json();
        return updated ? `Saved rating settings for ${updated} ${updated === 1 ? "video" : "videos"}.`
            : "The selected videos already use these rating settings.";
    });
    const template = document.querySelector("#batchRatingFields");
    form.prepend(template.content.cloneNode(true));
    const mode = form.querySelector("[name=mode]");
    const fields = form.querySelector("fieldset");
    mode.onchange = () => { fields.disabled = fields.hidden = mode.value === "none"; };
}
const translationEndpoint = "/api/library/subtitle-translations";
const translationLabels = {
    queued: "Queued", running: "Translating", waiting: "Waiting for approval", complete: "Complete",
    rejected: "Rejected", superseded: "Source or destination changed", failed: "Failed", skipped: "Skipped",
};
function requestTranslations(works, folder) {
    let requestId = crypto.randomUUID();
    let languages = "";
    const scope = folder ? `${folder.name} and its subfolders` : works.length;
    const { form } = videoBatch("Translate subtitles", "Queue translations", scope, async (fields) => {
        const source = String(fields.get("source") || "").trim();
        const target = String(fields.get("target") || "").trim();
        const pair = source + ":" + target;
        if (languages && languages !== pair)
            requestId = crypto.randomUUID();
        languages = pair;
        const response = await completed(await request(translationEndpoint, "POST", {
            id: requestId, works, folder: folder?.id, source_language: source, target_language: target,
        }));
        if (form.isConnected)
            showTranslations(await response.json());
        return "";
    });
    const fields = document.querySelector("#batchTranslationFields");
    form.prepend(fields.content.cloneNode(true));
}
async function translationReport(id, method = "GET") {
    return (await completed(await request(`${translationEndpoint}/${id}`, method))).json();
}
function showTranslations(batch) {
    const body = openWorkDialog(`Subtitle translations · ${batch.source} → ${batch.target}`);
    body.dataset.translationBatch = batch.id;
    const list = document.createElement("ul");
    for (const item of batch.items) {
        const row = document.createElement("li");
        const link = document.createElement("a");
        link.href = `/operator/videos/${encodeURIComponent(item.work)}/languages`;
        link.textContent = item.title;
        row.append(link, ` · ${translationLabels[item.state] || item.state}`);
        if (item.reason)
            row.append(` · ${item.reason}`);
        list.append(row);
    }
    const finished = batch.items.filter(item => item.state === "complete").length;
    if (batch.restored) {
        workDialogStatus.textContent = `Restored history. ${finished} of ${batch.items.length} complete at export.`;
        body.append(list);
        return;
    }
    workDialogStatus.textContent = `${finished} of ${batch.items.length} complete.`;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.textContent = "Retry failed or skipped";
    retry.disabled = !batch.items.some(item => ["blocked", "failed", "superseded", "rejected", "skipped"].includes(item.state));
    const pending = batch.items.some(item => ["queued", "running", "waiting"].includes(item.state));
    let generation = 0;
    function schedule() {
        if (pending)
            translationTimer = window.setTimeout(() => { if (workDialog.open)
                void refresh("GET"); }, 1200);
    }
    async function refresh(method) {
        clearTimeout(translationTimer);
        const attempt = ++generation;
        try {
            const next = await translationReport(batch.id, method);
            if (attempt !== generation || !workDialog.open || body.dataset.translationBatch !== batch.id)
                return;
            if (method === "GET" && JSON.stringify(next.items) === JSON.stringify(batch.items))
                schedule();
            else
                showTranslations(next);
        }
        catch (error) {
            if (workDialog.open && body.dataset.translationBatch === batch.id) {
                retry.disabled = false;
                workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
            }
        }
    }
    retry.onclick = () => { retry.disabled = true; void refresh("PUT"); };
    body.append(retry, list);
    schedule();
}
async function recentTranslations() {
    const { batches } = await (await completed(await request(translationEndpoint))).json();
    const body = openWorkDialog("Subtitle translation batches");
    if (!batches.length) {
        workDialogStatus.textContent = "No subtitle translation batches yet.";
        return;
    }
    for (const batch of batches) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = `${batch.source} → ${batch.target} · ${batch.items} items · ${new Date(batch.created * 1000).toLocaleString()}`;
        if (batch.restored)
            button.textContent += " · Restored history";
        action(button, async () => showTranslations(await translationReport(batch.id)));
        const row = document.createElement("p");
        row.append(button);
        body.append(row);
    }
}
action(showcaseSelected, () => addShowcaseMembers([...selected.keys()]));
action(ratingSelected, async () => editRatings([...selected.keys()]));
action(translateSelected, async () => requestTranslations([...selected.keys()]));
action(translationBatches, recentTranslations);
function publicAddress(path) {
    return new URL(path, document.body.dataset.publicUrl || location.origin).href;
}
function editPrivacy(work) {
    const endpoint = workEndpoint(work) + "/privacy";
    const groupEndpoint = workEndpoint(work) + "/group-playback";
    return openPrivacy({
        groupPlayback: {
            read: async () => (await completed(await request(groupEndpoint))).json(),
            save: async (body) => (await completed(await request(groupEndpoint, "POST", body, { "X-CuePorch-Team": "1" }))).json(),
        },
        open: openWorkDialog,
        read: async () => (await completed(await request(endpoint))).json(),
        save: async (settings) => (await completed(await request(endpoint, "PUT", settings))).json(),
        reload: load,
        absolute: publicAddress,
        status: workDialogStatus,
    });
}
async function restoreVimeoPrivacy(work) {
    const endpoint = workEndpoint(work) + "/source-privacy";
    const read = async () => (await completed(await request(endpoint))).json();
    const state = await read();
    const body = openWorkDialog("Restore Vimeo privacy");
    const detail = document.createElement("p");
    const mode = state.settings.visibility.replace("_", " ");
    const sites = state.settings.embed === "domains" ? state.settings.domains.join(", ") : state.settings.embed;
    detail.textContent = `Recorded visibility: ${mode}. Embedding: ${sites}. Downloads: ${state.settings.download ? "on" : "off"}.`;
    body.append(detail);
    if (state.issue || !state.eligible) {
        const status = document.createElement("p");
        status.textContent = state.issue || "A local MP4 and a CuePorch-managed work route are required to switch a public hosted copy.";
        body.append(status);
    }
    if (!state.eligible)
        return;
    if (state.hosted) {
        const handoff = document.createElement("p");
        handoff.textContent = "CuePorch will make the hosted copy private before enabling these viewer links. Existing CuePorch work addresses are retained.";
        body.append(handoff);
    }
    const form = document.createElement("form");
    const password = document.createElement("input");
    if (state.settings.visibility === "password") {
        const label = document.createElement("label");
        label.textContent = "Replacement viewer password";
        password.type = "password";
        password.maxLength = 256;
        password.required = !state.has_password;
        label.append(password);
        form.append(label);
    }
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Apply recorded privacy";
    form.append(save);
    body.append(form);
    function status(current, saved) {
        save.disabled = current.handoff === "pending";
        if (current.handoff === "pending") {
            workDialogStatus.textContent = current.handoff_error || "Confirming the hosted copy is private…";
            window.setTimeout(async () => {
                if (!workDialog.open || !body.contains(form))
                    return;
                try {
                    const latest = await read();
                    if (workDialog.open && body.contains(form))
                        status(latest, true);
                    if (latest.handoff !== "pending")
                        await load();
                }
                catch (error) {
                    workDialogStatus.textContent = String(error);
                    save.disabled = false;
                }
            }, 1500);
        }
        else if (current.pending) {
            workDialogStatus.textContent = "Waiting for the configured publication approval.";
        }
        else if (saved) {
            workDialogStatus.textContent = "Source privacy applied. Open Share to copy the available CuePorch links.";
        }
    }
    status(state, false);
    form.onsubmit = async (event) => {
        event.preventDefault();
        save.disabled = true;
        try {
            const updated = await (await completed(await request(endpoint, "PUT", { password: password.value }))).json();
            password.value = "";
            password.required = state.settings.visibility === "password" && !updated.has_password;
            status(updated, true);
            await load();
        }
        catch (error) {
            workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
            save.disabled = false;
        }
    };
}
async function defaultPrivacy() {
    const response = await completed(await request("/api/library/upload-defaults"));
    return { ...privateSettings, ...await response.json() };
}
async function folderPolicy(id) {
    const response = await completed(await request(`/api/library/folders/${id}/privacy`));
    return response.json();
}
function editMetadataDefaults(container, path, initial, presets) {
    const form = document.createElement("form");
    const fields = uploadMetadataFields(form);
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Save upload metadata";
    form.append(save);
    container.append(form);
    fields.populate(initial ?? {}, undefined, presets);
    form.onsubmit = async (event) => {
        event.preventDefault();
        save.disabled = true;
        try {
            const response = await completed(await request(path, "PUT", { upload_metadata: fields.values() }));
            const saved = await response.json();
            fields.populate(saved.upload_metadata, undefined, saved.appearance_presets);
            workDialogStatus.textContent = "Upload metadata saved for new videos.";
        }
        catch (error) {
            workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
        }
        finally {
            save.disabled = false;
        }
    };
}
async function editFolderPrivacy(folder) {
    const existing = await folderPolicy(folder.id);
    const body = openWorkDialog("Folder privacy");
    const summary = document.createElement("p");
    summary.textContent = existing.inherited ? "This folder currently inherits its parent’s privacy settings."
        : "Apply these settings to videos in this folder and its subfolders. Subfolders with their own override keep it.";
    body.append(summary);
    const fields = sharingFields(body);
    fields.populate({ ...privateSettings, ...existing.settings, has_password: existing.enabled && existing.has_password,
        allowed: existing.allowed });
    fields.save.textContent = "Apply folder override";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Remove folder override";
    remove.hidden = !existing.enabled;
    body.append(remove);
    editMetadataDefaults(body, `/api/library/folders/${folder.id}/privacy`, existing.upload_metadata, existing.appearance_presets);
    async function save(enabled) {
        fields.save.disabled = remove.disabled = true;
        try {
            const response = await completed(await request(`/api/library/folders/${folder.id}/privacy`, "PUT", {
                ...fields.values(), enabled,
            }));
            const policy = await response.json();
            fields.populate({ ...privateSettings, ...policy.settings, has_password: policy.enabled && policy.has_password,
                allowed: policy.allowed });
            remove.hidden = !policy.enabled;
            workDialogStatus.textContent = enabled ? `Folder override saved for ${policy.affected} video(s).`
                : "Folder override removed. Existing video settings were kept.";
            await load();
        }
        catch (error) {
            workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
        }
        finally {
            fields.save.disabled = remove.disabled = false;
        }
    }
    fields.form.onsubmit = (event) => { event.preventDefault(); void save(true); };
    remove.onclick = () => { void save(false); };
}
async function editFolderHubSpot(folder) {
    const path = "/api/library/hubspot-media-bridge/folder";
    const response = await request(path);
    const bridge = await (await completed(response)).json();
    const localSync = bridge.active && bridge.folder === folder.id;
    openWorkDialog("HubSpot Media Bridge");
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.textContent = !bridge.configured
        ? "Configure HubSpot Media Bridge to sync library folders."
        : !bridge.connected
            ? "Connect HubSpot to sync this folder."
            : localSync
                ? `HubSpot sync is active for ${folder.name}.`
                : bridge.active
                    ? bridge.folder
                        ? `HubSpot sync is active for a different folder. Syncing ${folder.name} will replace it as the HubSpot folder.`
                        : "HubSpot sync is active."
                    : bridge.folder
                        ? "The saved folder uses a different HubSpot connection."
                        : `${folder.name} will become the HubSpot folder.`;
    workDialogBody.append(status);
    if (bridge.configured && bridge.connected && (!bridge.folder || bridge.active) && !localSync) {
        const sync = document.createElement("button");
        sync.textContent = "Sync this folder to HubSpot";
        action(sync, async () => {
            await completed(await request(path, "PUT", { folder: folder.id }, { "X-CuePorch-Integration": "1" }));
            await editFolderHubSpot(folder);
        });
        workDialogBody.append(sync);
    }
    else if (localSync) {
        const stop = document.createElement("button");
        stop.textContent = "Stop HubSpot folder sync";
        action(stop, async () => {
            await completed(await request(path, "DELETE", {}, { "X-CuePorch-Integration": "1" }));
            await editFolderHubSpot(folder);
        });
        workDialogBody.append(stop);
    }
}
const editFolderSlack = (folder) => showFolderSlack(folder, {
    request, checked: completed, openDialog: openWorkDialog, status: workDialogStatus,
});
async function editUploadDefaults() {
    const initial = await defaultPrivacy();
    const path = "/api/library/upload-defaults";
    await openPrivacy({
        title: "Your upload defaults",
        success: "Upload defaults saved.",
        open: openWorkDialog,
        read: async () => initial,
        save: async (settings) => {
            const response = await completed(await request(path, "PUT", settings));
            return { ...privateSettings, ...await response.json() };
        },
        reload: async () => { },
        absolute: publicAddress,
        status: workDialogStatus,
    });
    editMetadataDefaults(workDialogBody, path, initial.upload_metadata, initial.appearance_presets);
}
action(uploadDefaults, editUploadDefaults);
action(privacySelected, async () => {
    const selection = [...selected.keys()];
    await openPrivacy({
        title: "Apply privacy to selected videos",
        open: openWorkDialog,
        read: async () => privateSettings,
        save: async ({ password, ...settings }) => {
            const response = await completed(await request("/api/library/privacy", "PUT", {
                ...settings, password, works: selection,
            }));
            const outcome = await response.json();
            return {
                ...privateSettings, ...settings,
                pending: outcome.pending ? settings : null,
            };
        },
        reload: load,
        absolute: publicAddress,
        status: workDialogStatus,
    });
});
async function copyText(field) {
    try {
        await navigator.clipboard.writeText(field.value);
        workDialogStatus.textContent = "Copied to clipboard.";
    }
    catch {
        field.focus();
        field.select();
        workDialogStatus.textContent = "Select and copy the highlighted text.";
    }
}
async function mediaBridgeControls(work) {
    let receipt;
    const path = workEndpoint(work) + "/hubspot-media-bridge";
    try {
        const response = await request(path);
        const done = await completed(response);
        receipt = await done.json();
    }
    catch {
        return null;
    }
    const { configured, connected, eligible, state } = receipt;
    if (!configured)
        return null;
    if (state === "off" && (!connected || !eligible))
        return null;
    const group = document.createElement("div");
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", "HubSpot Media Bridge");
    const title = document.createElement("h3");
    title.textContent = "HubSpot Media Bridge";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.textContent = bridgeStatusText(receipt);
    group.append(title, status);
    const addButton = document.createElement("button");
    addButton.textContent = state === "published" ? "Update HubSpot video" : "Add video to HubSpot";
    const removeButton = document.createElement("button");
    removeButton.textContent = "Remove video from HubSpot";
    const refreshButton = document.createElement("button");
    refreshButton.textContent = "Refresh HubSpot status";
    if (!eligible || !connected || state === "queued" || state === "waiting") {
        addButton.hidden = true;
    }
    if (state === "off" || state === "archived" || !connected || receipt.managed) {
        removeButton.hidden = true;
    }
    action(addButton, async () => {
        const response = await request(path, "PUT", {}, { "X-CuePorch-Integration": "1" });
        await completed(response);
        const updated = await mediaBridgeControls(work);
        if (updated && group.isConnected)
            group.replaceWith(updated);
    });
    action(removeButton, async () => {
        const response = await request(path, "DELETE", {}, { "X-CuePorch-Integration": "1" });
        await completed(response);
        const updated = await mediaBridgeControls(work);
        if (updated && group.isConnected)
            group.replaceWith(updated);
    });
    action(refreshButton, async () => {
        const updated = await mediaBridgeControls(work);
        if (!group.isConnected)
            return;
        if (updated)
            group.replaceWith(updated);
        else
            group.remove();
    });
    group.append(addButton, removeButton, refreshButton);
    return group;
}
function bridgeStatusText(receipt) {
    if (receipt.problem)
        return receipt.problem;
    switch (receipt.state) {
        case "published": return "Published to HubSpot";
        case "waiting": return "Waiting for publication approval";
        case "queued": return "Queued for HubSpot";
        case "unconfirmed": return "Unconfirmed by HubSpot";
        case "archived": return "Archived in HubSpot";
        case "canceled": return "Canceled";
        default: return receipt.state || "Ready";
    }
}
async function shareDialog(work, copy) {
    const info = await getWorkInfo(work);
    openWorkDialog("Share " + info.title);
    if (!work.asset_type || work.asset_type === "video") {
        for (const [label, destination] of [["YouTube", "youtube"], ["LinkedIn", "linkedin"], ["Facebook", "facebook"], ["X", "x"]]) {
            const social = document.createElement("a");
            social.href = `/operator/videos/${work.id}/social?destination=${destination}`;
            social.textContent = `Publish to ${label}`;
            workDialogBody.append(social);
        }
    }
    if (!copy && (!work.asset_type || work.asset_type === "video")) {
        const placeholder = document.createElement("div");
        workDialogBody.append(placeholder);
        void mediaBridgeControls(work).then(controls => {
            if (!placeholder.isConnected)
                return;
            if (controls)
                placeholder.replaceWith(controls);
            else
                placeholder.remove();
        });
    }
    if (!info.watch && !info.embed) {
        const link = document.createElement("a");
        link.href = "/operator/exhibitions";
        link.textContent = "Manage private screening grants";
        workDialogBody.append("No viewer link has been created. ", link);
        return;
    }
    const watch = info.watch && document.createElement("input");
    const embed = info.embed && document.createElement("textarea");
    if (watch && info.watch)
        watch.value = publicAddress(info.watch);
    if (embed && info.embed) {
        const iframe = document.createElement("iframe");
        iframe.src = publicAddress(info.embed);
        iframe.title = info.title;
        iframe.width = "640";
        iframe.height = "360";
        iframe.allowFullscreen = true;
        iframe.referrerPolicy = "origin";
        iframe.setAttribute("allow", "autoplay; fullscreen; picture-in-picture");
        embed.value = iframe.outerHTML;
    }
    for (const [label, field] of [
        ["Watch link", watch],
        ["Embed code", embed],
    ]) {
        if (!field)
            continue;
        const labelElement = document.createElement("label");
        labelElement.textContent = label;
        field.readOnly = true;
        field.setAttribute("aria-label", label);
        labelElement.append(field);
        const button = document.createElement("button");
        button.textContent = "Copy " + label.toLowerCase();
        action(button, () => copyText(field));
        workDialogBody.append(labelElement, button);
    }
    if (copy) {
        const field = copy === "watch" ? watch : embed;
        if (field)
            await copyText(field);
        else
            workDialogStatus.textContent = copy === "watch"
                ? "This video is shared through its embed."
                : "Embedding is disabled for this video.";
    }
}
async function mediaTicket(work, sha256) {
    const response = await completed(await request(workEndpoint(work) + "/ticket", "POST", { sha256 }));
    const urls = await response.json();
    return urls;
}
async function reviewLinksDialog(work) {
    const endpoint = workEndpoint(work) + "/review-links";
    const sourcesEndpoint = workEndpoint(work) + "/vimeo-review-links";
    const [linkResponse, defaultResponse, reviewSourceResponse] = await Promise.all([
        request(endpoint).then(completed),
        request("/api/review-defaults").then(completed),
        request(sourcesEndpoint).then(completed),
    ]);
    const reviewSources = await reviewSourceResponse.json();
    const links = await linkResponse.json();
    const defaults = await defaultResponse.json();
    openWorkDialog("Review links");
    const editor = document.createElement("form");
    const fields = {
        name: reviewField("Review link name", "text"),
        expires: reviewField("Expires", "datetime-local"),
        password: reviewField("Review password", "password"),
        removePassword: reviewField("Remove saved password", "checkbox"),
        allowDownload: reviewField("Allow download", "checkbox"),
        allowVersions: reviewField("Allow previous versions", "checkbox"),
        allowComment: reviewField("Allow comments", "checkbox"),
        allowStatus: reviewField("Allow status changes", "checkbox"),
        allowResolved: reviewField("Allow resolved comments", "checkbox"),
        dark: reviewField("Dark mode", "checkbox"),
        showOthers: reviewField("Show other videos after playback", "checkbox"),
        logo: reviewField("Review logo", "file"),
        removeLogo: reviewField("Remove saved logo", "checkbox"),
        autoCreate: reviewField("Automatically create review links for new uploads", "checkbox"),
    };
    fields.name.input.required = true;
    fields.name.input.maxLength = 128;
    fields.expires.input.required = true;
    fields.password.input.maxLength = 256;
    fields.password.input.autocomplete = "new-password";
    fields.logo.input.accept = "image/png,image/jpeg,image/webp";
    fields.autoCreate.input.checked = defaults.auto_create;
    const save = document.createElement("button");
    const saveDefaults = document.createElement("button");
    saveDefaults.type = "button";
    saveDefaults.textContent = "Save as default settings";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "New review link";
    let logo = null;
    const currentChoices = async () => {
        const newLogo = fields.logo.input.files?.[0];
        let reviewLogo = fields.removeLogo.input.checked ? null : logo;
        if (newLogo) {
            const form = new FormData();
            form.append("logo", newLogo);
            const response = await completed(await fetch("/api/review-logos", {
                method: "POST",
                credentials: "same-origin",
                headers: operatorAuthHeaders(activeCredential(), {}, "POST"),
                body: form,
            }));
            reviewLogo = (await response.json()).logo;
        }
        const password = fields.password.input.value;
        return {
            name: fields.name.input.value,
            expires: new Date(fields.expires.input.value).getTime() / 1000,
            allow_download: fields.allowDownload.input.checked,
            allow_versions: fields.allowVersions.input.checked,
            allow_comment: fields.allowComment.input.checked,
            allow_status: fields.allowStatus.input.checked,
            allow_resolved: fields.allowResolved.input.checked,
            dark: fields.dark.input.checked,
            show_other_videos: fields.showOthers.input.checked,
            logo: reviewLogo,
            ...(fields.removePassword.input.checked
                ? { remove_password: true }
                : password ? { password } : {}),
        };
    };
    function populate(link) {
        const settings = link || defaults;
        const due = new Date(link ? link.expires * 1000 : Date.now() + defaults.lifetime_seconds * 1000);
        const localDate = new Date(due.getTime() - due.getTimezoneOffset() * 60000);
        fields.name.input.value = link?.name || "";
        fields.expires.input.value = localDate.toISOString().slice(0, 16);
        fields.password.input.value = "";
        fields.removePassword.label.hidden = !settings.password;
        fields.removePassword.input.checked = false;
        fields.allowDownload.input.checked = settings.allow_download;
        fields.allowVersions.input.checked = settings.allow_versions;
        fields.allowComment.input.checked = settings.allow_comment;
        fields.allowStatus.input.checked = settings.allow_status;
        fields.allowResolved.input.checked = settings.allow_resolved;
        fields.dark.input.checked = settings.dark;
        fields.showOthers.input.checked = settings.show_other_videos;
        logo = settings.logo;
        fields.logo.input.value = "";
        fields.removeLogo.label.hidden = !logo;
        fields.removeLogo.input.checked = false;
        save.textContent = link ? "Save review settings" : "Create review link";
        cancel.hidden = !link;
        editor.onsubmit = async (event) => {
            event.preventDefault();
            save.disabled = true;
            try {
                const body = await currentChoices();
                await completed(await request(link ? endpoint + "/" + link.id : endpoint, link ? "PUT" : "POST", body));
                await reopen();
                workDialogStatus.textContent = link ? "Review link saved." : "Review link created.";
            }
            catch (error) {
                workDialogStatus.textContent = String(error);
            }
            finally {
                save.disabled = false;
            }
        };
    }
    const reopen = () => reviewLinksDialog(work);
    action(saveDefaults, async () => {
        try {
            const choices = await currentChoices();
            await completed(await request("/api/review-defaults", "PUT", {
                ...choices,
                lifetime_seconds: choices.expires - Date.now() / 1000,
                auto_create: fields.autoCreate.input.checked,
            }));
            await reopen();
            workDialogStatus.textContent = "Default review settings saved.";
        }
        catch (error) {
            workDialogStatus.textContent = String(error);
        }
    });
    cancel.onclick = () => populate();
    editor.append(...Object.values(fields).map(({ label }) => label), save, saveDefaults, cancel);
    populate();
    const list = document.createElement("ul");
    for (const link of links) {
        const row = document.createElement("li");
        const title = document.createElement("strong");
        title.textContent = link.name;
        const state = link.expires <= Date.now() / 1000 ? "Expired" : link.enabled ? "Enabled" : "Disabled";
        row.append(title, " · " + state + " · " + new Date(link.expires * 1000).toLocaleString());
        const address = new URL(link.path, document.body.dataset.publicUrl || location.origin);
        const field = document.createElement("input");
        field.value = address.href;
        field.readOnly = true;
        field.setAttribute("aria-label", "Link for " + link.name);
        const open = document.createElement("a");
        open.href = address.href;
        open.target = "_blank";
        open.rel = "noopener noreferrer";
        open.textContent = "Review page";
        row.append(field, open);
        const update = async (path, method, data) => {
            try {
                await completed(await request(endpoint + "/" + link.id + path, method, data));
                await reopen();
            }
            catch (error) {
                workDialogStatus.textContent = String(error);
            }
        };
        const buttons = [
            ["Copy review link", () => copyText(field)],
            ["Preview as reviewer", async () => {
                    const preview = window.open("about:blank", "_blank");
                    if (!preview) {
                        workDialogStatus.textContent = "Allow a new tab to open the preview.";
                        return;
                    }
                    try {
                        preview.opener = null;
                        const response = await completed(await request(endpoint + "/" + link.id + "/preview", "POST"));
                        const receipt = await response.json();
                        preview.location.replace(new URL(receipt.path, location.origin));
                    }
                    catch (error) {
                        preview.close();
                        workDialogStatus.textContent = String(error);
                    }
                }],
            ["Manage", async () => { populate(link); fields.name.input.focus(); }],
            ["Comments", () => manageReviewFeedback(work, link, reopen)],
            [link.enabled ? "Disable" : "Enable", () => update("", "PUT", { enabled: !link.enabled })],
            ["Make a copy", () => update("/copy", "POST")],
            ["Delete", () => update("", "DELETE")],
        ];
        for (const [label, click] of buttons) {
            const button = document.createElement("button");
            button.textContent = label;
            action(button, click);
            row.append(button);
        }
        list.append(row);
    }
    if (reviewSources.links.length || reviewSources.issues?.length || reviewSources.availability_issue) {
        const section = document.createElement('section');
        const heading = document.createElement('h2');
        heading.textContent = 'Vimeo review settings';
        section.append(heading);
        for (const text of [
            reviewSources.availability_issue,
            ...(reviewSources.issues ?? []).map(issue => `Review link ${issue.source_position} · ${issue.detail}`),
        ]) {
            if (!text)
                continue;
            const note = document.createElement("p");
            note.textContent = text;
            section.append(note);
        }
        for (const link of reviewSources.links) {
            const row = document.createElement('div');
            const name = document.createElement('div');
            name.textContent = link.name;
            const status = document.createElement('div');
            const now = Date.now() / 1000;
            const eligible = link.enabled &&
                link.expires !== null &&
                link.expires > now &&
                link.replacement === undefined;
            if (link.replacement === null) {
                status.textContent = 'Locally removed';
            }
            else if (link.replacement !== undefined) {
                status.textContent = 'Previously replaced';
            }
            else if (!link.enabled) {
                status.textContent = 'Disabled';
            }
            else if (link.expires === null) {
                status.textContent = 'Expiration unavailable';
            }
            else if (link.expires <= now) {
                status.textContent = 'Expired';
            }
            if (link.logo_required) {
                status.textContent = [status.textContent, 'Add the review logo in CuePorch'].filter(Boolean).join(' · ');
            }
            row.append(name, status);
            if (eligible) {
                let passwordInput;
                if (link.needs_password) {
                    const passwordField = reviewField('Password for replacement of ' + link.name, 'password');
                    passwordField.input.maxLength = 256;
                    passwordField.input.autocomplete = 'new-password';
                    passwordInput = passwordField.input;
                    row.append(passwordField.label);
                }
                const button = document.createElement('button');
                button.type = 'button';
                button.textContent = 'Create replacement for ' + link.name;
                button.addEventListener('click', async () => {
                    button.disabled = true;
                    try {
                        await completed(await request(sourcesEndpoint + '/' + encodeURIComponent(link.id), 'POST', { password: passwordInput ? passwordInput.value : '' }));
                        await reopen();
                        workDialogStatus.textContent = `Replacement created for ${link.name}.`;
                    }
                    catch (error) {
                        workDialogStatus.textContent = error instanceof Error ? error.message : String(error);
                    }
                    finally {
                        button.disabled = false;
                    }
                });
                row.append(button);
            }
            section.append(row);
        }
        workDialogBody.append(section);
    }
    workDialogBody.append(list, editor);
}
function reviewField(text, type) {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = type;
    label.append(text, input);
    return { label, input };
}
async function manageReviewFeedback(work, link, back) {
    const versions = await (await completed(await request(workEndpoint(work) + "/versions"))).json();
    openWorkDialog("Comments for " + link.name);
    const backButton = document.createElement("button");
    backButton.textContent = "Back to review links";
    action(backButton, back);
    const picker = document.createElement("select");
    const label = document.createElement("label");
    label.textContent = "Video version";
    label.append(picker);
    versions.forEach((version, index) => {
        if (version.video_files.some((file) => file.format === "mp4")) {
            picker.append(new Option(version.current ? "Current version" : "Previous version " + index, version.key));
        }
    });
    const list = document.createElement("ol");
    const download = document.createElement("button");
    download.textContent = "Download comments CSV";
    const markers = document.createElement("button");
    markers.textContent = "Download Premiere markers";
    const url = () => link.path + "/feedback/" + picker.value;
    const render = async () => {
        if (!picker.value) {
            workDialogStatus.textContent = "This review has no playable version.";
            download.disabled = true;
            markers.disabled = true;
            return;
        }
        const data = await (await completed(await request(url()))).json();
        workDialogStatus.textContent = data.status;
        list.replaceChildren();
        for (const comment of data.comments) {
            const row = document.createElement("li");
            const author = document.createElement("strong");
            author.textContent = comment.author;
            const text = document.createElement("p");
            renderCommentText(text, comment.body);
            row.append(author, " · " + comment.seconds.toFixed(2) + " seconds", text);
            if (!comment.parent) {
                const control = document.createElement("button");
                control.textContent = comment.resolved ? "Reopen thread" : "Resolve thread";
                action(control, async () => {
                    await completed(await request(url() + "/" + comment.id + "/resolved", "PUT", {
                        resolved: !comment.resolved,
                    }));
                    await render();
                });
                row.append(control);
            }
            list.append(row);
        }
        if (!list.children.length) {
            const row = document.createElement("li");
            row.textContent = "No comments yet.";
            list.append(row);
        }
    };
    picker.onchange = () => render().catch((error) => { workDialogStatus.textContent = String(error); });
    const downloadEntries = [
        { button: download, path: "/comments.csv", name: "review-comments.csv" },
        { button: markers, path: "/markers.json", name: "cueporch-review-markers.json" },
    ];
    for (const { button, path, name } of downloadEntries) {
        action(button, async () => {
            const response = await completed(await request(url() + path));
            const object = URL.createObjectURL(await response.blob());
            const file = document.createElement("a");
            file.href = object;
            file.download = name;
            file.click();
            window.setTimeout(() => URL.revokeObjectURL(object), 1000);
        });
    }
    const form = document.createElement('form');
    form.hidden = !picker.value;
    const csvLabel = document.createElement('label');
    csvLabel.textContent = 'Vimeo review CSV';
    const fileInput = document.createElement('input');
    fileInput.type = 'file';
    fileInput.accept = '.csv,text/csv';
    fileInput.required = true;
    csvLabel.append(fileInput);
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.textContent = 'Import Vimeo review notes';
    const sourceCutLabel = document.createElement('label');
    sourceCutLabel.textContent = 'Source cut in CSV';
    sourceCutLabel.hidden = true;
    const sourceCut = document.createElement('select');
    sourceCutLabel.append(sourceCut);
    form.append(csvLabel, submit, sourceCutLabel);
    const clearSourceCut = () => {
        sourceCut.replaceChildren();
        sourceCutLabel.hidden = true;
    };
    fileInput.addEventListener('change', clearSourceCut);
    picker.addEventListener('change', clearSourceCut);
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        const file = fileInput.files?.[0];
        if (!file)
            return;
        const target = url();
        const cut = sourceCutLabel.hidden ? '' : sourceCut.value;
        submit.disabled = true;
        fileInput.disabled = true;
        picker.disabled = true;
        try {
            const formData = new FormData();
            formData.append('file', file);
            if (cut)
                formData.append('source_cut', cut);
            const response = await fetch(target + '/vimeo-comments.csv', {
                method: 'POST',
                credentials: 'same-origin',
                headers: operatorAuthHeaders(activeCredential(), {}, 'POST'),
                body: formData,
            });
            if (response.status === 409 &&
                response.headers.get('content-type')?.includes('application/json')) {
                const data = await response.clone().json();
                if (Array.isArray(data.versions) &&
                    data.versions.every((version) => typeof version === 'string')) {
                    sourceCut.replaceChildren(...data.versions.map((label) => new Option(label, label)));
                    sourceCutLabel.hidden = false;
                    sourceCut.focus();
                    workDialogStatus.textContent =
                        'Choose the source cut from the CSV and import again.';
                    return;
                }
            }
            const result = await (await completed(response)).json();
            await render();
            workDialogStatus.textContent =
                `Imported ${result.imported} notes · ${result.existing} already present.`;
            form.reset();
            clearSourceCut();
        }
        catch (error) {
            workDialogStatus.textContent =
                error instanceof Error ? error.message : String(error);
        }
        finally {
            submit.disabled = false;
            fileInput.disabled = false;
            picker.disabled = false;
        }
    });
    workDialogBody.append(backButton, label, download, markers, form, list);
    await render();
}
let thumbnailUrl;
async function thumbnailDialog(work) {
    const info = await getWorkInfo(work);
    const endpoint = workEndpoint(work) + "/thumbnail";
    const existing = info.thumbnail ? await request(endpoint) : null;
    const blob = existing?.ok ? await existing.blob() : null;
    openWorkDialog("Change thumbnail");
    if (blob) {
        thumbnailUrl = URL.createObjectURL(blob);
        const current = document.createElement("img");
        current.alt = "Current thumbnail";
        current.src = thumbnailUrl;
        current.className = "thumbnail-preview";
        workDialogBody.append(current);
    }
    const save = async (response) => {
        try {
            await completed(response);
            workDialog.close();
            result.textContent = "Thumbnail saved.";
        }
        catch (error) {
            workDialogStatus.textContent = String(error);
        }
    };
    const uploadLabel = document.createElement("label");
    const upload = document.createElement("input");
    upload.type = "file";
    upload.accept = "image/jpeg,image/png,image/webp";
    uploadLabel.textContent = "Upload thumbnail";
    uploadLabel.append(upload);
    const uploadButton = document.createElement("button");
    uploadButton.textContent = "Use uploaded image";
    action(uploadButton, async () => {
        const image = upload.files?.[0];
        if (!image) {
            workDialogStatus.textContent = "Choose a thumbnail image.";
            return;
        }
        const data = new FormData();
        data.append("image", image);
        await save(await fetch(endpoint, {
            method: "POST",
            credentials: "same-origin",
            headers: operatorAuthHeaders(activeCredential(), {}, "POST"),
            body: data,
        }));
    });
    workDialogBody.append(uploadLabel, uploadButton);
    if (info.preview) {
        const hash = info.preview;
        const video = document.createElement("video");
        video.muted = true;
        video.preload = "metadata";
        const slider = document.createElement("input");
        slider.type = "range";
        slider.min = "0";
        slider.step = "0.01";
        slider.value = "0";
        slider.disabled = true;
        const at = document.createElement("output");
        const label = document.createElement("label");
        label.textContent = "Frame time";
        label.append(slider, at);
        const frameButton = document.createElement("button");
        frameButton.textContent = "Use selected frame";
        frameButton.disabled = true;
        slider.oninput = () => {
            video.currentTime = Number(slider.value);
            at.textContent = slider.value + " seconds";
        };
        video.onloadedmetadata = () => {
            if (!Number.isFinite(video.duration) || video.duration <= 0)
                return;
            slider.max = Math.max(0, video.duration - 0.1).toFixed(2);
            slider.value = "0";
            slider.disabled = false;
            frameButton.disabled = false;
            at.textContent = "0 seconds";
        };
        action(frameButton, async () => {
            await save(await request(endpoint, "POST", {
                seconds: Number(slider.value),
                media: hash,
            }));
        });
        workDialogBody.append(video, label, frameButton);
        video.src = (await mediaTicket(work, hash)).preview;
    }
}
async function versionsDialog(work) {
    const endpoint = workEndpoint(work) + "/versions";
    const versions = await (await completed(await request(endpoint))).json();
    const current = versions[0].key;
    openWorkDialog("Replace video");
    const save = async (response, label) => {
        try {
            workDialogStatus.textContent = "Preparing the video version…";
            await completed(await response);
            workDialog.close();
            await load();
            result.textContent = label;
        }
        catch (error) {
            (workDialog.open ? workDialogStatus : result).textContent = String(error);
        }
    };
    const uploadLabel = document.createElement("label");
    const upload = document.createElement("input");
    upload.type = "file";
    upload.accept = ".mp4,.mov,.webm,.mkv";
    uploadLabel.textContent = "Replacement video file";
    uploadLabel.append(upload);
    const replace = document.createElement("button");
    replace.textContent = "Save as new version";
    const cancelChunked = document.createElement("button");
    cancelChunked.type = "button";
    cancelChunked.textContent = "Cancel upload";
    cancelChunked.hidden = true;
    let replaceAbort = null;
    cancelChunked.onclick = () => { replaceAbort?.abort(); };
    action(replace, async () => {
        const video = upload.files?.[0];
        if (!video) {
            workDialogStatus.textContent = "Choose a replacement video file.";
            return;
        }
        if (shouldUseChunkedUpload(video)) {
            replaceAbort = new AbortController();
            cancelChunked.hidden = false;
            try {
                workDialogStatus.textContent = "Starting upload...";
                await uploadChunked({
                    file: video,
                    target: "replace_version",
                    credential: activeCredential(),
                    params: { work_id: work.id, current },
                    signal: replaceAbort.signal,
                    onProgress: info => {
                        if (info.phase === "completing") {
                            workDialogStatus.textContent = "Preparing the video version…";
                        }
                        else if (info.phase === "retrying") {
                            workDialogStatus.textContent = `Retrying chunk ${info.chunk} of ${info.totalChunks}...`;
                        }
                        else if (info.phase === "uploading") {
                            workDialogStatus.textContent = `Uploading chunk ${info.chunk} of ${info.totalChunks}`;
                        }
                    },
                });
                workDialog.close();
                await load();
                result.textContent = "New version saved.";
            }
            catch (error) {
                (workDialog.open ? workDialogStatus : result).textContent =
                    error instanceof Error ? error.message : String(error);
            }
            finally {
                replaceAbort = null;
                cancelChunked.hidden = true;
            }
            return;
        }
        const inputs = new FormData();
        inputs.append("video", video);
        inputs.append("current", current);
        await save(fetch(endpoint, {
            method: "POST",
            credentials: "same-origin",
            headers: operatorAuthHeaders(activeCredential(), {}, "POST"),
            body: inputs,
        }), "New version saved.");
    });
    const prepareHdr = document.createElement("button");
    prepareHdr.textContent = "Prepare HDR from retained original";
    workDialogStatus.textContent = versions[0].hdr_status ?? "";
    prepareHdr.hidden = versions[0].hdr_status === "HDR ready";
    action(prepareHdr, async () => {
        workDialogStatus.textContent = "Preparing HDR viewing copies…";
        try {
            const response = await completed(await request(endpoint + "/prepare-hdr", "POST", { current }));
            const { hdr_status } = await response.json();
            workDialogStatus.textContent = hdr_status;
            prepareHdr.hidden = hdr_status === "HDR ready";
        }
        catch (error) {
            workDialogStatus.textContent = String(error);
        }
    });
    const heading = document.createElement("h3");
    heading.textContent = "Version history";
    const list = document.createElement("ol");
    for (const [index, version] of versions.entries()) {
        const entry = document.createElement("li");
        const media = version.video_files[0];
        entry.textContent = [
            version.current ? "Current version" : "Previous version " + index,
            libraryDate(version.saved_at),
            durationText(version.duration_seconds),
            media ? media.format.toUpperCase() : "Video file needed",
        ].filter(Boolean).join(" · ");
        if (!version.current && media) {
            const restore = document.createElement("button");
            restore.textContent = "Restore previous version " + index;
            action(restore, () => save(request(endpoint + "/restore", "POST", {
                current,
                restore: version.key,
            }), "Previous version restored."));
            entry.append(" ", restore);
        }
        list.append(entry);
    }
    workDialogBody.append(uploadLabel, replace, cancelChunked, prepareHdr, heading, list);
}
async function infoDialog(work, download) {
    const info = await getWorkInfo(work);
    openWorkDialog(download ? "Download " + info.title : info.asset_type === "video" ? "Video info" : "File info");
    if (!download) {
        const facts = document.createElement("dl");
        const fields = {
            Title: info.title,
            "Imported title": info.source_title === info.title ? "" : info.source_title,
            Description: info.description,
            Creator: info.creator,
            Source: info.source,
            "Source privacy": info.source_privacy,
            Duration: info.duration_seconds === null
                ? ""
                : info.duration_seconds + " seconds",
            Recovery: info.disposition,
        };
        for (const [label, value] of Object.entries(fields)) {
            if (!value)
                continue;
            const key = document.createElement("dt");
            key.textContent = label;
            const field = document.createElement("dd");
            field.textContent = value;
            facts.append(key, field);
        }
        workDialogBody.append(facts);
        if (info.preview) {
            const hash = info.preview;
            const preview = document.createElement("button");
            preview.textContent = `Load ${info.asset_type} preview`;
            action(preview, async () => {
                const url = (await mediaTicket(work, hash)).preview;
                if (info.asset_type === "image") {
                    const image = document.createElement("img");
                    image.alt = info.title;
                    image.src = url;
                    preview.replaceWith(image);
                }
                else {
                    const player = document.createElement(info.asset_type === "audio" ? "audio" : "video");
                    player.src = url;
                    player.controls = true;
                    player.preload = "metadata";
                    preview.replaceWith(player);
                }
            });
            workDialogBody.append(preview);
        }
    }
    const list = document.createElement("ul");
    for (const file of info.files) {
        const playable = file.role === "original" || file.role === "playback";
        if (download && !playable)
            continue;
        const item = document.createElement("li");
        item.textContent = [
            file.role,
            file.format.toUpperCase(),
            file.name,
            file.language,
            file.bytes.toLocaleString() + " bytes",
        ]
            .filter(Boolean)
            .join(" · ");
        if (playable) {
            const button = document.createElement("button");
            button.textContent = "Download " + file.role;
            action(button, async () => {
                const link = document.createElement("a");
                link.href = (await mediaTicket(work, file.sha256)).download;
                link.download = "";
                link.referrerPolicy = "no-referrer";
                link.click();
            });
            item.append(" ", button);
        }
        list.append(item);
    }
    if (list.childElementCount)
        workDialogBody.append(list);
    else
        workDialogBody.append("No file is available.");
    if (download && info.asset_type === "video" && list.childElementCount) {
        const guide = document.querySelector("#editorFileHandoff").content.cloneNode(true);
        guide.querySelector("[data-editor-file-links]").href = `/operator/videos/${work.id}/file-links`;
        workDialogBody.append(guide);
    }
}
workDialog.onclose = () => {
    workDialogBody.replaceChildren();
    if (thumbnailUrl)
        URL.revokeObjectURL(thumbnailUrl);
    thumbnailUrl = undefined;
};
async function saveForLater(work) {
    await completed(await request(workEndpoint(work) + "/watch-later", "PUT", {
        saved: !work.watch_later,
    }));
    await load();
    result.textContent = work.watch_later
        ? "Removed from Watch later."
        : "Added to Watch later.";
}
function editTitle(work, copy) {
    document.querySelector("#titleEditorHeading").textContent = copy
        ? "Create a copy"
        : "Rename work";
    workTitle.value = copy ? work.title.slice(0, 121) + " (copy)" : work.title;
    titleError.textContent = "";
    saveTitle.textContent = copy ? "Create copy" : "Save title";
    titleForm.onsubmit = async (event) => {
        event.preventDefault();
        saveTitle.disabled = true;
        try {
            await completed(await request(workEndpoint(work) + (copy ? "/copy" : "/title"), copy ? "POST" : "PUT", { title: workTitle.value }));
            titleEditor.close();
            if (copy) {
                section = "Library";
                current = null;
                search.value = "";
                creator.value = "";
                privacy.value = "";
            }
            await load();
            result.textContent = copy
                ? "Private copy added to Library."
                : "Title saved.";
        }
        catch (error) {
            (titleEditor.open ? titleError : result).textContent = String(error);
        }
        finally {
            saveTitle.disabled = false;
        }
    };
    titleEditor.showModal();
    workTitle.select();
}
document.querySelector("#cancelTitle").onclick = () => titleEditor.close();
const trashPath = "/api/library/recently-deleted";
function renderTrash() {
    const actor = trashActor.value.trim().toLocaleLowerCase();
    const visible = deletions.filter((item) => (!trashType.value || item.kind === trashType.value) &&
        item.actor.toLocaleLowerCase().includes(actor));
    trashItems.replaceChildren();
    trashEmpty.hidden = !!visible.length;
    trashTable.hidden = !visible.length;
    for (const item of visible) {
        const row = trashItems.insertRow();
        row.insertCell().textContent = item.title;
        row.insertCell().textContent = item.kind === "work" ? "Work" : "Folder";
        row.insertCell().textContent = item.actor;
        row.insertCell().textContent = new Date(item.deleted_at * 1000).toLocaleString();
        row.insertCell().textContent = item.error
            ? "Waiting for the original video host. Retrying."
            : {
                withdrawing: "Withdrawing",
                restoring: "Restoring",
                deleted: "Ready to restore",
            }[item.state];
        const actions = row.insertCell();
        if (item.state === "deleted") {
            const button = document.createElement("button");
            button.textContent = "Restore";
            button.setAttribute("aria-label", "Restore " + item.title);
            action(button, async () => {
                await completed(await request(trashPath + "/" + item.id + "/restore", "POST"));
                result.textContent = "Restoration queued.";
                await loadTrash();
            });
            const purge = document.createElement("button");
            purge.textContent = "Purge";
            purge.setAttribute("aria-label", "Purge " + item.title);
            action(purge, async () => {
                if (!window.confirm("Permanently remove " + item.title + " from recovery? You will no longer be able to restore it."))
                    return;
                await completed(await request(trashPath + "/" + item.id, "DELETE"));
                result.textContent = "Removed from recovery.";
                await loadTrash();
            });
            actions.append(button, purge);
        }
    }
}
async function loadTrash() {
    window.clearTimeout(trashTimer);
    const previous = deletions;
    deletions = await (await completed(await request(trashPath))).json();
    if (section !== "Recently deleted")
        return;
    const currentIds = new Set(deletions.map((item) => item.id));
    if (previous.some((item) => !currentIds.has(item.id)))
        await load(false);
    renderTrash();
    if (deletions.some((item) => item.state !== "deleted")) {
        trashTimer = window.setTimeout(() => {
            if (section === "Recently deleted")
                void loadTrash().catch((error) => {
                    result.textContent = String(error);
                });
        }, 1200);
    }
}
async function removeItems(kind, ids) {
    await completed(await request(trashPath, "POST", { kind, items: ids }));
    result.textContent =
        "Items moved to Recently deleted. Hosted withdrawal may still be in progress.";
    await load();
}
action(deleteWorks, async () => {
    const count = selected.size;
    const message = count === 1
        ? "Move the selected item to Recently deleted? You can restore it for 30 days."
        : `Move ${count} selected items to Recently deleted? You can restore them for 30 days.`;
    if (!window.confirm(message))
        return;
    await removeItems("work", [...selected.keys()]);
});
action(document.querySelector("#refreshTrash"), loadTrash);
trashType.onchange = trashActor.oninput = renderTrash;
let headerEpoch = 0;
let loadedHeaderKey = null;
function clearLibraryHeader() {
    const el = document.getElementById("libraryHeaderMembers");
    if (!el)
        return;
    el.setAttribute("role", "status");
    el.removeAttribute("aria-label");
    el.textContent = "";
}
function setLibraryHeaderStatus(message) {
    const el = document.getElementById("libraryHeaderMembers");
    if (!el)
        return;
    el.setAttribute("role", "status");
    el.removeAttribute("aria-label");
    el.textContent = message;
}
function memberInitials(name) {
    const parts = name.trim().split(/\s+/).filter(Boolean);
    if (parts.length === 0)
        return "?";
    if (parts.length === 1)
        return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}
function membersSummary(total) {
    if (total === 0)
        return "No workspace members";
    if (total === 1)
        return "1 workspace member";
    return `${total} workspace members`;
}
function renderLibraryHeader(data) {
    const el = document.getElementById("libraryHeaderMembers");
    if (!el)
        return;
    const nodes = [];
    for (const name of data.members) {
        const item = document.createElement("span");
        item.className = "library-avatar-wrapper";
        item.setAttribute("role", "listitem");
        item.setAttribute("aria-label", name);
        const bubble = document.createElement("span");
        bubble.className = "library-avatar";
        bubble.setAttribute("aria-hidden", "true");
        bubble.textContent = memberInitials(name);
        item.appendChild(bubble);
        nodes.push(item);
    }
    const remaining = data.total - data.members.length;
    if (remaining > 0) {
        const label = remaining === 1 ? "1 more member" : `${remaining} more members`;
        const item = document.createElement("span");
        item.className = "library-avatar-wrapper";
        item.setAttribute("role", "listitem");
        item.setAttribute("aria-label", label);
        const bubble = document.createElement("span");
        bubble.className = "library-avatar-more";
        bubble.setAttribute("aria-hidden", "true");
        bubble.textContent = `+${remaining}`;
        item.appendChild(bubble);
        nodes.push(item);
    }
    el.setAttribute("role", "list");
    el.setAttribute("aria-label", membersSummary(data.total));
    el.replaceChildren(...nodes);
}
async function loadLibraryHeader() {
    const currentKey = activeCredential();
    if (loadedHeaderKey === currentKey)
        return;
    const epoch = ++headerEpoch;
    loadedHeaderKey = null;
    setLibraryHeaderStatus("Loading workspace members…");
    try {
        const response = await request("/api/library/header");
        if (!response.ok)
            throw new Error(`header ${response.status}`);
        const data = await response.json();
        if (epoch !== headerEpoch)
            return;
        if (!Array.isArray(data.members) || typeof data.total !== "number") {
            throw new Error("invalid header payload");
        }
        const names = data.members.filter((n) => typeof n === "string");
        loadedHeaderKey = currentKey;
        renderLibraryHeader({ members: names, total: data.total });
    }
    catch {
        if (epoch !== headerEpoch)
            return;
        setLibraryHeaderStatus("Workspace members unavailable");
    }
}
async function load(refreshTrash = true) {
    try {
        await loadInner(refreshTrash);
        void loadLibraryHeader();
    }
    catch (error) {
        headerEpoch++;
        loadedHeaderKey = null;
        clearLibraryHeader();
        throw error;
    }
}
async function loadWorkPage(facets = false, requestedPage = workPage) {
    window.clearTimeout(workSearchTimer);
    const revision = ++workPageRevision;
    const access = key.value;
    const query = search.value.trim();
    const scope = section === "Starred" ? "starred" : section === "Watch later" ? "watch-later" :
        workspaceSearch && query && current === null ? "workspace" : "library";
    const params = new URLSearchParams({
        scope, page: String(requestedPage), q: query, creator: creator.value.trim(), privacy: privacy.value,
        kind: assetType.value, sort: sort.value,
    });
    if (current)
        params.set("folder", current);
    if (facets)
        params.set("facets", "1");
    table.setAttribute("aria-busy", "true");
    updatePageControls(true);
    try {
        const response = await request("/api/library/page?" + params).then(completed);
        const data = await response.json();
        if (revision !== workPageRevision || access !== key.value)
            return;
        if (data.creators && data.privacy_modes) {
            const previous = privacy.value;
            creators.replaceChildren(...data.creators.map(name => new Option(name, name)));
            privacy.replaceChildren(new Option("All", ""), ...data.privacy_modes.map(mode => new Option(mode, mode)));
            privacy.value = data.privacy_modes.includes(previous) ? previous : "";
        }
        works = data.items;
        workTotal = data.total;
        workPage = data.page;
        workPageSize = data.page_size;
        renderWorks();
    }
    catch (error) {
        if (revision === workPageRevision && access === key.value)
            throw error;
    }
    finally {
        if (revision === workPageRevision && access === key.value) {
            table.removeAttribute("aria-busy");
            updatePageControls(false);
        }
    }
}
async function loadInner(refreshTrash = true) {
    const revision = ++libraryRevision;
    const access = key.value;
    const folderResponse = await request("/api/library/folders").then(completed);
    const data = await folderResponse.json();
    if (revision !== libraryRevision || access !== key.value)
        return;
    folders = data;
    if (!folders.some((entry) => entry.id === current))
        current = null;
    selected.clear();
    library.hidden = false;
    renderTree();
    if (section !== "Recently deleted")
        await loadWorkPage(true);
    if (focusNewProject) {
        focusNewProject = false;
        timelineProjectTitle.focus();
    }
    timelineProjectDrafts.hidden = true;
    void loadTimelineProjects().catch(error => { result.textContent = String(error); });
    if (section === "Recently deleted" && refreshTrash)
        await loadTrash();
}
function openEditor(folder) {
    editing = folder;
    document.querySelector("#folderEditorTitle").textContent = folder
        ? "Edit folder"
        : "New folder";
    folderOptions(folderParent);
    folderParent.value = (folder ? folder.parent : current) || "";
    folderName.value = folder?.name || "";
    folderColor.value = folder?.color || "#164e5a";
    folderError.textContent = "";
    editor.showModal();
    folderName.focus();
}
form.onsubmit = async (event) => {
    event.preventDefault();
    saveFolder.disabled = true;
    try {
        const prefix = "/api/library/folders";
        await completed(await request(editing ? prefix + "/" + editing.id : prefix, editing ? "PUT" : "POST", {
            name: folderName.value,
            color: folderColor.value,
            parent: folderParent.value || null,
        }));
        editor.close();
        await load();
        result.textContent = "Folder saved.";
    }
    catch (error) {
        if (editor.open)
            folderError.textContent = String(error);
        else
            result.textContent = String(error);
    }
    finally {
        saveFolder.disabled = false;
    }
};
action(move, async () => {
    const count = selected.size;
    await completed(await request("/api/library/placement", "PUT", {
        works: [...selected.keys()],
        folder: destination.value || null,
    }));
    await load();
    result.textContent =
        count === 1 ? "Moved one work." : `Moved ${count} works.`;
});
document.querySelector("#newFolder").onclick = () => openEditor();
editFolder.onclick = () => openEditor(folders.find((folder) => folder.id === current));
document.querySelector("#cancelFolder").onclick = () => editor.close();
function showPageError(error) {
    result.textContent = String(error);
}
workFirst.onclick = () => void loadWorkPage(false, 1).catch(showPageError);
workPrev.onclick = () => void loadWorkPage(false, workPage - 1).catch(showPageError);
workNext.onclick = () => void loadWorkPage(false, workPage + 1).catch(showPageError);
workLast.onclick = () => void loadWorkPage(false, Math.ceil(workTotal / workPageSize)).catch(showPageError);
function changeFilters(delay = 0) {
    selected.clear();
    updateMove();
    ++workPageRevision;
    window.clearTimeout(workSearchTimer);
    workPage = 1;
    updatePageControls(true);
    if (delay)
        workSearchTimer = window.setTimeout(() => void loadWorkPage().catch(showPageError), delay);
    else
        void loadWorkPage().catch(showPageError);
}
search.oninput = creator.oninput = () => changeFilters(120);
assetType.onchange = privacy.onchange = sort.onchange = () => changeFilters();
view.onchange = () => {
    selected.clear();
    syncViewButtons();
    renderWorks();
};
viewGridBtn?.addEventListener("click", () => {
    if (view.value !== "grid") {
        view.value = "grid";
        view.dispatchEvent(new Event("change"));
    }
});
viewListBtn?.addEventListener("click", () => {
    if (view.value !== "list") {
        view.value = "list";
        view.dispatchEvent(new Event("change"));
    }
});
syncViewButtons();
libraryUploader({
    available: () => !library.hidden && section === "Library",
    folder: () => current,
    folderOptions,
    credential: () => key.value,
    defaults: folder => readUploadPrivacy(folder, path => request(path).then(completed)),
    reload: () => load(),
});
key.addEventListener("input", () => {
    ++headerEpoch;
    ++workPageRevision;
    ++libraryRevision;
    window.clearTimeout(workSearchTimer);
    loadedHeaderKey = null;
    clearLibraryHeader();
});
const loadButton = document.querySelector("#load");
const linked = new URL(location.href).searchParams;
const workspaceSearch = linked.has("q");
if (workspaceSearch)
    search.value = (linked.get("q") ?? "").slice(0, 120);
if (linked.get("view") === "deleted")
    section = "Recently deleted";
let workspaceAction = linked.get("action");
let slackResult = linked.get("slack");
let linkedFolder = slackResult ? null : linked.get("folder");
action(loadButton, async () => {
    await load();
    persistOperatorCredential(key.value);
    result.textContent = "Library loaded.";
    if (linkedFolder) {
        const destination = folders.find(item => item.id === linkedFolder);
        linkedFolder = null;
        if (destination)
            await navigate("Library", destination.id);
    }
    if (slackResult) {
        const folder = folders.find(item => item.id === linked.get("folder"));
        const connected = slackResult === "connected";
        slackResult = null;
        history.replaceState(null, "", "/operator/library");
        if (folder) {
            await navigate("Library", folder.id);
            await editFolderSlack(folder);
            workDialogStatus.textContent = connected ? "Slack channel connected." : "Slack channel selection was canceled.";
        }
    }
    const uid = linked.get("work");
    if (uid && workspaceAction) {
        const response = await request("/api/library/page?" + new URLSearchParams({ work: uid })).then(completed);
        const work = await response.json();
        const next = workspaceAction;
        workspaceAction = null;
        await fromWorkspace(work, next);
    }
});
if (hasManagerSession() || (key.value && (focusNewProject || workspaceSearch || section === "Recently deleted" || linkedFolder || slackResult || linked.has("work") && workspaceAction))) {
    loadButton.click();
}
async function fromWorkspace(work, next) {
    const actions = {
        versions: () => versionsDialog(work),
        reviews: () => reviewLinksDialog(work),
        defaults: editUploadDefaults,
        privacy: () => editPrivacy(work),
        "source-privacy": () => restoreVimeoPrivacy(work),
        download: () => infoDialog(work, true),
        copy: () => editTitle(work, true),
        thumbnail: () => thumbnailDialog(work),
        move: async () => {
            await navigate("Library", work.folder);
            selected.set(work.id, work);
            renderTree();
            renderWorks();
            const outcome = document.getElementById("destination");
            outcome.focus();
            result.textContent = "Choose a folder and move the selected video.";
        },
        delete: async () => {
            await navigate("Library", work.folder);
            selected.set(work.id, work);
            renderTree();
            renderWorks();
            document.getElementById("deleteWorks")?.focus();
            result.textContent = "Use Delete selected to move the video to Recently deleted.";
        },
    };
    if (Object.hasOwn(actions, next))
        await actions[next]();
}
action(document.querySelector("#publishImports"), async () => {
    const response = await completed(await request("/api/migration/publish-eligible", "POST"));
    result.textContent =
        "Queued eligible imports: " + (await response.json()).queued;
});
action(document.querySelector("#exportMap"), async () => {
    await saveEmbedMap(await completed(await request("/api/embed-map.csv")));
});
