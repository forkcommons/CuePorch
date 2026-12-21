import { setupRegistration } from "./video_registration.js";
import { activeOperatorCredential, checked, hasManagerSession, operatorAuthHeaders, persistOperatorCredential, teamRequest } from "./team_api.js";
const identify = document.querySelector("#showcaseIdentify");
const credential = identify.elements.namedItem("credential");
const workspace = document.querySelector("#showcaseWorkspace");
const editor = document.querySelector("#showcaseSetup");
const form = document.querySelector("#showcaseEdit");
const field = (name) => form.elements.namedItem(name);
const save = form.querySelector("[type=submit]");
const message = document.querySelector("#showcaseStatus");
const picker = document.querySelector("#showcaseList");
const cardGrid = document.querySelector("#showcaseCardGrid");
const video = document.querySelector("#showcaseVideo");
const members = document.querySelector("#showcaseMembers");
const add = document.querySelector("#showcaseAdd");
const frame = document.querySelector("#showcaseFrame");
const sharing = document.querySelector("#showcaseSharing");
const link = document.querySelector("#showcaseLink");
const code = document.querySelector("#showcaseCode");
const rokuFeed = document.querySelector("#showcaseRokuFeed");
const channelLink = document.querySelector("#showcaseChannelLink");
const shareWithPeople = document.querySelector("#showcaseShareWithPeople");
const invitations = document.querySelector("#showcaseInvitations");
const viewerEmails = invitations.elements.namedItem("emails");
const searchStatus = document.querySelector("#showcaseSearchStatus");
const searchTitle = document.querySelector("#showcaseSearchTitle");
const searchAddress = document.querySelector("#showcaseSearchAddress");
const searchDescription = document.querySelector("#showcaseSearchDescription");
const reportPanel = document.querySelector("#showcaseReportPanel");
const reportForm = document.querySelector("#showcaseReport");
const reportFrom = reportForm.elements.namedItem("from");
const reportTo = reportForm.elements.namedItem("to");
const reportTotals = document.querySelector("#showcaseReportTotals");
const base = document.body.dataset.publicUrl || location.origin;
const assets = [
    { key: "logo", input: field("logo_file"),
        clear: document.querySelector("#showcaseClearLogo") },
    { key: "feature_image", input: field("feature_file"),
        clear: document.querySelector("#showcaseClearFeature") },
    { key: "channel_cover", input: field("channel_cover_file"),
        clear: document.querySelector("#showcaseClearChannelCover") },
];
const images = { logo: null, feature_image: null, channel_cover: null };
let current;
let showcases = [];
let library = [];
let selected = [];
let busy = false;
let viewers;
credential.value = sessionStorage.getItem("cueporchOperator") || "";
const activeCredential = () => activeOperatorCredential(credential);
async function fetchResult(path, method = "GET", body) {
    const extra = {};
    const payload = body instanceof FormData ? body : body ? JSON.stringify(body) : undefined;
    if (body && !(body instanceof FormData))
        extra["Content-Type"] = "application/json";
    const headers = operatorAuthHeaders(activeCredential(), extra, method);
    const response = await fetch(path, { method, headers, credentials: "same-origin", body: payload });
    if (!response.ok) {
        const explanation = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p");
        throw new Error(explanation?.textContent || `Request failed (${response.status})`);
    }
    return response;
}
async function request(path, method = "GET", body) {
    const response = await fetchResult(path, method, body);
    return response.status === 204 ? undefined : response.json();
}
function endpoint() { return "/api/showcases/" + encodeURIComponent(current.id); }
async function invitedViewers(method = "GET", values = {}) {
    const path = "channels/" + encodeURIComponent(current.id) + "/viewers";
    const response = await checked(await teamRequest(path, method, values, activeCredential()));
    return await response.json();
}
async function loadInvitations() {
    viewers = await invitedViewers();
    viewerEmails.value = viewers.emails.join("\n");
    invitations.hidden = false;
    shareWithPeople.setAttribute("aria-expanded", "true");
}
const playbackForm = document.querySelector("#channelPlaybackSettings");
const playbackScope = document.querySelector("#channelPlaybackScope");
const playbackWork = document.querySelector("#channelPlaybackWork");
const playbackGrants = document.querySelector("#channelPlaybackGrants");
let playbackState = null;
async function refreshChannelPlayback(value) {
    playbackState = null;
    playbackForm.hidden = true;
    if (!value.channel || !value.settings.videos.length) {
        playbackForm.hidden = true;
        playbackState = null;
        return;
    }
    let state;
    try {
        state = await request(endpoint() + "/channel-playback");
    }
    catch (error) {
        if (value === current)
            message.textContent = error instanceof Error ? error.message : String(error);
        return;
    }
    if (value !== current)
        return; // selection changed mid-flight
    playbackState = state;
    playbackForm.hidden = false;
    playbackScope.textContent = state.scope === "public"
        ? "Public — anyone with the link can play these videos."
        : "Restricted — only the authorized audience can play these videos.";
    const title = (id) => library.find((entry) => entry.id === id)?.title || id;
    playbackWork.replaceChildren(...value.settings.videos.map((id) => {
        const option = document.createElement("option");
        option.value = id;
        option.textContent = title(id);
        return option;
    }));
    playbackGrants.replaceChildren(...state.grants.map((grant) => {
        const remove = document.createElement("button");
        remove.type = "button";
        remove.textContent = "Remove";
        remove.dataset.showcaseAction = "";
        remove.addEventListener("click", () => action(async () => {
            await request(endpoint() + "/channel-playback", "POST", {
                revision: state.revision, scope: state.scope, work: grant.work,
                allowed: false, grant_revision: grant.revision,
            });
            await refreshChannelPlayback(current);
        }, "Access removed"));
        const item = document.createElement("li");
        item.append(document.createTextNode(`${title(grant.work)} — ${grant.status} `), remove);
        return item;
    }));
}
playbackForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const state = playbackState;
    const work = playbackWork.value;
    if (!state || !work)
        return;
    action(async () => {
        await request(endpoint() + "/channel-playback", "POST", {
            revision: state.revision, scope: state.scope, work,
            allowed: true,
            grant_revision: state.grants.find((grant) => grant.work === work)?.revision ?? null,
        });
        await refreshChannelPlayback(current);
    }, "Channel access updated");
});
const registration = document.querySelector("#registrationEditor");
const openRegistration = setupRegistration((suffix, method, values) => request(endpoint() + suffix, method, values), async () => {
    const result = await fetchResult(endpoint() + "/registration/export");
    const url = URL.createObjectURL(await result.blob());
    const download = document.createElement("a");
    download.href = url;
    download.download = "cueporch-showcase-registrants.csv";
    download.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}, () => credential.value, () => {
    const selectedId = current.id;
    void request(endpoint()).then((updated) => {
        showcases = showcases.map((value) => value.id === selectedId ? { ...value, roku: updated.roku } : value);
        if (current.id === selectedId)
            renderRokuLink(updated.roku);
    }).catch(() => {
        if (current.id === selectedId)
            renderRokuLink(null);
    });
}, () => endpoint() + "/registration");
function renderRokuLink(path) {
    rokuFeed.value = path || "";
    rokuFeed.parentElement.hidden = !path;
}
function renderSearchPreview() {
    const visible = field("visibility").value === "public";
    const indexable = field("indexable").checked;
    searchStatus.textContent = !visible ? "Indexing requires a public showcase."
        : indexable ? "Preview of the metadata saved for search engines." : "Search indexing is off.";
    const title = field("seo_title").value.trim() || field("title").value.trim();
    searchTitle.textContent = title ? title + " · CuePorch" : "";
    searchAddress.textContent = new URL("/showcases/" + encodeURIComponent(field("slug").value), base).href;
    searchDescription.textContent = field("seo_description").value.trim() || field("description").value.trim();
}
function membership() {
    const included = new Set(selected);
    const titles = new Map(library.map((work) => [work.id, work.title]));
    video.replaceChildren(...library.filter((work) => !included.has(work.id)).map((work) => new Option(work.title, work.id)));
    add.disabled = video.options.length === 0;
    members.replaceChildren(...selected.map((id, index) => {
        const row = document.createElement("li");
        const title = titles.get(id) || "Unavailable video";
        row.append(document.createTextNode(title + " "));
        function button(text, disabled, handle) {
            const control = document.createElement("button");
            control.type = "button";
            control.textContent = text;
            control.setAttribute("aria-label", text + " " + title);
            control.disabled = disabled;
            control.onclick = () => { handle(); membership(); };
            row.append(control);
        }
        button("Move up", index === 0, () => { selected.splice(index, 1); selected.splice(index - 1, 0, id); });
        button("Move down", index === selected.length - 1, () => { selected.splice(index, 1); selected.splice(index + 1, 0, id); });
        button("Remove", false, () => { selected.splice(index, 1); });
        return row;
    }));
}
function visibility() {
    const mode = field("visibility").value;
    document.querySelector("#showcasePassword").hidden = mode !== "password";
    document.querySelector("#showcaseDomains").hidden = mode === "private";
}
function select(value) {
    if (current?.id !== value.id) {
        registration.hidden = true;
        reportPanel.hidden = true;
    }
    current = value;
    picker.value = value.id;
    for (const [name, setting] of Object.entries(value.settings)) {
        const input = field(name);
        if (!input)
            continue;
        if (typeof setting === "boolean")
            input.checked = setting;
        else
            input.value = Array.isArray(setting) ? setting.join("\n") : setting || "";
    }
    field("slug").value = value.slug;
    field("password").value = "";
    field("password").placeholder = value.has_password ? "Keep current password" : "";
    for (const { key, input, clear } of assets) {
        input.value = "";
        images[key] = value.settings[key];
        clear.hidden = !images[key];
    }
    selected = [...value.settings.videos];
    frame.hidden = true;
    frame.removeAttribute("src");
    sharing.hidden = !value.watch && !value.embed && !value.channel;
    link.value = value.watch ? new URL(value.watch, base).href : "";
    code.value = value.embed ? `<iframe src="${new URL(value.embed, base).href}" title="Video showcase" width="960" height="640" allowfullscreen></iframe>` : "";
    link.closest("span").hidden = !value.watch;
    code.closest("span").hidden = !value.embed;
    renderRokuLink(value.roku);
    channelLink.value = value.channel ? new URL(value.channel, base).href : "";
    channelLink.closest("span").hidden = !value.channel;
    shareWithPeople.hidden = !value.channel || value.settings.channel_access !== "invited";
    shareWithPeople.setAttribute("aria-expanded", "false");
    invitations.hidden = true;
    viewerEmails.value = "";
    viewers = undefined;
    void refreshChannelPlayback(value);
    visibility();
    renderSearchPreview();
    membership();
    editor.hidden = false;
}
const VISIBILITY_LABELS = {
    public: "Public",
    password: "Password",
    private: "Private",
    embed_only: "Embed only",
};
function showcaseCoverUrl(value) {
    const settings = value.settings;
    if (value.channel &&
        settings.channel_listed &&
        settings.visibility === "public" &&
        settings.channel_access === "public" &&
        settings.channel_cover) {
        return `/channels/${encodeURIComponent(value.slug)}/cover/${encodeURIComponent(settings.channel_cover)}`;
    }
    const byId = new Map(library.map((work) => [work.id, work]));
    for (const id of settings.videos) {
        const poster = byId.get(id)?.poster_url;
        if (poster)
            return poster;
    }
    return null;
}
function makeCardPlaceholder() {
    const box = document.createElement("div");
    box.className = "showcase-card-placeholder";
    box.setAttribute("aria-hidden", "true");
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "36");
    svg.setAttribute("height", "36");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.6");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    for (const [x, y] of [["3", "3"], ["14", "3"], ["3", "14"], ["14", "14"]]) {
        const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
        rect.setAttribute("x", x);
        rect.setAttribute("y", y);
        rect.setAttribute("width", "7");
        rect.setAttribute("height", "7");
        rect.setAttribute("rx", "1.2");
        svg.append(rect);
    }
    box.append(svg);
    return box;
}
function renderCardGrid() {
    cardGrid.replaceChildren(...showcases.map((value) => {
        const card = document.createElement("article");
        card.className = "showcase-card" + (current?.id === value.id ? " is-selected" : "");
        card.dataset.showcaseId = value.id;
        const openEditor = (scrollToEditor = false) => {
            updateList(value.id);
            if (scrollToEditor) {
                editor.scrollIntoView({ behavior: "auto", block: "start" });
            }
        };
        const media = document.createElement("div");
        media.className = "showcase-card-media";
        const thumb = document.createElement("button");
        thumb.type = "button";
        thumb.className = "showcase-card-thumb";
        thumb.setAttribute("aria-label", `Open ${value.settings.title} in editor`);
        thumb.onclick = () => openEditor(true);
        const cover = showcaseCoverUrl(value);
        if (cover) {
            const img = document.createElement("img");
            img.src = cover;
            img.alt = "";
            img.loading = "lazy";
            img.onerror = () => img.replaceWith(makeCardPlaceholder());
            thumb.append(img);
        }
        else {
            thumb.append(makeCardPlaceholder());
        }
        const count = value.settings.videos.length;
        const countPill = document.createElement("span");
        countPill.className = "showcase-count-pill";
        countPill.textContent = `${count} ${count === 1 ? "video" : "videos"}`;
        media.append(thumb, countPill);
        const body = document.createElement("div");
        body.className = "showcase-card-body";
        const heading = document.createElement("h2");
        heading.className = "showcase-card-title";
        const titleBtn = document.createElement("button");
        titleBtn.type = "button";
        titleBtn.className = "showcase-card-title-btn";
        titleBtn.textContent = value.settings.title;
        titleBtn.onclick = () => openEditor(true);
        heading.append(titleBtn);
        const meta = document.createElement("div");
        meta.className = "showcase-card-meta";
        const visKey = String(value.settings.visibility || "private");
        const visPill = document.createElement("span");
        visPill.className = "showcase-visibility-pill";
        visPill.dataset.visibility = visKey;
        visPill.textContent = VISIBILITY_LABELS[visKey] || visKey;
        const slugMeta = document.createElement("span");
        slugMeta.className = "showcase-card-slug";
        const layoutLabel = value.settings.layout === "featured" ? "Featured" : "Grid";
        slugMeta.textContent = `${layoutLabel} · /showcases/${value.slug}`;
        meta.append(visPill, slugMeta);
        const actions = document.createElement("div");
        actions.className = "showcase-card-actions";
        if (value.watch) {
            const copyBtn = document.createElement("button");
            copyBtn.type = "button";
            copyBtn.className = "s4-btn-secondary";
            const canonical = new URL(value.watch, base).href;
            copyBtn.textContent = "Copy link";
            copyBtn.setAttribute("aria-label", `Copy link for ${value.settings.title}`);
            copyBtn.onclick = () => void action(async () => {
                try {
                    await navigator.clipboard.writeText(canonical);
                }
                catch {
                    throw new Error(`Clipboard access is unavailable. Link: ${canonical}`);
                }
            }, "Link copied.");
            actions.append(copyBtn);
        }
        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "s4-btn-secondary showcase-card-edit";
        editBtn.textContent = "Edit";
        editBtn.setAttribute("aria-label", `Edit ${value.settings.title}`);
        editBtn.setAttribute("aria-pressed", String(current?.id === value.id));
        editBtn.onclick = () => openEditor(true);
        actions.append(editBtn);
        body.append(heading, meta, actions);
        card.append(media, body);
        return card;
    }));
}
function updateList(focus) {
    picker.replaceChildren(...showcases.map((value) => new Option(value.settings.title, value.id)));
    const value = showcases.find((entry) => entry.id === focus) || showcases[0];
    if (value)
        select(value);
    else
        editor.hidden = true;
    renderCardGrid();
}
async function action(work, success = "") {
    if (busy)
        return;
    busy = true;
    message.textContent = "";
    picker.disabled = save.disabled = true;
    const actions = Array.from(document.querySelectorAll("[data-showcase-action]"));
    for (const button of actions)
        button.disabled = true;
    try {
        await work();
        message.textContent = success;
    }
    catch (error) {
        message.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        busy = picker.disabled = save.disabled = false;
        for (const button of actions)
            button.disabled = false;
    }
}
async function signIn() {
    showcases = await request("/api/showcases");
    library = (await request("/api/library")).filter((work) => work.asset_type === "video");
    persistOperatorCredential(credential.value);
    updateList(new URLSearchParams(location.search).get("select") || undefined);
    workspace.hidden = false;
    if (!hasManagerSession() || credential.value)
        identify.hidden = true;
}
identify.onsubmit = (event) => { event.preventDefault(); void action(signIn); };
if (activeCredential())
    void action(signIn);
