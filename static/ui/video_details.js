import { embedBuilder } from "./embed_builder.js";
import { sessionMarker } from "./team_api.js";
import { sharingFields } from "./library_privacy.js";
import { groupPlayback } from "./group_playback.js";
import { videoAIDrafts } from "./video_ai_drafts.js";
const identify = document.querySelector("#identify");
const key = document.querySelector("#operatorKey");
const status = document.querySelector("#detailsStatus");
const pane = document.querySelector("#videoDetails");
const form = document.querySelector("#videoMeta");
const submit = form.querySelector("button[type=submit]");
const facts = document.querySelector("#videoFacts");
const heading = document.querySelector("#videoHeading");
const descriptors = document.querySelector("#matureReasons");
const input = (name) => form.elements.namedItem(name);
const rating = form.elements.namedItem("rating");
const preview = document.querySelector("#workspacePreview");
const previewMessage = document.querySelector("#previewMessage");
const editorial = document.querySelector("#editorialState");
const viewer = document.querySelector("#viewerPage");
const links = document.querySelector("#workspaceLinks");
const start = document.querySelector("#shareStart");
const capture = document.querySelector("#captureTime");
const viewerLink = document.querySelector("#workspaceWatch");
const embedCode = document.querySelector("#workspaceEmbed");
const copyEmbed = document.querySelector("#copyEmbed");
const reviewLink = document.querySelector("#workspaceReview");
const copyReview = document.querySelector("#copyReview");
const emailEmbed = document.querySelector("#emailEmbed");
const emailDestination = document.querySelector("#emailDestination");
const emailIncludePoster = document.querySelector("#emailIncludePoster");
const emailGif = document.querySelector("#emailGif");
const emailHtml = document.querySelector("#emailEmbedHtml");
const copyEmailEmbed = document.querySelector("#copyEmailEmbed");
const emailGifActions = document.querySelector("#emailGifActions");
const emailGifLink = document.querySelector("#emailGifLink");
const emailGifDownload = document.querySelector("#emailGifDownload");
const copyEmailGifLink = document.querySelector("#copyEmailGifLink");
const emailEmbedStatus = document.querySelector("#emailEmbedStatus");
const custom = document.querySelector("#customLink");
const expires = document.querySelector("#customExpires");
const clearCustom = document.querySelector("#clearCustom");
const sharingMessage = document.querySelector("#sharingMessage");
const privacy = document.querySelector("#editVideoPrivacy");
const sourcePrivacy = document.querySelector("#restoreSourcePrivacy");
const builder = embedBuilder();
const teamPreview = document.body.dataset.teamPreview;
key.value = teamPreview ? sessionMarker : sessionStorage.getItem("cueporchOperator") || "";
const endpoint = "/api/library/work/" + encodeURIComponent(document.body.dataset.work || "");
let info;
let sharing;
let editorialState;
let emailPosterAvailable = false;
let emailDefaultTarget = null;
let emailGifs = [];
let emailGifAvailable = false;
let emailGifGeneration = 0;
let emailGifCheckedId = null;
let emailGifUserSelected = false;
let emailChecksStarted = false;
async function call(resource = "", method = "GET", body) {
    const headers = { Authorization: "Bearer " + key.value, "Content-Type": "application/json",
        ...(teamPreview ? { "X-CuePorch-Team": "1" } : {}) };
    const response = await fetch(endpoint + resource, {
        method,
        headers,
        body: body ? JSON.stringify(body) : undefined,
    });
    if (!response.ok) {
        const html = new DOMParser().parseFromString(await response.text(), "text/html");
        throw new Error(html.querySelector("p")?.textContent || `Request failed (${response.status})`);
    }
    return response.status === 204 ? undefined : response.json();
}
const loadAIDrafts = videoAIDrafts(call, () => preview.getAttribute("src"), ({ title, description, tags }) => {
    heading.textContent = title;
    input("title").value = title;
    input("description").value = description;
    input("tags").value = tags.join("\n");
});
function contentVisibility() {
    descriptors.hidden = descriptors.disabled = rating.value !== "mature";
}
rating.onchange = contentVisibility;
function show(details) {
    heading.textContent = details.title;
    const location = document.getElementById("videoLocation");
    location.replaceChildren();
    for (const folder of details.folder_path) {
        const link = document.createElement("a");
        link.href = `/operator/library?folder=${encodeURIComponent(folder.id)}`;
        link.textContent = folder.name;
        location.append(" / ", link);
    }
    location.append(" / ", details.title);
    for (const name of ["title", "description", "license", "rating", "panorama"]) {
        input(name).value = details[name] || "";
    }
    for (const name of ["tags", "categories"])
        input(name).value = details[name].join("\n");
    input("embed_pages").value = details.embed_pages.join("\n");
    input("credits").value = details.credits.map(({ name, role }) => role ? `${name} | ${role}` : name).join("\n");
    input("appearances").value = (details.appearances ?? []).join("\n");
    input("realistic_ai").checked = details.realistic_ai;
    input("advertisement").checked = details.advertisement;
    input("allow_viewer_collections").checked = details.allow_viewer_collections ?? true;
    input("allow_public_comments").checked = details.allow_public_comments;
    for (const control of form.querySelectorAll("[name=content]")) {
        control.checked = details.content.includes(control.value);
    }
    contentVisibility();
    const media = details.media;
    const values = {
        Format: media?.format.toUpperCase(),
        Resolution: media?.width && media.height ? `${media.width} × ${media.height}` : "",
        "File size": media ? `${media.bytes.toLocaleString()} bytes` : "",
        "Frame rate": media?.fps ? `${media.fps} fps` : "",
        "Media color": media?.dynamic_range,
        "Screening copy color": details.playback_dynamic_range,
        Audio: media?.audio || (media?.width ? "No audio stream detected" : ""),
        "Imported projection": details.projection || (media ? "Not specified" : ""),
        Duration: details.duration_seconds === null ? "" : `${details.duration_seconds} seconds`,
        Added: details.added_at ? new Date(details.added_at).toLocaleDateString() : "",
    };
    facts.replaceChildren();
    for (const [label, value] of Object.entries(values)) {
        if (!value)
            continue;
        const term = document.createElement("dt");
        term.textContent = label;
        const description = document.createElement("dd");
        description.textContent = value;
        facts.append(term, description);
    }
    if (!media) {
        const empty = document.createElement("dd");
        empty.textContent = "A media file has not been recovered for this work.";
        facts.append(empty);
    }
}
function address(path) {
    return new URL(path, document.body.dataset.publicUrl || location.origin);
}
let emailPosterGeneration = 0;
function safeEmailUrl(value, httpsOnly = false) {
    try {
        const url = new URL(value);
        if (url.protocol !== "http:" && url.protocol !== "https:")
            return null;
        if (httpsOnly && url.protocol !== "https:")
            return null;
        if (url.username || url.password)
            return null;
        return url;
    }
    catch {
        return null;
    }
}
function emailWatchAddress() {
    const path = sharing?.alias?.path || sharing?.watch || info?.watch;
    if (!path)
        return null;
    const target = address(path);
    if (sharing?.watch && start.validity.valid && start.valueAsNumber > 0) {
        target.searchParams.set("start", start.value);
    }
    return target;
}
function emailPosterAddress() {
    const uid = document.body.dataset.work;
    return uid ? new URL(`/email-preview/${encodeURIComponent(uid)}/poster`, location.origin) : null;
}
function updateEmailGifActions() {
    const selected = emailGifs.find(gif => gif.id === emailGif.value);
    const ready = Boolean(selected) && emailGifAvailable && emailGifCheckedId === selected.id;
    emailGifActions.hidden = !ready;
    if (ready && selected) {
        const url = address(selected.path);
        emailGifLink.value = url.href;
        const download = new URL(url.href);
        download.searchParams.set("download", "1");
        emailGifDownload.href = download.href;
        copyEmailGifLink.disabled = false;
    }
    else {
        emailGifLink.value = "";
        emailGifDownload.removeAttribute("href");
        copyEmailGifLink.disabled = true;
    }
}
function formatGifTime(ms) {
    const totalSeconds = Math.max(0, Math.round(ms / 1000));
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return `${minutes}:${String(seconds).padStart(2, "0")}`;
}
function gifOptionLabel(gif) {
    return `${formatGifTime(gif.start)} – ${formatGifTime(gif.end)}`;
}
async function loadEmailGifs() {
    emailGifs = [];
    emailGif.replaceChildren(new Option("No animated preview", ""));
    try {
        const result = await call("/email-gifs");
        emailGifs = result.gifs;
        for (const gif of emailGifs)
            emailGif.append(new Option(gifOptionLabel(gif), gif.id));
    }
    catch {
        emailGifs = [];
    }
    if (emailChecksStarted && !emailGifUserSelected)
        void checkEmailPoster();
}
async function checkEmailGif() {
    const selected = emailGifs.find(gif => gif.id === emailGif.value);
    const generation = ++emailGifGeneration;
    emailGifAvailable = false;
    emailGifCheckedId = null;
    emailIncludePoster.disabled = Boolean(selected) || !emailPosterAvailable;
    composeEmail();
    if (!selected) {
        return;
    }
    try {
        const response = await fetch(new URL(selected.path, location.origin), {
            method: "HEAD",
            credentials: "omit",
            cache: "no-store",
            mode: "same-origin",
        });
        if (generation !== emailGifGeneration)
            return;
        if (response.ok) {
            emailGifAvailable = true;
            emailGifCheckedId = selected.id;
        }
    }
    catch {
        if (generation !== emailGifGeneration)
            return;
    }
    if (generation !== emailGifGeneration)
        return;
    emailIncludePoster.disabled = emailGifAvailable || !emailPosterAvailable;
    composeEmail();
}
function hideEmail() {
    emailEmbed.hidden = true;
    emailHtml.value = "";
    copyEmailEmbed.disabled = true;
    emailEmbedStatus.textContent = "";
    updateEmailGifActions();
}
function composeEmail() {
    const fallback = emailDefaultTarget;
    if (!fallback) {
        hideEmail();
        return;
    }
    emailEmbed.hidden = false;
    updateEmailGifActions();
    const supplied = emailDestination.value.trim();
    const destination = supplied ? safeEmailUrl(supplied, true) : fallback;
    if (!destination) {
        emailHtml.value = "";
        copyEmailEmbed.disabled = true;
        emailEmbedStatus.textContent = "Enter a valid HTTPS destination without credentials.";
        return;
    }
    const selectedGif = emailGifs.find(gif => gif.id === emailGif.value);
    const gifReady = Boolean(selectedGif) && emailGifAvailable && emailGifCheckedId === selectedGif.id;
    const posterReady = !gifReady && emailPosterAvailable;
    const title = heading.textContent?.trim() || "this video";
    const wrapper = document.createElement("div");
    const linkParagraph = document.createElement("p");
    const link = document.createElement("a");
    link.href = destination.href;
    link.textContent = `Watch ${title}`;
    linkParagraph.append(link);
    wrapper.append(linkParagraph);
    let imageUrl = null;
    let altText = "";
    let statusText = "Email HTML includes a text link only.";
    if (gifReady && selectedGif) {
        imageUrl = address(selectedGif.path).href;
        altText = `${title} video preview`;
        statusText = "Animated preview is public only while this video remains public.";
    }
    else if (posterReady && emailIncludePoster.checked) {
        const poster = emailPosterAddress();
        if (poster) {
            imageUrl = address(poster.pathname).href;
            altText = `${title} video poster`;
            statusText = "Public thumbnail is available only while this video remains public.";
        }
    }
    if (!imageUrl) {
        if (selectedGif) {
            statusText = "That animated preview is unavailable. Email HTML includes a text link instead.";
        }
        else if (!emailPosterAvailable) {
            statusText = "No public thumbnail is available. Email HTML includes a text link only.";
        }
    }
    if (imageUrl) {
        const imageParagraph = document.createElement("p");
        const imageLink = document.createElement("a");
        imageLink.href = destination.href;
        const image = document.createElement("img");
        image.src = imageUrl;
        image.alt = altText;
        imageLink.append(image);
        imageParagraph.append(imageLink);
        wrapper.append(imageParagraph);
    }
    emailHtml.value = wrapper.outerHTML;
    copyEmailEmbed.disabled = false;
    emailEmbedStatus.textContent = statusText;
}
async function checkEmailPoster() {
    const poster = emailPosterAddress();
    const generation = ++emailPosterGeneration;
    emailPosterAvailable = false;
    emailIncludePoster.disabled = true;
    composeEmail();
    if (!poster || !emailDefaultTarget) {
        return;
    }
    try {
        const response = await fetch(poster, {
            method: "HEAD",
            credentials: "omit",
            cache: "no-store",
            mode: "same-origin",
        });
        if (generation !== emailPosterGeneration)
            return;
        if (response.ok)
            emailPosterAvailable = true;
    }
    catch {
        if (generation !== emailPosterGeneration)
            return;
    }
    if (generation !== emailPosterGeneration)
        return;
    if (!emailPosterAvailable && !emailGifUserSelected && emailGifs.length > 0 && !emailGif.value) {
        const first = emailGifs[0];
        const gifGeneration = ++emailGifGeneration;
        try {
            const response = await fetch(new URL(first.path, location.origin), {
                method: "HEAD",
                credentials: "omit",
                cache: "no-store",
                mode: "same-origin",
            });
            if (gifGeneration !== emailGifGeneration || generation !== emailPosterGeneration)
                return;
            if (response.ok) {
                emailGif.value = first.id;
                emailGifAvailable = true;
                emailGifCheckedId = first.id;
            }
        }
        catch {
            if (gifGeneration !== emailGifGeneration || generation !== emailPosterGeneration)
                return;
        }
        if (generation !== emailPosterGeneration)
            return;
    }
    const selected = emailGifs.find(gif => gif.id === emailGif.value);
    const gifReady = Boolean(selected) && emailGifAvailable && emailGifCheckedId === selected.id;
    emailIncludePoster.disabled = gifReady || !emailPosterAvailable;
    composeEmail();
}
function renderEmail() {
    const target = emailWatchAddress();
    if (!target) {
        emailPosterGeneration++;
        emailGifGeneration++;
        emailDefaultTarget = null;
        emailChecksStarted = false;
        emailPosterAvailable = false;
        emailGifAvailable = false;
        emailGifCheckedId = null;
        hideEmail();
        return;
    }
    const targetChanged = emailDefaultTarget?.href !== target.href;
    emailDefaultTarget = target;
    const previousDefault = emailDestination.dataset.default;
    const current = emailDestination.value.trim();
    if (target.protocol === "http:") {
        if (!current || current === previousDefault)
            emailDestination.value = "";
    }
    else {
        if (!current || current === previousDefault)
            emailDestination.value = target.href;
    }
    emailDestination.dataset.default = target.href;
    emailEmbed.hidden = false;
    if (targetChanged || !emailChecksStarted) {
        emailChecksStarted = true;
        void checkEmailPoster();
    }
    else {
        composeEmail();
    }
}
function renderLinks() {
    const watch = sharing.alias?.path || sharing.watch || info.watch;
    const embed = sharing.embed_url || info.embed;
    const target = watch ? address(watch) : null;
    if (target && sharing.watch && start.validity.valid && start.valueAsNumber > 0) {
        target.searchParams.set("start", start.value);
    }
    viewer.hidden = !target;
    if (target)
        viewer.href = target.href;
    viewerLink.value = target?.href || "";
    links.hidden = !target && !embed;
    viewerLink.parentElement.hidden = !target;
    start.parentElement.hidden = !sharing.watch;
    document.querySelector("#copyWatch").hidden = !target;
    capture.hidden = !sharing.watch || preview.hidden;
    builder.show(embed ? address(embed) : null, heading.textContent || "Video player", Boolean(sharing.embed_url));
    renderEmail();
    custom.hidden = !sharing.watch;
    const alias = sharing.alias;
    clearCustom.hidden = !alias;
    expires.hidden = !alias;
    expires.textContent = alias ? (alias.expires
        ? (alias.path ? "Expires " : "Expired ") + new Date(alias.expires * 1000).toLocaleString()
        : "This link has no expiration.") : "";
    document.querySelector("#shareUnavailable").hidden = Boolean(target || embed);
}
function populateCustom() {
    custom.elements.namedItem("slug").value = sharing.alias?.slug || "";
    custom.elements.namedItem("days").value = String(sharing.alias?.days || 0);
    renderLinks();
}
async function loadTeamSharing() {
    const container = document.querySelector("#teamVideoPrivacy");
    if (!container)
        return;
    const fields = sharingFields(container);
    fields.form.inert = true;
    const notice = document.querySelector("#teamVideoPrivacyStatus");
    const watch = document.querySelector("#teamVideoWatch");
    function render(settings) {
        fields.populate(settings);
        watch.value = settings.watch ? address(settings.watch).href : "";
        watch.parentElement.hidden = !settings.watch;
        notice.textContent = settings.pending ? "Waiting for the configured publication approval." : "";
    }
    try {
        render(await call("/privacy"));
    }
    catch (error) {
        container.hidden = true;
        notice.textContent = String(error);
        return;
    }
    const groupReady = groupPlayback(container, () => call("/group-playback"), body => call("/group-playback", "POST", body));
    fields.form.onsubmit = async (event) => {
        event.preventDefault();
        fields.save.disabled = true;
        try {
            const updated = await call("/privacy", "PUT", fields.values());
            render(updated);
            if (!updated.pending)
                notice.textContent = "Video sharing saved.";
            const refreshGroup = await groupReady;
            await refreshGroup();
        }
        catch (error) {
            notice.textContent = String(error);
        }
        finally {
            fields.save.disabled = false;
        }
    };
    fields.form.inert = false;
}
async function loadWorkspace() {
    if (teamPreview) {
        editorialState = await call("/editorial-status");
        editorial.value = editorialState.status;
        editorial.disabled = false;
        preview.src = teamPreview;
        preview.hidden = false;
        await loadTeamSharing();
        return;
    }
    const [work, viewerSharing, state, reviews] = await Promise.all([
        call(), call("/share-link"), call("/editorial-status"),
        call("/review-links"),
    ]);
    info = work;
    sharing = viewerSharing;
    editorialState = state;
    editorial.value = editorialState.status;
    editorial.disabled = false;
    sourcePrivacy.hidden = !info.vimeo_source;
    privacy.hidden = !info.editable_privacy;
    const activeReview = reviews.find((link) => link.enabled && link.expires * 1000 > Date.now());
    copyReview.hidden = reviewLink.parentElement.hidden = !activeReview;
    reviewLink.value = activeReview ? address(activeReview.path).href : "";
    previewMessage.hidden = Boolean(info.preview);
    if (info.preview) {
        const ticket = await call("/ticket", "POST", { sha256: info.preview });
        preview.src = ticket.preview;
        preview.hidden = false;
    }
    else {
        preview.hidden = true;
    }
    await loadEmailGifs();
    populateCustom();
}
async function load() {
    try {
        show(await call("/details"));
        if (!teamPreview)
            sessionStorage.setItem("cueporchOperator", key.value);
        identify.hidden = true;
        pane.hidden = false;
        status.textContent = "";
        void loadAIDrafts();
        await loadWorkspace();
    }
    catch (error) {
        status.textContent = String(error);
    }
}
function lines(name) {
    return input(name).value.split("\n").map((value) => value.trim()).filter(Boolean);
}
identify.onsubmit = (event) => { event.preventDefault(); void load(); };
form.onsubmit = async (event) => {
    event.preventDefault();
    submit.disabled = true;
    try {
        const body = {
            title: input("title").value,
            description: input("description").value,
            embed_pages: lines("embed_pages"),
            tags: lines("tags"),
            categories: lines("categories"),
            credits: lines("credits").map((value) => {
                const [name, ...role] = value.split("|");
                return { name: name.trim(), role: role.join("|").trim() };
            }),
            license: input("license").value || null,
            rating: rating.value,
            content: new FormData(form).getAll("content"),
            realistic_ai: input("realistic_ai").checked,
            advertisement: input("advertisement").checked,
            allow_viewer_collections: input("allow_viewer_collections").checked,
            allow_public_comments: input("allow_public_comments").checked,
            panorama: input("panorama").value,
            appearances: lines("appearances"),
        };
        show(await call("/details", "PUT", body));
        status.textContent = "Video details saved.";
    }
    catch (error) {
        status.textContent = String(error);
    }
    finally {
        submit.disabled = false;
    }
};
editorial.onchange = async () => {
    editorial.disabled = true;
    try {
        editorialState = await call("/editorial-status", "PUT", {
            status: editorial.value, version: editorialState.version,
        });
        status.textContent = "Editorial status saved.";
    }
    catch (error) {
        editorial.value = editorialState.status;
        status.textContent = String(error);
    }
    finally {
        editorial.disabled = false;
    }
};
start.oninput = renderLinks;
capture.onclick = () => { start.value = preview.currentTime.toFixed(3); renderLinks(); };
function copy(button, field, message) {
    button.onclick = async () => {
        try {
            await navigator.clipboard.writeText(field.value);
            sharingMessage.textContent = message;
        }
        catch {
            field.select();
            sharingMessage.textContent = "Selected for copying.";
        }
    };
}
copy(document.querySelector("#copyWatch"), viewerLink, "Viewer link copied.");
copy(copyEmbed, embedCode, "Embed code copied.");
copy(copyReview, reviewLink, "Review link copied.");
copyEmailEmbed.onclick = async () => {
    try {
        await navigator.clipboard.writeText(emailHtml.value);
        emailEmbedStatus.textContent = "Email HTML copied.";
    }
    catch {
        emailHtml.focus();
        emailHtml.select();
        emailEmbedStatus.textContent = "Email HTML selected for copying.";
    }
};
copyEmailGifLink.onclick = async () => {
    if (!emailGifLink.value)
        return;
    try {
        await navigator.clipboard.writeText(emailGifLink.value);
        emailEmbedStatus.textContent = "GIF link copied.";
    }
    catch {
        emailGifLink.focus();
        emailGifLink.select();
        emailEmbedStatus.textContent = "GIF link selected for copying.";
    }
};
emailDestination.oninput = composeEmail;
emailIncludePoster.onchange = composeEmail;
emailGif.onchange = () => {
    emailGifUserSelected = true;
    void checkEmailGif();
};
custom.onsubmit = async (event) => {
    event.preventDefault();
    const values = new FormData(custom);
    try {
        sharing = await call("/share-link", "PUT", { slug: values.get("slug"), days: Number(values.get("days")) });
        populateCustom();
        sharingMessage.textContent = "Custom link saved.";
    }
    catch (error) {
        sharingMessage.textContent = String(error);
    }
};
clearCustom.onclick = async () => {
    try {
        await call("/share-link", "DELETE");
        sharing = await call("/share-link");
        populateCustom();
        sharingMessage.textContent = "Custom link removed.";
    }
    catch (error) {
        sharingMessage.textContent = String(error);
    }
};
if (key.value)
    void load();