picker.onchange = () => updateList(picker.value);
field("visibility").onchange = visibility;
form.addEventListener("input", renderSearchPreview);
add.onclick = () => { selected.push(video.value); membership(); };
for (const { key, input, clear } of assets) {
    input.onchange = () => { clear.hidden = !images[key] && !input.files?.length; };
    clear.onclick = () => { images[key] = null; input.value = ""; clear.hidden = true; };
}
const on = (id, work, success = "") => {
    document.querySelector("#" + id).onclick = () => void action(work, success);
};
async function copySharing(input) {
    try {
        await navigator.clipboard.writeText(input.value);
    }
    catch {
        input.select();
        throw new Error("Clipboard access is unavailable. The text is selected for manual copying.");
    }
}
on("showcaseCopyLink", () => copySharing(link), "Link copied.");
on("showcaseCopyEmbed", () => copySharing(code), "Embed code copied.");
on("showcaseCopyChannel", () => copySharing(channelLink), "Channel link copied.");
on("showcaseShareWithPeople", async () => {
    if (invitations.hidden) {
        await loadInvitations();
        viewerEmails.focus();
    }
    else {
        invitations.hidden = true;
        shareWithPeople.setAttribute("aria-expanded", "false");
    }
});
on("showcaseReloadInvitations", loadInvitations);
invitations.onsubmit = (event) => {
    event.preventDefault();
    const revision = viewers?.revision;
    if (!revision)
        return;
    void action(async () => {
        const emails = viewerEmails.value.split(/\r?\n/).map((email) => email.trim()).filter(Boolean);
        viewers = await invitedViewers("PUT", { revision, emails });
        viewerEmails.value = viewers.emails.join("\n");
        // Keep the draft and only advance its revision when it matches the settings we loaded.
        if (current.revision === revision)
            current.revision = viewers.revision;
    }, "Invited viewers saved.");
};
async function addShowcase(path) {
    const value = await request(path, "POST");
    showcases.unshift(value);
    updateList(value.id);
}
on("showcaseNew", () => addShowcase("/api/showcases"), "Showcase created.");
on("showcaseDuplicate", () => addShowcase(endpoint()), "A private copy was created.");
on("showcaseDelete", async () => {
    await request(endpoint(), "DELETE");
    showcases = showcases.filter((value) => value.id !== current.id);
    updateList();
}, "Showcase deleted. Its videos remain in the library.");
on("showcaseRegistration", openRegistration);
function reportPath(filters) {
    return endpoint() + "/analytics" + (filters ? "?" + filters.toString() : "");
}
function reportDates() {
    return new URLSearchParams({ from: reportFrom.value, to: reportTo.value });
}
async function showReport(filters) {
    const stats = await request(reportPath(filters));
    reportFrom.value = stats.date_from;
    reportTo.value = stats.date_to;
    const totals = stats.totals;
    reportTotals.textContent = `${totals.impressions.toLocaleString()} impressions · ${totals.views.toLocaleString()} plays · `
        + `${totals.finishes.toLocaleString()} finishes · ${totals.watched_seconds.toLocaleString()} seconds watched`;
    reportPanel.hidden = false;
}
on("showcaseAnalytics", () => showReport());
reportForm.onsubmit = (event) => {
    event.preventDefault();
    void action(() => showReport(reportDates()));
};
on("showcaseAnalyticsCsv", async () => {
    const filters = reportDates();
    filters.set("format", "csv");
    const response = await fetchResult(reportPath(filters));
    const url = URL.createObjectURL(await response.blob());
    const download = document.createElement("a");
    download.href = url;
    download.download = "cueporch-showcase-analytics.csv";
    download.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
});
on("showcasePreview", async () => {
    const value = await request(endpoint() + "/preview", "POST");
    frame.hidden = false;
    frame.src = value.preview;
});
const viewport = document.querySelector("#showcaseViewport");
viewport.onchange = () => { frame.dataset.width = viewport.value; };
form.onsubmit = (event) => {
    event.preventDefault();
    void action(async () => {
        for (const { key, input } of assets) {
            if (!input.files?.length)
                continue;
            const file = new FormData();
            file.set("logo", input.files[0]);
            images[key] = (await request("/api/review-logos", "POST", file)).logo;
        }
        const settings = { ...current.settings, ...images, videos: selected,
            domains: field("domains").value.split(/\s+/).filter(Boolean) };
        for (const [name, old] of Object.entries(settings)) {
            if (name === "domains" || name === "videos" || name === "logo" || name === "feature_image" || name === "channel_cover")
                continue;
            const control = field(name);
            settings[name] = typeof old === "boolean" ? control.checked : control.value;
        }
        const updated = await request(endpoint(), "PUT", { revision: current.revision, slug: field("slug").value,
            settings, password: field("password").value });
        showcases = showcases.map((value) => value.id === updated.id ? updated : value);
        updateList(updated.id);
    }, "Showcase saved.");
};
